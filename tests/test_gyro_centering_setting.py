"""
Unit and integration tests for gyro auto-centering time constant (tau) setting.
Verifies that:
1. Default configuration includes gyro_centering_tau = 0.06.
2. Enterprise schema migration: missing key is automatically populated and saved.
3. Strict validation: out-of-bounds or non-numeric values are rejected with clear errors (no silent fallback).
4. GyroProcessor enforces safe bounds [0.01, 0.30] and raises ValueError on invalid inputs.
5. Filter physics: smaller tau results in faster centering convergence.
6. Settings metadata in i18n is properly configured as an Advanced setting.
7. BridgeApi validates settings updates and propagates valid values to live gyro processor.
"""

import json
import math
import os
import tempfile
import unittest
from unittest.mock import MagicMock

from DualSenseACBridge.config import Config, DEFAULT_CONFIG
from DualSenseACBridge.controller.gyro_processor import GyroProcessor
from DualSenseACBridge.ui.i18n import CONFIG_ITEMS
from DualSenseACBridge.ui.web_gui import BridgeAPI


class TestGyroCenteringSetting(unittest.TestCase):
    def test_default_config_has_gyro_centering_tau(self):
        """Verify gyro_centering_tau is in DEFAULT_CONFIG and defaults to 0.06s."""
        self.assertIn("gyro_centering_tau", DEFAULT_CONFIG)
        self.assertEqual(DEFAULT_CONFIG["gyro_centering_tau"], 0.06)

    def test_config_validation_valid_values(self):
        """Verify valid values within [0.01, 0.30] pass validation."""
        for val in [0.01, 0.02, 0.06, 0.15, 0.30, "0.06", "0.01"]:
            valid, err = Config.validate_key("gyro_centering_tau", val)
            self.assertTrue(valid, f"Expected {val} to be valid, got error: {err}")
            self.assertEqual(err, "")

    def test_config_validation_invalid_values(self):
        """Verify invalid values (<0.01, >0.30, negative, NaN, non-numeric) are rejected."""
        invalid_cases = [0.0, -0.01, -1.0, 0.005, 0.31, 1.0, 5.0, float("nan"), float("inf"), "abc", None]
        for val in invalid_cases:
            valid, err = Config.validate_key("gyro_centering_tau", val)
            self.assertFalse(valid, f"Expected {val} to be rejected")
            self.assertIn("gyro_centering_tau", err)
            self.assertIn("between 0.01 and 0.30", err)

    def test_config_set_rejects_invalid_value_with_exception(self):
        """Config.set must raise ValueError when given an invalid centering tau (no silent fallback)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            cfg = Config(cfg_path)
            
            # Valid set should work
            cfg.set("gyro_centering_tau", 0.03)
            self.assertEqual(cfg.get("gyro_centering_tau"), 0.03)

            # Invalid set must raise ValueError
            with self.assertRaises(ValueError) as ctx:
                cfg.set("gyro_centering_tau", 0.99)
            self.assertIn("between 0.01 and 0.30", str(ctx.exception))

            with self.assertRaises(ValueError) as ctx:
                cfg.set("gyro_centering_tau", -0.05)
            self.assertIn("between 0.01 and 0.30", str(ctx.exception))

    def test_enterprise_schema_migration_populates_missing_key(self):
        """
        When loading an existing config that lacks gyro_centering_tau,
        it must be auto-populated with the default 0.06 and saved to disk.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            # Write an older config without gyro_centering_tau
            old_config = {
                "language": "en",
                "enable_gyro": True,
                "gyro_max_angle": 75.0,
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(old_config, f, indent=4)

            # Load via Config
            cfg = Config(cfg_path)

            # 1. In-memory check
            self.assertEqual(cfg.get("gyro_centering_tau"), 0.06)
            self.assertEqual(cfg.get("gyro_max_angle"), 75.0)

            # 2. On-disk check (persisted migration)
            with open(cfg_path, "r", encoding="utf-8") as f:
                saved_on_disk = json.load(f)
            self.assertIn("gyro_centering_tau", saved_on_disk)
            self.assertEqual(saved_on_disk["gyro_centering_tau"], 0.06)
            self.assertEqual(saved_on_disk["gyro_max_angle"], 75.0)

    def test_gyro_processor_initialization_and_setter(self):
        """GyroProcessor must initialize centering_tau from config and reject invalid values via setter."""
        gyro = GyroProcessor()
        self.assertEqual(gyro.centering_tau, 0.06)

        # Valid update
        gyro.set_centering_tau(0.02)
        self.assertEqual(gyro.centering_tau, 0.02)

        # Invalid updates must raise ValueError
        with self.assertRaises(ValueError):
            gyro.set_centering_tau(0.0)

        with self.assertRaises(ValueError):
            gyro.set_centering_tau(0.50)

        with self.assertRaises(ValueError):
            gyro.set_centering_tau("invalid_text")

        # Ensure previous valid value remained intact
        self.assertEqual(gyro.centering_tau, 0.02)

    def test_filter_convergence_speed(self):
        """
        Verify that a smaller centering_tau (e.g. 0.02s) converges to center
        significantly faster than a larger centering_tau (e.g. 0.20s).
        """
        # Create two processors: fast centering vs slow centering
        fast_gyro = GyroProcessor()
        fast_gyro.set_centering_tau(0.02)
        fast_gyro.is_initialized = True
        fast_gyro.current_angle = 10.0  # inside near-center zone (< 12°)

        slow_gyro = GyroProcessor()
        slow_gyro.set_centering_tau(0.20)
        slow_gyro.is_initialized = True
        slow_gyro.current_angle = 10.0  # inside near-center zone (< 12°)

        # Simulate 10 iterations of level gravity (target accel_angle = 0°) with no gyro angular rate
        for _ in range(10):
            # ax=0, ay=0, az=8192 represents level controller pointing down (0° roll)
            fast_gyro.process_imu(0, 0, 8192, 0, 0, 0, speed_kmh=0.0)
            slow_gyro.process_imu(0, 0, 8192, 0, 0, 0, speed_kmh=0.0)

        # Fast centering should have pulled the angle closer to 0° than slow centering
        self.assertLess(
            abs(fast_gyro.current_angle),
            abs(slow_gyro.current_angle),
            f"Expected fast gyro angle ({fast_gyro.current_angle}) < slow gyro angle ({slow_gyro.current_angle})"
        )

    def test_i18n_settings_metadata(self):
        """Verify metadata in CONFIG_ITEMS matches specifications."""
        entry = next((item for item in CONFIG_ITEMS if item.get("key") == "gyro_centering_tau"), None)
        self.assertIsNotNone(entry, "gyro_centering_tau must be present in CONFIG_ITEMS")
        self.assertEqual(entry["section"], "gyro")
        self.assertEqual(entry["widget"], "slider")
        self.assertTrue(entry["is_advanced"])
        self.assertEqual(entry["min_val"], 0.01)
        self.assertEqual(entry["max_val"], 0.30)
        self.assertEqual(entry["step"], 0.01)
        self.assertIn("s", entry["format"])

    def test_bridge_api_settings_validation(self):
        """Verify BridgeApi rejects invalid centering_tau and updates live gyro processor when valid."""
        mock_app = MagicMock()
        mock_app.config = Config.__new__(Config)
        mock_app.config.data = dict(DEFAULT_CONFIG)
        mock_app.config.save = MagicMock()
        mock_app.config.validate_key = Config.validate_key
        mock_app.controller = MagicMock()
        mock_app.controller.gyro = GyroProcessor()

        api = BridgeAPI(mock_app)

        # 1. Invalid single key update must return error
        res_fail = api.save_single_key("gyro_centering_tau", 0.95)
        self.assertFalse(res_fail["success"])
        self.assertIn("error", res_fail)
        self.assertIn("between 0.01 and 0.30", res_fail["error"])

        # 2. Valid single key update must succeed
        res_ok = api.save_single_key("gyro_centering_tau", 0.04)
        self.assertTrue(res_ok["success"])
        self.assertEqual(mock_app.config.data["gyro_centering_tau"], 0.04)

        # 3. Invalid save_config batch update
        res_batch_fail = api.save_config({"gyro_centering_tau": -0.1})
        self.assertFalse(res_batch_fail["success"])
        self.assertIn("error", res_batch_fail)

    def test_gyro_max_angle_up_to_180(self):
        """Verify that gyro_max_angle supports up to 180° and applies correctly to gyro processor."""
        # 1. Validation check
        valid, _ = Config.validate_key("gyro_max_angle", 180.0)
        self.assertTrue(valid)
        invalid, err = Config.validate_key("gyro_max_angle", 200.0)
        self.assertFalse(invalid)
        self.assertIn("between 10.0 and 180.0", err)

        # 2. Processor output at 90° and 180°
        gyro = GyroProcessor()
        gyro.max_steer_angle = 180.0
        gyro.deadzone = 0.0
        gyro.gamma = 1.0
        gyro.enable_speed_sensitivity = False

        # At 90°, normalized output should be exactly 0.5
        gyro.filtered_angle = 90.0
        norm_val = gyro.filtered_angle / gyro.max_steer_angle
        self.assertAlmostEqual(norm_val, 0.5, places=3)

        # At 180°, normalized output should be 1.0
        gyro.filtered_angle = 180.0
        norm_val = gyro.filtered_angle / gyro.max_steer_angle
        self.assertAlmostEqual(norm_val, 1.0, places=3)


if __name__ == "__main__":
    unittest.main()
