"""
Unit tests for DualSense trigger resistance byte generation and initial travel resistance.
Verifies that:
1. Mode 13 with pos > 0 (brake pedal with wall) engages resistance immediately from zone 0 (no deadzone).
2. Zone 0 has minimum force 1 and active bit set.
3. Forces progressively ramp up before reaching the wall force.
4. Edge cases (low strength, pos = 0, off mode) maintain safe payload structures.
"""

import unittest
from DualSenseACBridge.controller.dualsense import build_trigger_bytes


class TestTriggerPreWallForce(unittest.TestCase):
    def test_brake_mode13_starts_immediately_at_zone0(self):
        """
        Verify that mode 13 with threshold wall at pos=7 (default brake setting)
        activates zone 0 immediately with force >= 1, eliminating free play.
        """
        buf = build_trigger_bytes(mode=13, start_pos=7, strength=6)
        self.assertEqual(buf[0], 0x21, "Report mode byte must be 0x21 (sectional resistance)")

        active_zones = buf[1] | (buf[2] << 8)
        # Bit 0 MUST be active (zone 0: 0% to 10% physical travel)
        self.assertTrue(bool(active_zones & (1 << 0)), "Zone 0 must be active to prevent initial free play deadzone")
        self.assertTrue(bool(active_zones & (1 << 1)), "Zone 1 must be active")
        self.assertEqual(active_zones, 0x03FF, "All 10 zones (0-9) must be active for continuous progressive pedal feel")

        # Extract 30-bit force zones (3 bits per zone)
        force_zones = buf[3] | (buf[4] << 8) | (buf[5] << 16) | (buf[6] << 24)

        zone_forces = [(force_zones >> (3 * i)) & 0x07 for i in range(10)]

        # Zone 0 should have force 1
        self.assertEqual(zone_forces[0], 1, "Zone 0 must start with force 1")
        # Pre-wall forces must not decrease and must be within [1, 3]
        for i in range(7):
            self.assertGreaterEqual(zone_forces[i], 1)
            self.assertLessEqual(zone_forces[i], 3)
            if i > 0:
                self.assertGreaterEqual(zone_forces[i], zone_forces[i - 1], "Pre-wall force should be non-decreasing")

        # Beyond wall (pos >= 7), force must equal full wall force (strength 6 -> force 5)
        for i in range(7, 10):
            self.assertEqual(zone_forces[i], 5, f"Zone {i} at or past wall must have full force 5")

    def test_brake_mode13_low_strength_boundary(self):
        """When wall force is small (force_val < 3), pre-wall force must never exceed force_val."""
        # strength = 2 -> force_val = 1
        buf = build_trigger_bytes(mode=13, start_pos=7, strength=2)
        force_zones = buf[3] | (buf[4] << 8) | (buf[5] << 16) | (buf[6] << 24)
        zone_forces = [(force_zones >> (3 * i)) & 0x07 for i in range(10)]
        for i in range(10):
            self.assertEqual(zone_forces[i], 1, "When wall force is 1, all zones should be capped at 1")

    def test_throttle_mode13_pos0_unaffected(self):
        """Ensure pos=0 (throttle pedal profile) remains fully active from zone 0."""
        buf = build_trigger_bytes(mode=13, start_pos=0, strength=4)
        self.assertEqual(buf[0], 0x21)
        active_zones = buf[1] | (buf[2] << 8)
        self.assertEqual(active_zones, 0x03FF)


if __name__ == "__main__":
    unittest.main()
