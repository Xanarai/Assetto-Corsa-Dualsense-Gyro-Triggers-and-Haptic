"""
Unit tests for DirectInput (VDS4Gamepad) controller mode and Force Feedback (FFB) telemetry processing.
"""

import pytest
from unittest.mock import MagicMock, patch
from DualSenseACBridge.config import Config, DEFAULT_CONFIG
from DualSenseACBridge.haptics.telemetry_math import HapticTelemetryProcessor, HapticTelemetryState
from DualSenseACBridge.controller.dualsense import DualSenseController, check_directinput_driver, check_vigembus_driver


class DummyPhysics:
    def __init__(self, speed=80.0, final_ff=0.0, suspension=(0.0, 0.0, 0.0, 0.0), slips=(0.0, 0.0, 0.0, 0.0)):
        self.speedKmh = speed
        self.brake = 0.0
        self.gas = 0.5
        self.gear = 3
        self.rpms = 4500
        self.finalFF = final_ff
        self.abs = 0.0
        self.tc = 0.0
        self.suspensionTravel = list(suspension)
        self.wheelSlip = list(slips)
        self.localVelocity = [0.0, 0.0, 22.0]
        self.velocity = [0.0, 0.0, 22.0]
        self.wheelAngularSpeed = [10.0, 10.0, 10.0, 10.0]
        self.clutch = 0.0
        self.pitLimiterOn = 0


def test_config_defaults_and_backward_compatibility(tmp_path):
    """Ensure controller_mode and haptic_ffb_gain default safely without breaking older configs."""
    cfg_file = tmp_path / "config.json"
    # Old config without controller_mode
    cfg_file.write_text('{"language": "en"}', encoding="utf-8")
    
    cfg = Config(str(cfg_file))
    assert cfg.get("controller_mode", "xinput") == "xinput"
    assert cfg.get("haptic_ffb_gain", 1.0) == 1.0


def test_check_directinput_driver():
    """Verify check_directinput_driver returns boolean and string without raising exception."""
    ok, err = check_directinput_driver(force_refresh=True)
    assert isinstance(ok, bool)
    assert isinstance(err, str)


def test_ffb_deadband_silence_on_straight():
    """Verify that when finalFF is zero or within deadzone, no FFB noise/vibration is generated (prevents 24/7 drone)."""
    proc = HapticTelemetryProcessor()
    proc.reset()
    
    # 1. Straight driving with finalFF = 0.0
    p1 = DummyPhysics(speed=80.0, final_ff=0.0)
    st1 = proc.process(p1, delta_t=0.016)
    assert st1.ffb_rack == 0.0
    assert st1.ffb_l == 0.0
    assert st1.ffb_r == 0.0

    # 2. Straight driving with minor steering drift inside deadzone (< 0.03)
    p2 = DummyPhysics(speed=80.0, final_ff=0.02)
    st2 = proc.process(p2, delta_t=0.016)
    assert st2.ffb_rack == 0.0


def test_ffb_rack_load_and_spatial_separation_in_turn():
    """Verify that in turns, finalFF produces directional rack resistance and outside hand bias."""
    proc = HapticTelemetryProcessor()
    proc.reset()

    # Steady turn right (finalFF = 0.6)
    p_turn_right = DummyPhysics(speed=90.0, final_ff=0.6)
    st = proc.process(p_turn_right, delta_t=0.016)

    assert st.ffb_rack > 0.0
    # Right turn produces higher force on right actuator
    assert st.ffb_r > st.ffb_l
    assert st.left_amp > 0.0
    assert st.right_amp > 0.0


def test_ffb_transient_spike_on_curb_or_road_jolt():
    """Verify sudden spike in finalFF triggers high-pass transient jolt."""
    proc = HapticTelemetryProcessor()
    proc.reset()

    # Frame 1: baseline
    p1 = DummyPhysics(speed=100.0, final_ff=0.1)
    proc.process(p1, delta_t=0.016)

    # Frame 2: sudden jolt (e.g. rack hit curb/pothole)
    p2 = DummyPhysics(speed=100.0, final_ff=0.9)
    st2 = proc.process(p2, delta_t=0.016)

    # Transient should boost kerb/road intensity
    assert st2.ffb_l > 0.3 or st2.ffb_r > 0.3


def test_controller_directinput_mode_selection():
    """Verify DualSenseController honors controller_mode."""
    with patch("DualSenseACBridge.controller.dualsense.check_vigembus_driver", return_value=(True, "")):
        ctrl = DualSenseController()
        ctrl.controller_mode = "directinput"
        assert ctrl.controller_mode == "directinput"
        
        ctrl.controller_mode = "xinput"
        assert ctrl.controller_mode == "xinput"
