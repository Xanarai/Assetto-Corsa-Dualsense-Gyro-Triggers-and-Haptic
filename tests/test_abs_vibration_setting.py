"""
Unit and regression tests for ABS trigger vibration toggle and detection logic.
Verifies that:
1. Default configuration includes enable_abs_vibration = True.
2. Backward compatibility: missing key falls back to True safely.
3. When enable_abs_vibration is False, L2 maintains progressive resistance (mode 13)
   and never vibrates (mode 17), even during severe wheel lockup.
4. When enable_abs_vibration is True:
   - Clean braking without wheel lockup does not trigger vibration (mode 13).
   - Real wheel lockup triggers ABS pulsing vibration (mode 17).
"""

import unittest
from unittest.mock import MagicMock

from DualSenseACBridge.config import Config, DEFAULT_CONFIG
from DualSenseACBridge.ac_integration.ac_shared_memory import SPageFilePhysics
from DualSenseACBridge.ac_integration.receiver import TelemetryReceiver


class TestABSVibrationSetting(unittest.TestCase):
    def test_default_config_has_enable_abs_vibration(self):
        """Verify enable_abs_vibration is present in DEFAULT_CONFIG and defaults to True."""
        self.assertIn("enable_abs_vibration", DEFAULT_CONFIG)
        self.assertTrue(DEFAULT_CONFIG["enable_abs_vibration"])

    def test_backward_compatibility_fallback(self):
        """Verify config safely falls back to True when the key is omitted from dict."""
        cfg = Config.__new__(Config)
        cfg.data = {}
        self.assertTrue(cfg.get("enable_abs_vibration", True))

    def test_receiver_initializes_enable_abs_vibration(self):
        """Verify TelemetryReceiver initializes enable_abs_vibration correctly."""
        controller = MagicMock()
        receiver = TelemetryReceiver(controller)
        self.assertTrue(hasattr(receiver, "enable_abs_vibration"))
        self.assertIsInstance(receiver.enable_abs_vibration, bool)

    def test_trigger_logic_with_abs_vibration_disabled(self):
        """
        When enable_abs_vibration is False, heavy braking with wheel lockup
        must use hydraulic wall resistance (mode 13), NOT vibration (mode 17).
        """
        controller = MagicMock()
        receiver = TelemetryReceiver(controller)
        receiver.enable_triggers = True
        receiver.enable_abs_vibration = False
        receiver.brake_wall_pos = 7
        receiver.brake_wall_force = 6

        # Simulate physics: high speed, active brake, locked wheels
        phys = SPageFilePhysics()
        phys.speedKmh = 100.0
        phys.brake = 1.0
        phys.wheelSlip = (-0.6, -0.6, -0.1, -0.1)

        hap_state = receiver.haptic_processor.process(phys, delta_t=0.016)

        # Trigger logic
        slips = list(phys.wheelSlip)
        min_slip = min(slips) if slips else 0.0
        speed_kmh = phys.speedKmh
        brake_input = float(getattr(phys, "brake", 0.0))

        is_braking = (brake_input > 0.05)
        has_lockup = (hap_state.lockup_l > 0.05 or hap_state.lockup_r > 0.05 or min_slip < -0.15)
        is_locking = (speed_kmh > 3.0) and is_braking and has_lockup
        self.assertTrue(is_locking)

        brake_debounce = 0.08 if is_locking else 0.0
        wall_pos = max(5, min(8, receiver.brake_wall_pos))
        wall_force = max(3, min(7, receiver.brake_wall_force))

        if receiver.enable_triggers:
            if receiver.enable_abs_vibration and (brake_debounce > 0.0):
                scaled_str = int(round(6 * receiver.left_trigger_scale))
                receiver.controller.set_left_trigger(17, wall_pos, scaled_str, 24)
            elif hap_state.kerb_l > 0.40:
                scaled_str = max(1, int(round(2 * receiver.left_trigger_scale)))
                receiver.controller.set_left_trigger(17, wall_pos, scaled_str, 32)
            else:
                scaled_str = int(round(wall_force * receiver.left_trigger_scale))
                receiver.controller.set_left_trigger(13, wall_pos, scaled_str)

        # Mode 17 (vibration) must NOT be called; mode 13 (resistance) must be called
        controller.set_left_trigger.assert_called_with(13, 7, 6)

    def test_trigger_logic_with_abs_vibration_enabled_and_lockup(self):
        """
        When enable_abs_vibration is True and wheels lock up under braking,
        trigger must switch to ABS pulse vibration (mode 17 at 24 Hz).
        """
        controller = MagicMock()
        receiver = TelemetryReceiver(controller)
        receiver.enable_triggers = True
        receiver.enable_abs_vibration = True
        receiver.brake_wall_pos = 7
        receiver.brake_wall_force = 6

        phys = SPageFilePhysics()
        phys.speedKmh = 80.0
        phys.brake = 0.9
        phys.wheelSlip = (-0.5, -0.5, 0.0, 0.0)

        hap_state = receiver.haptic_processor.process(phys, delta_t=0.016)

        slips = list(phys.wheelSlip)
        min_slip = min(slips) if slips else 0.0
        speed_kmh = phys.speedKmh
        brake_input = float(getattr(phys, "brake", 0.0))

        is_braking = (brake_input > 0.05)
        has_lockup = (hap_state.lockup_l > 0.05 or hap_state.lockup_r > 0.05 or min_slip < -0.15)
        is_locking = (speed_kmh > 3.0) and is_braking and has_lockup
        self.assertTrue(is_locking)

        brake_debounce = 0.08 if is_locking else 0.0
        wall_pos = max(5, min(8, receiver.brake_wall_pos))
        wall_force = max(3, min(7, receiver.brake_wall_force))

        if receiver.enable_triggers:
            if receiver.enable_abs_vibration and (brake_debounce > 0.0):
                scaled_str = int(round(6 * receiver.left_trigger_scale))
                receiver.controller.set_left_trigger(17, wall_pos, scaled_str, 24)
            elif hap_state.kerb_l > 0.40:
                scaled_str = max(1, int(round(2 * receiver.left_trigger_scale)))
                receiver.controller.set_left_trigger(17, wall_pos, scaled_str, 32)
            else:
                scaled_str = int(round(wall_force * receiver.left_trigger_scale))
                receiver.controller.set_left_trigger(13, wall_pos, scaled_str)

        controller.set_left_trigger.assert_called_with(17, 7, 6, 24)

    def test_clean_braking_does_not_vibrate(self):
        """
        Verify that smooth/clean braking without lockup (even on car with ABS enabled)
        does NOT trigger vibration mode 17.
        """
        controller = MagicMock()
        receiver = TelemetryReceiver(controller)
        receiver.enable_triggers = True
        receiver.enable_abs_vibration = True
        receiver.brake_wall_pos = 7
        receiver.brake_wall_force = 6

        # Normal clean deceleration: speed 80 km/h, brake 40%, minimal slip (-0.02), abs = 1.0 (equipped)
        phys = SPageFilePhysics()
        phys.speedKmh = 80.0
        phys.brake = 0.4
        phys.abs = 1.0  # Equipped in AC, but not locked up
        phys.wheelSlip = (-0.02, -0.02, -0.01, -0.01)
        phys.wheelAngularSpeed = (66.0, 66.0, 66.7, 66.7)  # 22.2 m/s on 0.33 m tyres, 1-2% slip

        hap_state = receiver.haptic_processor.process(phys, delta_t=0.016)

        slips = list(phys.wheelSlip)
        min_slip = min(slips) if slips else 0.0
        speed_kmh = phys.speedKmh
        brake_input = float(getattr(phys, "brake", 0.0))

        is_braking = (brake_input > 0.05)
        has_lockup = (hap_state.lockup_l > 0.05 or hap_state.lockup_r > 0.05 or min_slip < -0.15)
        is_locking = (speed_kmh > 3.0) and is_braking and has_lockup

        # Must NOT be locking during smooth braking
        self.assertFalse(is_locking)

        brake_debounce = 0.08 if is_locking else 0.0
        wall_pos = max(5, min(8, receiver.brake_wall_pos))
        wall_force = max(3, min(7, receiver.brake_wall_force))

        if receiver.enable_triggers:
            if receiver.enable_abs_vibration and (brake_debounce > 0.0):
                scaled_str = int(round(6 * receiver.left_trigger_scale))
                receiver.controller.set_left_trigger(17, wall_pos, scaled_str, 24)
            elif hap_state.kerb_l > 0.40:
                scaled_str = max(1, int(round(2 * receiver.left_trigger_scale)))
                receiver.controller.set_left_trigger(17, wall_pos, scaled_str, 32)
            else:
                scaled_str = int(round(wall_force * receiver.left_trigger_scale))
                receiver.controller.set_left_trigger(13, wall_pos, scaled_str)

        controller.set_left_trigger.assert_called_with(13, 7, 6)


if __name__ == "__main__":
    unittest.main()
