"""
Tests for Assetto Corsa Shared Memory safe connection and torn read protection.
Verifies that:
1. Connecting when AC is not running fails cleanly (returns False)
   and DOES NOT create phantom shared memory objects in Windows pagefile (OpenFileMappingW).
2. When AC mappings exist, connecting succeeds and populates telemetry structures.
3. Telemetry frames are read via isolated snapshots (from_buffer_copy)
   with packetId invariance to prevent torn reads.
4. Closing the reader releases handles and resets all state cleanly.
"""

import sys
import unittest
from unittest.mock import MagicMock, patch
import ctypes
from ctypes import wintypes

from DualSenseACBridge.ac_integration.ac_shared_memory import (
    ACSharedMemoryReader,
    SPageFilePhysics,
    SPageFileGraphic,
    SPageFileStatic,
)

FILE_MAP_READ = 0x0004


class TestACSharedMemorySafeConnect(unittest.TestCase):
    """Regression test suite for AC shared memory safe connection and snapshot isolation."""

    def setUp(self):
        self.reader = ACSharedMemoryReader()

    def tearDown(self):
        if self.reader:
            self.reader.close()

    def test_connect_fails_when_ac_not_running(self):
        """
        When AC is not running, connect() MUST return False and NOT create
        phantom pagefile mappings in Windows.
        """
        # Ensure any leftover mapping is closed
        self.reader.close()

        # Attempt to connect when AC is absent
        connected = self.reader.connect()
        self.assertFalse(connected, "connect() must return False when AC is not running")
        self.assertFalse(self.reader.connected, "reader.connected must be False")
        self.assertIsNone(self.reader.physics, "reader.physics must be None when not connected")

        # Verify that no phantom mapping was created in the operating system
        if sys.platform == "win32":
            k32 = ctypes.windll.kernel32
            k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
            k32.OpenFileMappingW.restype = wintypes.HANDLE
            h = k32.OpenFileMappingW(FILE_MAP_READ, False, "acpmf_physics")
            if h:
                k32.CloseHandle(h)
                self.fail("Phantom 'acpmf_physics' mapping was created in Windows pagefile by connect()!")

    def test_connect_succeeds_when_ac_mappings_exist(self):
        """
        When AC has created shared memory mappings, connect() maps them and returns True.
        """
        # Create dummy buffer for physics
        phys_bytes = bytes(ctypes.sizeof(SPageFilePhysics))
        buf = ctypes.create_string_buffer(phys_bytes)
        buf_addr = ctypes.addressof(buf)

        # Mock _open_shared_mapping to return fake handle and pointer
        with patch.object(self.reader, "_open_shared_mapping") as mock_open:
            mock_open.side_effect = lambda tag, sz: (1234, buf_addr) if tag == "acpmf_physics" else (None, None)
            res = self.reader.connect()
            self.assertTrue(res)
            self.assertTrue(self.reader.connected)
            self.assertIsNotNone(self.reader.physics)

    def test_physics_snapshot_torn_read_prevention(self):
        """
        Verifies that read_physics_snapshot returns an independent snapshot
        and ensures packetId consistency.
        """
        phys = SPageFilePhysics()
        phys.packetId = 42
        phys.speedKmh = 120.5
        phys_bytes = bytes(phys)
        buf = ctypes.create_string_buffer(phys_bytes)
        buf_addr = ctypes.addressof(buf)

        self.reader._ptr_physics = buf_addr
        self.reader.connected = True

        snapshot = self.reader.read_physics_snapshot()
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot.packetId, 42)
        self.assertAlmostEqual(snapshot.speedKmh, 120.5, places=1)

        # Modify underlying memory buffer: snapshot must remain unchanged (isolated copy)
        ctypes.memset(buf_addr, 0, ctypes.sizeof(SPageFilePhysics))
        self.assertEqual(snapshot.packetId, 42, "Snapshot must be immutable after buffer copy")
        self.assertAlmostEqual(snapshot.speedKmh, 120.5, places=1)

    def test_close_releases_handles_and_resets_state(self):
        """
        Verifies that close() properly resets internal handles, pointers, and state.
        """
        self.reader.connected = True
        self.reader._handle_physics = 101
        self.reader._ptr_physics = 202

        with patch.object(self.reader, "_close_shared_mapping") as mock_close:
            self.reader.close()
            mock_close.assert_called_with(101, 202)

        self.assertFalse(self.reader.connected)
        self.assertIsNone(self.reader._handle_physics)
        self.assertIsNone(self.reader._ptr_physics)

    def test_torn_read_retry_resolution(self):
        """
        Simulates torn read where packetId changes during from_buffer_copy.
        The retry loop must catch the mismatch and return a consistent frame on the next iteration.
        """
        phys1 = SPageFilePhysics()
        phys1.packetId = 100
        phys1.speedKmh = 50.0

        phys2 = SPageFilePhysics()
        phys2.packetId = 101
        phys2.speedKmh = 52.0

        buf = ctypes.create_string_buffer(bytes(phys1))
        buf_addr = ctypes.addressof(buf)
        self.reader._ptr_physics = buf_addr

        attempts = 0
        orig_string_at = ctypes.string_at

        def fake_string_at(addr, sz):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                # Simulate torn read: update underlying buffer before copy finishes
                ctypes.memmove(buf_addr, bytes(phys2), ctypes.sizeof(SPageFilePhysics))
            return orig_string_at(addr, sz)

        with patch("ctypes.string_at", side_effect=fake_string_at):
            snapshot = self.reader.read_physics_snapshot()
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot.packetId, 101)
            self.assertAlmostEqual(snapshot.speedKmh, 52.0, places=1)
            self.assertGreater(attempts, 1, "Must have retried due to torn read detection")

