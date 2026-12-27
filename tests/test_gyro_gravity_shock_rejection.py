"""
Unit tests for Gyro Gravity Shock Rejection (accelerometer shock decoupling).
Verifies that:
1. At nominal 1.0G (normal holding), accelerometer correction is fully active.
2. During high-g mechanical vibration / haptic kick shocks (|total_g - 1.0| > 15%),
   accelerometer weight is rejected (zeroed) so steering does not jerk.
3. Steering output remains stable when high-g accelerometer spikes occur with zero net gyro rotation.
"""

import math
import time
import unittest
from unittest import mock

from DualSenseACBridge.controller.gyro_processor import GyroProcessor, ACCEL_SCALE_G


class TestGyroGravityShockRejection(unittest.TestCase):
    def setUp(self):
        self.processor = GyroProcessor()
        self.processor.enabled = True
        self.processor.max_steer_angle = 65.0
        self.processor.deadzone = 0.0
        self.processor.gamma = 1.0

    def test_nominal_gravity_accel_weight_trusted(self):
        """At 1.0G static hold, accelerometer determines initial and steady state."""
        # 1.0G upright (az = 8192)
        out = self.processor.process_imu(
            ax_raw=0, ay_raw=0, az_raw=int(ACCEL_SCALE_G),
            gx_raw=0, gy_raw=0, gz_raw=0
        )
        self.assertAlmostEqual(self.processor.current_angle, 0.0, places=2)
        self.assertAlmostEqual(out, 0.0, places=2)

    def test_vibration_shock_rejection_prevents_steering_jerk(self):
        """
        Simulate a gear shift haptic vibration pulse.
        The actuator creates high mechanical acceleration (e.g. 2.0G total vector with ax spike).
        The gyro angular rate is zero (the player has not rotated the controller).
        Without shock rejection, ax spikes pull current_angle away from 0.
        With shock rejection, the high-G spike is rejected, keeping angle steady at 0.0.
        """
        # Step 1: Initialize at center (1.0G, 0 degrees)
        current_time = 100.0
        with unittest.mock.patch("time.perf_counter", side_effect=lambda: current_time):
            self.processor.process_imu(
                ax_raw=0, ay_raw=0, az_raw=int(ACCEL_SCALE_G),
                gx_raw=0, gy_raw=0, gz_raw=0
            )

        # Step 2: Inject 60ms (15 frames at 250Hz, dt=4ms) of 2.06G vibration shock on X-axis
        # Actuator shock: ax = 1.8G, az = 1.0G -> total = sqrt(1.8^2 + 1.0^2) = 2.06G (far above 1.15G)
        shock_ax = int(1.8 * ACCEL_SCALE_G)
        shock_az = int(1.0 * ACCEL_SCALE_G)

        for _ in range(15):
            current_time += 0.004
            with unittest.mock.patch("time.perf_counter", side_effect=lambda: current_time):
                self.processor.process_imu(
                    ax_raw=shock_ax, ay_raw=0, az_raw=shock_az,
                    gx_raw=0, gy_raw=0, gz_raw=0
                )

        # With shock rejection, current_angle must NOT be pulled by the vibration spike
        # (Must stay within 1.0 degree of center instead of jumping to -30° ... -40°)
        self.assertLess(
            abs(self.processor.current_angle),
            1.5,
            f"Steering jerked to {self.processor.current_angle:.2f}° during vibration shock!"
        )

    def test_accel_gravity_confidence_metrics(self):
        """Test that get_gravity_confidence or accel rejection logic properly classifies G loads."""
        # Check that processor has gravity shock rejection calculation helper or attribute
        self.assertTrue(
            hasattr(self.processor, "compute_gravity_weight"),
            "GyroProcessor should provide compute_gravity_weight method"
        )
        # 1.0G -> 1.0 weight
        self.assertAlmostEqual(self.processor.compute_gravity_weight(1.0), 1.0, places=2)
        # 1.10G (within 15%) -> 1.0 weight
        self.assertAlmostEqual(self.processor.compute_gravity_weight(1.10), 1.0, places=2)
        # 0.90G (within 15%) -> 1.0 weight
        self.assertAlmostEqual(self.processor.compute_gravity_weight(0.90), 1.0, places=2)
        # 1.80G (vibration shock) -> 0.0 weight
        self.assertAlmostEqual(self.processor.compute_gravity_weight(1.80), 0.0, places=2)
        # 0.40G (free-fall / violent oscillation drop) -> 0.0 weight
        self.assertAlmostEqual(self.processor.compute_gravity_weight(0.40), 0.0, places=2)


if __name__ == "__main__":
    unittest.main()
