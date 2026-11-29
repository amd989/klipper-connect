"""Translate Klipper status into Prusa Connect states and telemetry.

Everything here is plain functions/classes with no I/O so it can be tested
without a printer.
"""
import time
from typing import Any, Callable, Dict, List, Optional

from prusa.connect.printer.const import State

# How long FINISHED/STOPPED stays visible before going back to IDLE.
# Same value PrusaLink uses; it gives Connect time to grab a final snapshot.
PRINT_END_HOLD = 11.0

# How long a Klipper restart we asked for may take before it counts as ERROR
RESTART_GRACE = 60.0
# How long Moonraker may be unreachable (e.g. restarting) before it's ERROR
UNREACHABLE_GRACE = 30.0
# klippy_state the bridge uses when it can't reach Moonraker at all
UNREACHABLE = "unreachable"

ACTIVE_PRINT_STATES = {"printing", "paused"}
# Connect states in which a print is still in progress. ATTENTION is a
# paused print waiting for the user (an MMU error)
IN_PRINT = {State.PRINTING, State.PAUSED, State.ATTENTION}
END_PRINT_STATES = {
    "complete": State.FINISHED,
    "cancelled": State.STOPPED,
    "error": State.STOPPED,
}


class StateTracker:
    """Work out the Connect state from Klipper's state.

    Klipper's print_stats stays at "complete"/"cancelled" until the next
    print, while Connect expects FINISHED/STOPPED to be short-lived, so the
    end states are held for PRINT_END_HOLD seconds and then become IDLE.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.last_print_state: Optional[str] = None
        self.ended_at: Optional[float] = None
        self.restart_until: Optional[float] = None
        self.unreachable_since: Optional[float] = None

    def expect_restart(self, seconds: float = RESTART_GRACE):
        """Klipper is about to restart: report BUSY, not ERROR, meanwhile."""
        self.restart_until = self.clock() + seconds

    def update(self, klippy_state: str, print_state: str, idle_state: str,
               ready: bool, mmu_error: bool = False) -> State:
        previous = self.last_print_state
        self.last_print_state = print_state

        if print_state in END_PRINT_STATES and previous in ACTIVE_PRINT_STATES:
            self.ended_at = self.clock()
        elif print_state in ACTIVE_PRINT_STATES:
            self.ended_at = None

        if klippy_state == UNREACHABLE:
            if self.unreachable_since is None:
                self.unreachable_since = self.clock()
            if self.clock() - self.unreachable_since < UNREACHABLE_GRACE:
                return State.BUSY
        else:
            self.unreachable_since = None

        if klippy_state == "ready":
            self.restart_until = None
        elif (self.restart_until is not None
              and self.clock() < self.restart_until):
            return State.BUSY
        if klippy_state == "startup":
            return State.BUSY
        if klippy_state != "ready":
            return State.ERROR
        if print_state == "printing":
            return State.PRINTING
        if print_state == "paused":
            # Happy Hare pauses the print itself on an MMU error; the stock
            # MK3S shows that in Connect as ATTENTION
            return State.ATTENTION if mmu_error else State.PAUSED
        if (print_state in END_PRINT_STATES and self.ended_at is not None
                and self.clock() - self.ended_at < PRINT_END_HOLD):
            return END_PRINT_STATES[print_state]
        if idle_state == "Printing":
            # Klipper is busy with G-code that isn't a print (homing, etc.)
            return State.BUSY
        return State.READY if ready else State.IDLE


def _round(value: Optional[float], digits: int = 1) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), digits)


def _rpm(fan: Dict[str, Any]) -> Optional[int]:
    rpm = fan.get("rpm")
    return int(rpm) if rpm is not None else None


def _power(fan: Dict[str, Any]) -> Optional[int]:
    """Fan power on the 0-255 scale PrusaLink reports."""
    speed = fan.get("speed")
    return int(round(speed * 255)) if speed is not None else None


def time_remaining(print_duration: float, progress: float,
                   estimated_time: Optional[float]) -> Optional[int]:
    """Seconds left, preferring the slicer estimate when there is one."""
    if estimated_time:
        return max(0, int(estimated_time - print_duration))
    if progress > 0.01 and print_duration > 0:
        return max(0, int(print_duration / progress - print_duration))
    return None


def material_from_metadata(meta: Dict[str, Any]) -> Optional[str]:
    value = meta.get("filament_type")
    if not value:
        return None
    # Multi-material slicer output looks like "PLA;PLA;PETG"
    return str(value).split(";")[0].strip() or None


MBL_POINTS = 7  # Prusa MK3 firmware reports a 7x7 mesh


def resample_mesh(matrix: List[List[float]],
                  points: int = MBL_POINTS) -> Optional[List[float]]:
    """Resample Klipper's mesh to the 7x7 grid PrusaLink sends.

    `matrix` is Klipper's bed_mesh matrix (rows go front to back). The
    result is flattened back row first, like Prusa's G81 output.
    """
    if not matrix or not matrix[0]:
        return None
    rows, cols = len(matrix), len(matrix[0])

    def sample(y: float, x: float) -> float:
        y0, x0 = int(y), int(x)
        y1, x1 = min(y0 + 1, rows - 1), min(x0 + 1, cols - 1)
        fy, fx = y - y0, x - x0
        top = matrix[y0][x0] * (1 - fx) + matrix[y0][x1] * fx
        bottom = matrix[y1][x0] * (1 - fx) + matrix[y1][x1] * fx
        return top * (1 - fy) + bottom * fy

    def axis(n: int) -> List[float]:
        if n == 1:
            return [0.0] * points
        return [i * (n - 1) / (points - 1) for i in range(points)]

    result = []
    for y in reversed(axis(rows)):
        for x in axis(cols):
            result.append(round(sample(y, x), 3))
    return result


def build_telemetry(status: Dict[str, Any], state: State, part_fan: str,
                    hotend_fan: str,
                    meta: Optional[Dict[str, Any]] = None,
                    extras: Optional[Dict[str, Any]] = None
                    ) -> Dict[str, Any]:
    """Build the telemetry kwargs for Printer.telemetry().

    `status` is the result of a Moonraker objects query. Missing values are
    left as None; the SDK drops them before sending.
    """
    meta = meta or {}
    extruder = status.get("extruder", {})
    bed = status.get("heater_bed", {})
    toolhead = status.get("toolhead", {})
    gcode_move = status.get("gcode_move", {})
    print_stats = status.get("print_stats", {})
    part = status.get(part_fan, {})
    hotend = status.get(hotend_fan, {})

    data: Dict[str, Any] = {
        "temp_nozzle": _round(extruder.get("temperature")),
        "target_nozzle": _round(extruder.get("target")),
        "temp_bed": _round(bed.get("temperature")),
        "target_bed": _round(bed.get("target")),
        "fan_print": _rpm(part),
        "target_fan_print": _power(part),
        "fan_hotend": _rpm(hotend),
        "fan_extruder": _rpm(hotend),
        "target_fan_hotend": _power(hotend),
        "target_fan_extruder": _power(hotend),
    }

    if gcode_move.get("speed_factor") is not None:
        data["speed"] = int(round(gcode_move["speed_factor"] * 100))
    if gcode_move.get("extrude_factor") is not None:
        data["flow"] = int(round(gcode_move["extrude_factor"] * 100))

    position = toolhead.get("position")
    if position and len(position) >= 3:
        data["axis_x"] = _round(position[0], 2)
        data["axis_y"] = _round(position[1], 2)
        data["axis_z"] = _round(position[2], 2)

    extras = extras or {}
    for key in ("material", "total_print_time", "total_filament"):
        if extras.get(key) is not None:
            data[key] = extras[key]

    slot = build_slot_telemetry(status.get("mmu", {}), extruder, part, hotend)
    if slot is not None:
        data["slot"] = slot
        material = active_gate_material(status["mmu"])
        if material:
            # The filament in the extruder, rather than the Spoolman spool
            extras = dict(extras, material=material)
            data["material"] = material

    if state in IN_PRINT:
        progress = status.get("display_status", {}).get("progress")
        if progress is None:
            progress = status.get("virtual_sdcard", {}).get("progress", 0.0)
        progress = progress or 0.0
        print_duration = print_stats.get("print_duration") or 0.0
        estimated = meta.get("estimated_time")
        data["progress"] = int(progress * 100)
        data["time_printing"] = int(print_stats.get("total_duration") or 0)
        data["time_remaining"] = time_remaining(print_duration, progress,
                                                estimated)
        data["inaccurate_estimates"] = not estimated
        data["material"] = (extras.get("material")
                            or material_from_metadata(meta))

    return data


# --- MMU (Happy Hare) -------------------------------------------------------

# Connect's MMU3 has 5 slots; slots are numbered from 1, gates from 0
MMU_SLOTS = 5

# Happy Hare's filament_pos values (mmu_constants.py)
FILAMENT_POS_UNLOADED = 0
FILAMENT_POS_HOMED_GATE = 1
FILAMENT_POS_EXTRUDER_ENTRY = 7

# Happy Hare's gate_status: -1 unknown, 0 empty, 1 available, 2 from buffer
GATE_EMPTY = 0


def mmu_enabled(mmu: Dict[str, Any]) -> bool:
    return bool(mmu.get("enabled"))


def active_slot(mmu: Dict[str, Any]) -> int:
    """Connect's active slot: 1-5, or 0 when no filament is out of a gate
    (PrusaLink reports the MMU's "no slot" 99 as 0 too)."""
    gate = mmu.get("gate")
    if not isinstance(gate, int) or not 0 <= gate < MMU_SLOTS:
        return 0  # unknown (-1), bypass (-2), or a gate Connect can't show
    pos = mmu.get("filament_pos")
    if not isinstance(pos, int) or pos <= FILAMENT_POS_UNLOADED:
        return 0
    return gate + 1


def _gate_value(mmu: Dict[str, Any], key: str, gate: int) -> Any:
    values = mmu.get(key) or []
    return values[gate] if gate < len(values) else None


def slot_materials(mmu: Dict[str, Any]) -> List[str]:
    """Material in each of Connect's slots; "" for an empty gate or one
    with no material set."""
    gates = min(int(mmu.get("num_gates") or MMU_SLOTS), MMU_SLOTS)
    return [("" if _gate_value(mmu, "gate_status", gate) == GATE_EMPTY
             else _gate_value(mmu, "gate_material", gate) or "")
            for gate in range(gates)]


def active_gate_material(mmu: Dict[str, Any]) -> Optional[str]:
    slot = active_slot(mmu) if mmu_enabled(mmu) else 0
    if not slot:
        return None
    return _gate_value(mmu, "gate_material", slot - 1) or None


def mmu_state_code(mmu: Dict[str, Any]) -> int:
    """Happy Hare's action as one of the MMU progress codes PrusaLink sends
    (its MMU_PROGRESS_MAP). 0 is "OK"; actions with no MMU counterpart
    (heating, tip forming, purging) also report 0."""
    action = mmu.get("action") or "Idle"
    pos = mmu.get("filament_pos")
    pos = pos if isinstance(pos, int) else -1
    if action == "Loading":
        if pos < FILAMENT_POS_HOMED_GATE:
            return 5  # Feeding to FINDA
        if pos < FILAMENT_POS_EXTRUDER_ENTRY:
            return 6  # Feeding to extruder
        return 7  # Feeding to nozzle
    if action == "Loading Ext":
        return 7  # Feeding to nozzle
    if action == "Unloading":
        if pos > FILAMENT_POS_HOMED_GATE:
            return 3  # Unloading to FINDA
        return 25  # Retract from FINDA
    return MMU_ACTION_CODES.get(action, 0)


MMU_ACTION_CODES = {
    "Exiting Ext": 3,  # Unloading to FINDA
    "Cutting Tip": 21,  # Performing cut
    "Cutting Filament": 21,
    "Homing": 26,
    "Selecting": 18,  # Selecting fil. slot
    "Checking": 5,  # Feeding to FINDA (gate checks)
    "Preload": 5,
}


def build_slot_telemetry(mmu: Dict[str, Any], extruder: Dict[str, Any],
                         part: Dict[str, Any], hotend: Dict[str, Any]
                         ) -> Optional[Dict[str, Any]]:
    """The "slot" telemetry PrusaLink sends for an MMU3, from Happy Hare.

    Shape: {"active": n, "state": code, "1": {...}, ..., "5": {...}}. Each
    slot has its material; the active one also gets the nozzle temperature
    and fan speeds, like PrusaLink does.
    """
    if not mmu_enabled(mmu):
        return None
    active = active_slot(mmu)
    data: Dict[str, Any] = {"active": active, "state": mmu_state_code(mmu)}
    for gate, material in enumerate(slot_materials(mmu)):
        # Buddy firmware sends "" for a slot with no material
        slot: Dict[str, Any] = {"material": material}
        if gate + 1 == active:
            slot["temp"] = _round(extruder.get("temperature"))
            slot["fan_hotend"] = _rpm(hotend)
            slot["fan_print"] = _rpm(part)
        data[str(gate + 1)] = slot
    return data


def mmu_error(mmu: Dict[str, Any]) -> Optional[str]:
    """Happy Hare's reason for pausing the print on an MMU error, or None.

    Happy Hare sets print_state "pause_locked" until the user unlocks or
    resumes (MMU_UNLOCK / RESUME).
    """
    if not mmu_enabled(mmu) or mmu.get("print_state") != "pause_locked":
        return None
    return (mmu.get("reason_for_pause") or "MMU error").strip()


# Happy Hare error messages -> Prusa MMU error codes (the "04xxx" codes
# PrusaLink sends in SLOT_EVENT; Connect shows the matching help text).
# Only clear matches are listed: a wrong code would show the wrong advice.
MMU_ERROR_CODES = [
    ("did not exit gate", "04102"),  # FINDA filament stuck
    ("stuck in extruder", "04104"),  # FSENSOR filament stuck
    ("toolhead sensor", "04103"),  # FSENSOR didn't trigger
    ("extruder entr", "04108"),  # Loading to extruder failed
    ("homing idler", "04125"),  # Idler homing failed
    ("selector", "04116"),  # Selector move failed
    ("already loaded", "04501"),  # Filament already loaded
]


def mmu_error_code(reason: str) -> Optional[str]:
    text = reason.lower()
    for needle, code in MMU_ERROR_CODES:
        if needle in text:
            return code
    return None
