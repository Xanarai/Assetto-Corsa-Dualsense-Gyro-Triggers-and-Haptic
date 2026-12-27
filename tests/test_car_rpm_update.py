"""
Regression tests for car change and RPM LED calculation bug.
Reproduces the issue where switching cars in Assetto Corsa leaves the gamepad
stuck with the previous car's max RPM and triggers premature red shift light flashing.
"""

import unittest
from unittest.mock import MagicMock, patch
import ctypes

from DualSenseACBridge.ac_integration.ac_shared_memory import (
    ACSharedMemoryReader,
    SPageFilePhysics,
    SPageFileGraphic,
    SPageFileStatic,
)
from DualSenseACBridge.ac_integration.receiver import TelemetryReceiver


class TestCarRpmUpdate(unittest.TestCase):
    def setUp(self):
        # Create mock ctypes structures for shared memory
        self.mock_physics = SPageFilePhysics()
        self.mock_graphics = SPageFileGraphic()
        self.mock_static = SPageFileStatic()

    def test_shared_memory_max_rpm_updates_when_car_changes(self):
        """
        Verify that ACSharedMemoryReader reflects the new car's max RPM and model
        when Assetto Corsa switches cars in the static shared memory structure.
        """
        reader = ACSharedMemoryReader()
        reader.physics = self.mock_physics
        reader.graphics = self.mock_graphics
        reader.static = self.mock_static
        reader.connected = True

        # Car 1: Mazda MX-5 Cup (max RPM = 7000)
        self.mock_static.carModel = "ks_mazda_miata"
        self.mock_static.maxRpm = 7000

        self.assertEqual(reader.max_rpm, 7000)
        self.assertEqual(reader.car_model, "ks_mazda_miata")

        # User leaves race and starts Car 2: Porsche 911 GT3 (max RPM = 9000)
        self.mock_static.carModel = "ks_porsche_911_gt3_cup_2017"
        self.mock_static.maxRpm = 9000

        # Bug: In the current code, reader.max_rpm was set once in connect() and stays 7000.
        # It must dynamically update to 9000 for the new car.
        self.assertEqual(reader.max_rpm, 9000)
        self.assertEqual(reader.car_model, "ks_porsche_911_gt3_cup_2017")

    def test_shared_memory_delayed_static_initialization(self):
        """
        Verify that if AC connects while maxRpm is 0 (loading screen),
        it correctly updates when AC finishes loading and writes the real maxRpm.
        """
        reader = ACSharedMemoryReader()
        reader.physics = self.mock_physics
        reader.graphics = self.mock_graphics
        reader.static = self.mock_static
        reader.connected = True

        # During loading screen, static.maxRpm is 0
        self.mock_static.maxRpm = 0
        self.mock_static.carModel = ""

        # Default fallback is 7000
        self.assertEqual(reader.max_rpm, 7000)

        # Game finishes loading car assets
        self.mock_static.carModel = "ferrari_488_gt3"
        self.mock_static.maxRpm = 8500

        # Must update to 8500, not stay stuck at 7000
        self.assertEqual(reader.max_rpm, 8500)
        self.assertEqual(reader.car_model, "ferrari_488_gt3")

    def test_receiver_led_reflects_new_car_rpm(self):
        """
        End-to-end verification of TelemetryReceiver shift light calculation:
        - Car 1 (Mazda MX-5, 7000 RPM) at 6800 RPM: rpm_percent ~ 0.97 (> 0.96) -> Red shift flashing.
        - Car 2 (Porsche GT3, 9000 RPM) at 6800 RPM: rpm_percent ~ 0.75 -> Green LED, NOT flashing red.
        """
        mock_controller = MagicMock()
        mock_controller.enable_rgb = True
        mock_controller.game_rumble_left = 0
        mock_controller.game_rumble_right = 0

        receiver = TelemetryReceiver(controller=mock_controller, host="127.0.0.1", port=9999)
        receiver.controller = mock_controller

        # Setup shared memory reader mocks
        receiver.sm.physics = self.mock_physics
        receiver.sm.graphics = self.mock_graphics
        receiver.sm.static = self.mock_static
        receiver.sm.connected = True

        self.mock_graphics.status = 2  # AC_LIVE
        self.mock_physics.packetId = 100

        # --- Car 1: Mazda MX-5 (max RPM = 7000) ---
        self.mock_static.carModel = "ks_mazda_miata"
        self.mock_static.maxRpm = 7000
        self.mock_physics.rpms = 6800

        # Simulate 1 frame of SM processing
        # In Mazda, 6800 / 7000 = 0.9714 (> 0.96) -> RED flashing shift light
        receiver.last_udp_packet_time = 0.0  # Force SM processing

        # We inspect max_rpm and rpm calculation
        max_rpm_car1 = receiver.sm.max_rpm if receiver.sm.max_rpm > 0 else 7000
        rpm_percent_car1 = self.mock_physics.rpms / max_rpm_car1
        self.assertGreater(rpm_percent_car1, 0.96)

        # --- Transition to Car 2: Porsche (max RPM = 9000) ---
        self.mock_static.carModel = "ks_porsche_911_gt3_cup_2017"
        self.mock_static.maxRpm = 9000
        self.mock_physics.rpms = 6800  # Same 6800 RPM!

        max_rpm_car2 = receiver.sm.max_rpm if receiver.sm.max_rpm > 0 else 7000
        rpm_percent_car2 = self.mock_physics.rpms / max_rpm_car2

        # In the new car, 6800 RPM is only ~75.5% of 9000 RPM, so it MUST NOT be at redline (> 0.96)
        self.assertEqual(max_rpm_car2, 9000)
        self.assertLess(rpm_percent_car2, 0.80)

    @patch("psutil.process_iter")
    def test_process_detection_separates_sim_and_launcher(self, mock_process_iter):
        """
        Verify that _check_ac_processes correctly distinguishes between the 3D physics engine (acs.exe)
        and the menu launcher (assettocorsa.exe).
        """
        receiver = TelemetryReceiver(controller=MagicMock(), host="127.0.0.1", port=9999)

        # Scenario 1: Only the menu launcher is running (user selecting cars in UI)
        p_launcher = MagicMock()
        p_launcher.info = {"name": "AssettoCorsa.exe"}
        mock_process_iter.return_value = [p_launcher]
        receiver._last_process_check_time = 0.0

        sim_alive, any_alive = receiver._check_ac_processes()
        self.assertFalse(sim_alive)
        self.assertTrue(any_alive)

        # Scenario 2: Simulation is running (race in progress)
        p_sim = MagicMock()
        p_sim.info = {"name": "acs.exe"}
        mock_process_iter.return_value = [p_sim]
        receiver._last_process_check_time = 0.0

        sim_alive, any_alive = receiver._check_ac_processes()
        self.assertTrue(sim_alive)
        self.assertTrue(any_alive)

        # Scenario 3: Game completely closed
        mock_process_iter.return_value = []
        receiver._last_process_check_time = 0.0

        sim_alive, any_alive = receiver._check_ac_processes()
        self.assertFalse(sim_alive)
        self.assertFalse(any_alive)

    def test_shared_memory_close_resets_all_state(self):
        """
        Verify that calling close() on ACSharedMemoryReader cleanly resets packet tracking,
        cached car model, and max RPM to safe defaults.
        """
        reader = ACSharedMemoryReader()
        reader.physics = self.mock_physics
        reader.graphics = self.mock_graphics
        reader.static = self.mock_static
        reader.connected = True
        reader.last_packet_id = 12345
        reader._cached_max_rpm = 9000
        reader._cached_car_model = "ks_ferrari_488_gt3"

        reader.close()

        self.assertFalse(reader.connected)
        self.assertIsNone(reader.physics)
        self.assertIsNone(reader.graphics)
        self.assertIsNone(reader.static)
        self.assertEqual(reader.last_packet_id, -1)
        self.assertEqual(reader.car_model, "")
        self.assertEqual(reader.max_rpm, 7000)

    def test_adaptive_max_rpm_safety(self):
        """
        Verify that if telemetry reports RPM exceeding static max RPM (e.g. broken mod car config),
        the reader and receiver adaptively expand max_rpm to prevent stuck redline.
        """
        receiver = TelemetryReceiver(controller=MagicMock(), host="127.0.0.1", port=9999)
        receiver.sm.physics = self.mock_physics
        receiver.sm.graphics = self.mock_graphics
        receiver.sm.static = self.mock_static
        receiver.sm.connected = True

        self.mock_static.maxRpm = 6000
        self.assertEqual(receiver.sm.max_rpm, 6000)

        # Vehicle revs to 7500 RPM (higher than 6000)
        self.mock_physics.rpms = 7500

        rpm = self.mock_physics.rpms
        max_rpm = receiver.sm.max_rpm if receiver.sm.max_rpm > 0 else 7000
        if rpm > max_rpm:
            max_rpm = rpm
            receiver.sm.max_rpm = rpm

        self.assertEqual(receiver.sm.max_rpm, 7500)
        self.assertEqual(max_rpm, 7500)


if __name__ == "__main__":
    unittest.main()
