"""
Tests for DualSense Bluetooth Output Report CRC32 calculation and HID output report generation.
Ground truth: Sony DualSense Bluetooth HID Output Report (0x31) specification
and Linux kernel hid-playstation (drivers/hid/hid-playstation.c).
"""

import threading
import unittest
from unittest.mock import MagicMock
import zlib

from DualSenseACBridge.controller.dualsense import (
    DualSenseController,
    CONN_USB,
    CONN_BT,
    _compute_bt_crc,
)


class TestDualSenseCRC(unittest.TestCase):
    """
    Validates CRC32 calculation against canonical golden vectors
    and verifies USB vs Bluetooth report dispatch with complete hardware/env isolation.
    """

    def _create_isolated_controller(self, conn_type: int) -> DualSenseController:
        """
        Creates an isolated controller instance without host config or ViGEm dependencies.
        """
        controller = DualSenseController.__new__(DualSenseController)
        controller.dev = MagicMock()
        controller.conn_type = conn_type
        controller.lock = threading.Lock()
        controller._write_lock = threading.Lock()
        controller.left_trigger_data = [0] * 11
        controller.right_trigger_data = [0] * 11
        controller.motor_left = 0
        controller.motor_right = 0
        controller.enable_rumble = False
        controller.led_rgb = (0, 0, 0)
        controller.enable_rgb = True
        controller.player_leds = 0
        controller.enable_player_leds = True
        controller.packets_sent = 0
        controller.disconnect = MagicMock()
        return controller

    def test_golden_vector_crc_zeros(self):
        """
        Golden vector test:
        Report 0x31 followed by 73 zero bytes.
        Prefix: 0xA2 (BT HID Output header tag)
        Expected CRC32: 0xC30E1F7B (derived independently from Sony HID spec / IEEE 802.3)
        """
        buf = [0x31] + [0] * 73
        crc = _compute_bt_crc(buf)
        self.assertEqual(
            crc,
            0xC30E1F7B,
            f"Expected CRC 0xC30E1F7B for [0x31] + [0]*73, got 0x{crc:08X}",
        )

    def test_golden_vector_crc_realistic_packet(self):
        """
        Golden vector test with realistic payload:
        Report 0x31, sub-header [0x02, 0x10], valid flags [0x0C, 0x17],
        rumble [0x80, 0x40], and LED RGB [0xFF, 0x00, 0x7F].
        Canonical CRC32 value: 0x032BA436
        """
        payload = [0] * 74
        payload[0] = 0x31
        payload[1] = 0x02
        payload[2] = 0x10
        payload[3] = 0x0C
        payload[4] = 0x17
        payload[5] = 0x80
        payload[6] = 0x40
        payload[47] = 0xFF
        payload[48] = 0x00
        payload[49] = 0x7F

        expected_crc = 0x032BA436
        crc = _compute_bt_crc(payload)
        self.assertEqual(
            crc,
            expected_crc,
            f"Expected CRC 0x{expected_crc:08X}, got 0x{crc:08X}",
        )

    def test_compute_bt_crc_input_types(self):
        """
        Verifies _compute_bt_crc accepts list, bytes, and bytearray uniformly.
        """
        buf_list = [0x31] + [0] * 73
        buf_bytes = bytes(buf_list)
        buf_bytearray = bytearray(buf_list)

        crc_list = _compute_bt_crc(buf_list)
        crc_bytes = _compute_bt_crc(buf_bytes)
        crc_bytearray = _compute_bt_crc(buf_bytearray)

        self.assertEqual(crc_list, crc_bytes)
        self.assertEqual(crc_list, crc_bytearray)

    def test_bt_send_output_report_appends_correct_crc(self):
        """
        Verifies that send_output_report on Bluetooth builds a 78-byte packet
        with the correct CRC appended in bytes 74..77 in little-endian order.
        """
        controller = self._create_isolated_controller(CONN_BT)
        written_data = []

        def fake_write(data):
            written_data.append(bytes(data))
            return len(data)

        controller.dev.write.side_effect = fake_write

        success = controller._write_report()
        self.assertTrue(success)
        self.assertEqual(len(written_data), 1)

        packet = written_data[0]
        self.assertEqual(len(packet), 78)
        self.assertEqual(packet[0], 0x31)  # BT Report ID

        # Extract CRC from packet (bytes 74-77, little-endian)
        packet_crc = (
            packet[74]
            | (packet[75] << 8)
            | (packet[76] << 16)
            | (packet[77] << 24)
        )

        expected_crc = _compute_bt_crc(packet[:74])
        self.assertEqual(
            packet_crc,
            expected_crc,
            f"Appended packet CRC (0x{packet_crc:08X}) must match _compute_bt_crc (0x{expected_crc:08X})",
        )
        # Verify the actual CRC is non-zero
        self.assertNotEqual(packet_crc, 0)

    def test_usb_send_output_report_no_crc(self):
        """
        Verifies that send_output_report on USB builds a 48-byte packet (Report ID 0x02)
        without appending a CRC.
        """
        controller = self._create_isolated_controller(CONN_USB)
        written_data = []

        def fake_write(data):
            written_data.append(bytes(data))
            return len(data)

        controller.dev.write.side_effect = fake_write

        success = controller._write_report()
        self.assertTrue(success)
        self.assertEqual(len(written_data), 1)

        packet = written_data[0]
        self.assertEqual(len(packet), 48)
        self.assertEqual(packet[0], 0x02)  # USB Report ID
