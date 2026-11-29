"""MMU support: Happy Hare reported to Connect the way PrusaLink reports an
MMU3 on a stock MK3S."""
import copy

import pytest
from prusa.connect.printer.const import Event, Source, State

from klipper_connect.bridge import Bridge
from klipper_connect.moonraker import Moonraker
from klipper_connect.state import (StateTracker, active_slot,
                                   build_slot_telemetry, mmu_error,
                                   mmu_error_code, mmu_state_code)

from test_bridge import bridge  # noqa: F401 - pytest fixture
from test_bridge import drain, events, make_config, run_command

# Happy Hare 4.1.0 on a real MK3S + MMU3 (idle, nothing loaded), trimmed to
# the fields klipper-connect reads
MMU = {
    "enabled": True,
    "num_gates": 5,
    "print_state": "initialized",
    "gate": 0,
    "tool": 0,
    "filament": "Unloaded",
    "filament_pos": 0,
    "action": "Idle",
    "reason_for_pause": "",
    "is_paused": False,
    "gate_status": [2, 1, -1, -1, -1],
    "gate_material": ["PLA", "PLA", "", "", ""],
    "gate_filament_name": ["Matte PLA Blue", "Dandelion Yellow", "", "", ""],
    "gate_color": ["0050ef", "f0e130", "", "", ""],
    "gate_temperature": [220, 220, 200, 200, 200],
    "gate_spool_id": [18, 12, -1, -1, -1],
}
MMU_MACHINE = {"happy_hare_version": "4.1.0", "num_units": 1, "num_gates": 5}

EXTRUDER = {"temperature": 215.04, "target": 220.0}
PART = {"speed": 0.5, "rpm": 3000.0}
HOTEND = {"speed": 1.0, "rpm": 6900.0}


def mmu(**changes):
    data = copy.deepcopy(MMU)
    data.update(changes)
    return data


# --- state functions --------------------------------------------------------


def test_no_slot_telemetry_without_an_mmu():
    assert build_slot_telemetry({}, EXTRUDER, PART, HOTEND) is None
    assert build_slot_telemetry(mmu(enabled=False), EXTRUDER, PART,
                                HOTEND) is None


def test_slot_telemetry_idle():
    slot = build_slot_telemetry(mmu(), EXTRUDER, PART, HOTEND)
    # Selector on gate 0 but the filament is parked: no active slot
    assert slot["active"] == 0
    assert slot["state"] == 0
    assert slot["1"] == {"material": "PLA"}
    assert slot["2"] == {"material": "PLA"}
    # Unknown gates (-1) keep whatever material they have: none here
    assert slot["3"] == {"material": ""}
    assert set(slot) == {"active", "state", "1", "2", "3", "4", "5"}


def test_slot_telemetry_loaded():
    data = mmu(gate=1, tool=1, filament="Loaded", filament_pos=10)
    slot = build_slot_telemetry(data, EXTRUDER, PART, HOTEND)
    assert slot["active"] == 2
    assert slot["2"] == {"material": "PLA", "temp": 215.0,
                         "fan_hotend": 6900, "fan_print": 3000}
    assert slot["1"] == {"material": "PLA"}


def test_empty_gate_has_no_material():
    data = mmu(gate_status=[0, 1, -1, -1, -1])
    slot = build_slot_telemetry(data, EXTRUDER, PART, HOTEND)
    assert slot["1"] == {"material": ""}


def test_active_slot():
    assert active_slot(mmu(gate=2, filament_pos=3)) == 3
    assert active_slot(mmu(gate=-1, filament_pos=10)) == 0  # unknown gate
    assert active_slot(mmu(gate=-2, filament_pos=10)) == 0  # bypass
    assert active_slot(mmu(gate=7, filament_pos=10)) == 0  # past slot 5
    assert active_slot(mmu(gate=0, filament_pos=-1)) == 0  # unknown pos


def test_more_gates_than_connect_shows():
    data = mmu(num_gates=8, gate_status=[1] * 8, gate_material=["PLA"] * 8)
    slot = build_slot_telemetry(data, EXTRUDER, PART, HOTEND)
    assert "5" in slot and "6" not in slot


@pytest.mark.parametrize("action,pos,code", [
    ("Idle", 0, 0),
    ("Loading", 0, 5),  # Feeding to FINDA
    ("Loading", 3, 6),  # Feeding to extruder (in the bowden)
    ("Loading", 8, 7),  # Feeding to nozzle
    ("Loading Ext", 9, 7),
    ("Unloading", 3, 3),  # Unloading to FINDA
    ("Unloading", 1, 25),  # Retract from FINDA
    ("Exiting Ext", 9, 3),
    ("Homing", 0, 26),
    ("Selecting", 0, 18),
    ("Cutting Tip", 10, 21),
    ("Heating", 0, 0),
    ("Forming Tip", 10, 0),
])
def test_state_codes(action, pos, code):
    assert mmu_state_code(mmu(action=action, filament_pos=pos)) == code


def test_mmu_error_only_while_pause_locked():
    assert mmu_error(mmu()) is None
    assert mmu_error(mmu(print_state="paused",
                         reason_for_pause="old")) is None
    locked = mmu(print_state="pause_locked",
                 reason_for_pause="Failed to reach toolhead sensor after "
                                  "moving 60.0mm\n")
    assert mmu_error(locked) == ("Failed to reach toolhead sensor after "
                                 "moving 60.0mm")
    assert mmu_error(mmu(print_state="pause_locked")) == "MMU error"
    assert mmu_error(mmu(enabled=False, print_state="pause_locked")) is None


@pytest.mark.parametrize("reason,code", [
    ("Failed to reach toolhead sensor after moving 60.0mm", "04103"),
    ("Filament did not exit gate homing sensor: mmu_gate", "04102"),
    ("No encoder movement: Concluding filament is stuck in extruder",
     "04104"),
    ("Failed to reach extruder entry sensor after moving 30.0mm", "04108"),
    ("Homing idler failed. Klipper reports: x", "04125"),
    ("Failed to locate selector index for gate 2", "04116"),
    ("Runout detected on gate 1\nEndlessSpool mode is off", None),
])
def test_error_codes(reason, code):
    assert mmu_error_code(reason) == code


def test_tracker_attention_on_mmu_error():
    tracker = StateTracker(clock=lambda: 0.0)
    assert tracker.update("ready", "paused", "Ready", False) == State.PAUSED
    assert tracker.update("ready", "paused", "Ready", False,
                          mmu_error=True) == State.ATTENTION
    # Only a paused print can be ATTENTION
    assert tracker.update("ready", "printing", "Printing", False,
                          mmu_error=True) == State.PRINTING


# --- bridge -----------------------------------------------------------------


@pytest.fixture
def mmu_bridge(tmp_path, moonraker):
    moonraker.status["mmu"] = mmu()
    moonraker.status["mmu_machine"] = dict(MMU_MACHINE)
    cfg = make_config(tmp_path)
    (tmp_path / "gcodes" / "cube.gcode").write_text("G28\n")
    b = Bridge(cfg, Moonraker(moonraker.url))
    b.setup()
    yield b
    b.stop()


def test_info_reports_the_mmu(mmu_bridge):
    drain(mmu_bridge.printer)
    mmu_bridge.poll()
    data = events(drain(mmu_bridge.printer), Event.INFO)[0].data
    assert data["mmu"] == {"enabled": True, "version": "4.1.0"}
    assert data["slots"] == 5
    # One tool per slot, like Buddy firmware with an MMU
    tools = data["tools"]
    assert sorted(tools) == ["1", "2", "3", "4", "5"]
    assert tools["1"] == {"material": "PLA", "nozzle_diameter": 0.4,
                          "high_flow": False, "hardened": False}
    assert tools["3"]["material"] == "---"
    assert "prusalink" in data  # still reported as PrusaLink


def test_info_resent_when_a_gate_material_changes(mmu_bridge, moonraker):
    mmu_bridge.poll()
    drain(mmu_bridge.printer)
    mmu_bridge.poll()
    assert not events(drain(mmu_bridge.printer), Event.INFO)
    moonraker.status["mmu"]["gate_status"][2] = 1
    moonraker.status["mmu"]["gate_material"][2] = "PETG"
    mmu_bridge.poll()
    data = events(drain(mmu_bridge.printer), Event.INFO)[0].data
    assert data["tools"]["3"]["material"] == "PETG"


def test_info_without_an_mmu(bridge):
    drain(bridge.printer)
    bridge.poll()
    data = events(drain(bridge.printer), Event.INFO)[0].data
    assert data["mmu"] == {"enabled": False}
    assert "slots" not in data and "tools" not in data
    assert "slot" not in bridge.telemetry()


def test_info_resent_when_mmu_is_disabled(mmu_bridge, moonraker):
    mmu_bridge.poll()
    drain(mmu_bridge.printer)
    moonraker.status["mmu"]["enabled"] = False  # MMU ENABLE=0
    mmu_bridge.poll()
    data = events(drain(mmu_bridge.printer), Event.INFO)[0].data
    assert data["mmu"] == {"enabled": False}
    assert "slot" not in mmu_bridge.telemetry()
    mmu_bridge.poll()
    assert not events(drain(mmu_bridge.printer), Event.INFO)


def test_telemetry_has_slots_and_active_material(mmu_bridge, moonraker):
    moonraker.status["mmu"].update(gate=1, filament="Loaded",
                                   filament_pos=10)
    moonraker.status["mmu"]["gate_material"][1] = "PETG"
    mmu_bridge.poll()
    mmu_bridge.refresh_extras(force=True)  # Spoolman's spool is PLA
    data = mmu_bridge.telemetry()
    assert data["slot"]["active"] == 2
    assert data["slot"]["2"]["material"] == "PETG"
    # The filament actually in the extruder wins over the Spoolman spool
    assert data["material"] == "PETG"


def test_mmu_error_is_attention_with_slot_event(mmu_bridge, moonraker):
    moonraker.status["mmu"].update(gate=0, filament="Loaded",
                                   filament_pos=10)
    moonraker.set_print("printing", "cube.gcode", progress=0.4)
    assert mmu_bridge.poll() == State.PRINTING
    drain(mmu_bridge.printer)

    moonraker.set_print("paused", "cube.gcode", progress=0.4)
    moonraker.status["mmu"].update(
        print_state="pause_locked",
        reason_for_pause="Failed to reach toolhead sensor after moving 60mm")
    assert mmu_bridge.poll() == State.ATTENTION
    items = drain(mmu_bridge.printer)
    changed = events(items, Event.STATE_CHANGED)[-1]
    assert changed.source == Source.SLOT
    assert changed.state == State.ATTENTION
    assert "toolhead sensor" in changed.reason
    slot_events = events(items, Event.SLOT_EVENT)
    assert [e.data["code"] for e in slot_events] == ["04103"]
    # The job carries on: progress still reported, job not ended
    assert mmu_bridge.job is not None
    assert mmu_bridge.telemetry()["progress"] == 40

    # No repeat while the same error stays
    mmu_bridge.poll()
    assert not events(drain(mmu_bridge.printer), Event.SLOT_EVENT)

    # Resume is allowed from ATTENTION (Happy Hare's RESUME)
    evts = run_command(mmu_bridge.printer, "RESUME_PRINT", command_id=5)
    assert evts[-1].event == Event.FINISHED
    assert moonraker.posts("/printer/print/resume")

    # Fixed and resumed
    moonraker.set_print("printing", "cube.gcode", progress=0.4)
    moonraker.status["mmu"].update(print_state="printing",
                                   reason_for_pause="")
    assert mmu_bridge.poll() == State.PRINTING
    changed = events(drain(mmu_bridge.printer), Event.STATE_CHANGED)[-1]
    assert changed.source == Source.FIRMWARE


def test_unknown_mmu_error_is_attention_without_code(mmu_bridge, moonraker):
    moonraker.set_print("paused", "cube.gcode")
    moonraker.status["mmu"].update(print_state="pause_locked",
                                   reason_for_pause="Runout detected on 1")
    assert mmu_bridge.poll() == State.ATTENTION
    assert not events(drain(mmu_bridge.printer), Event.SLOT_EVENT)
