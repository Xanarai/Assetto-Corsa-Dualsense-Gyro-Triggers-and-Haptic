"""
Assetto Corsa Shared Memory interface.
Reads physics, graphics, and static vehicle telemetry via Windows memory-mapped files
(acpmf_physics, acpmf_graphics, and acpmf_static).
"""

import sys
import time
import mmap
import ctypes
from ctypes import wintypes
import logging
from typing import Optional, Tuple

logger = logging.getLogger("DualSenseACBridge.ACSharedMemory")

FILE_MAP_READ = 0x0004

if sys.platform == "win32":
    _kernel32 = ctypes.windll.kernel32
    _OpenFileMappingW = _kernel32.OpenFileMappingW
    _OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _OpenFileMappingW.restype = wintypes.HANDLE

    _MapViewOfFile = _kernel32.MapViewOfFile
    _MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    _MapViewOfFile.restype = wintypes.LPVOID

    _UnmapViewOfFile = _kernel32.UnmapViewOfFile
    _UnmapViewOfFile.argtypes = [wintypes.LPCVOID]
    _UnmapViewOfFile.restype = wintypes.BOOL

    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL
else:
    _OpenFileMappingW = None
    _MapViewOfFile = None
    _UnmapViewOfFile = None
    _CloseHandle = None


class SPageFilePhysics(ctypes.Structure):
    """Memory-mapped physics telemetry layout (acpmf_physics)."""
    _pack_ = 4
    _fields_ = [
        ('packetId', ctypes.c_int32),
        ('gas', ctypes.c_float),
        ('brake', ctypes.c_float),
        ('fuel', ctypes.c_float),
        ('gear', ctypes.c_int32),
        ('rpms', ctypes.c_int32),
        ('steerAngle', ctypes.c_float),
        ('speedKmh', ctypes.c_float),
        ('velocity', ctypes.c_float * 3),
        ('accG', ctypes.c_float * 3),
        ('wheelSlip', ctypes.c_float * 4),
        ('wheelLoad', ctypes.c_float * 4),
        ('wheelsPressure', ctypes.c_float * 4),
        ('wheelAngularSpeed', ctypes.c_float * 4),
        ('tyreWear', ctypes.c_float * 4),
        ('tyreDirtyLevel', ctypes.c_float * 4),
        ('tyreCoreTemperature', ctypes.c_float * 4),
        ('camberRAD', ctypes.c_float * 4),
        ('suspensionTravel', ctypes.c_float * 4),
        ('drs', ctypes.c_float),
        ('tc', ctypes.c_float),
        ('heading', ctypes.c_float),
        ('pitch', ctypes.c_float),
        ('roll', ctypes.c_float),
        ('cgHeight', ctypes.c_float),
        ('carDamage', ctypes.c_float * 5),
        ('numberOfTyresOut', ctypes.c_int32),
        ('pitLimiterOn', ctypes.c_int32),
        ('abs', ctypes.c_float),
        ('kersCharge', ctypes.c_float),
        ('kersInput', ctypes.c_float),
        ('autoShifterOn', ctypes.c_int32),
        ('rideHeight', ctypes.c_float * 2),
        ('turboBoost', ctypes.c_float),
        ('ballast', ctypes.c_float),
        ('airDensity', ctypes.c_float),
        ('airTemp', ctypes.c_float),
        ('roadTemp', ctypes.c_float),
        ('localAngularVel', ctypes.c_float * 3),
        ('finalFF', ctypes.c_float),
        ('performanceMeter', ctypes.c_float),
        ('engineBrake', ctypes.c_int32),
        ('ersRecoveryLevel', ctypes.c_int32),
        ('ersPowerLevel', ctypes.c_int32),
        ('ersHeatCharging', ctypes.c_int32),
        ('ersIsCharging', ctypes.c_int32),
        ('kersCurrentKJ', ctypes.c_float),
        ('drsAvailable', ctypes.c_int32),
        ('drsEnabled', ctypes.c_int32),
        ('brakeTemp', ctypes.c_float * 4),
        ('clutch', ctypes.c_float),
        ('tyreTempI', ctypes.c_float * 4),
        ('tyreTempM', ctypes.c_float * 4),
        ('tyreTempO', ctypes.c_float * 4),
        ('isAIControlled', ctypes.c_int32),
        ('tyreContactPoint', ctypes.c_float * 4 * 3),
        ('tyreContactNormal', ctypes.c_float * 4 * 3),
        ('tyreContactHeading', ctypes.c_float * 4 * 3),
        ('brakeBias', ctypes.c_float),
        ('localVelocity', ctypes.c_float * 3),
    ]


class SPageFileGraphic(ctypes.Structure):
    """Memory-mapped session and graphics state layout (acpmf_graphics)."""
    _pack_ = 4
    _fields_ = [
        ('packetId', ctypes.c_int32),
        ('status', ctypes.c_int32),
        ('session', ctypes.c_int32),
        ('currentTime', ctypes.c_wchar * 15),
        ('lastTime', ctypes.c_wchar * 15),
        ('bestTime', ctypes.c_wchar * 15),
        ('split', ctypes.c_wchar * 15),
        ('completedLaps', ctypes.c_int32),
        ('position', ctypes.c_int32),
        ('iCurrentTime', ctypes.c_int32),
        ('iLastTime', ctypes.c_int32),
        ('iBestTime', ctypes.c_int32),
        ('sessionTimeLeft', ctypes.c_float),
        ('distanceTraveled', ctypes.c_float),
        ('isInPit', ctypes.c_int32),
        ('currentSectorIndex', ctypes.c_int32),
        ('lastSectorTime', ctypes.c_int32),
        ('numberOfLaps', ctypes.c_int32),
        ('tyreCompound', ctypes.c_wchar * 33),
        ('replayTimeMultiplier', ctypes.c_float),
        ('normalizedCarPosition', ctypes.c_float),
        ('carCoordinates', ctypes.c_float * 3),
        ('penaltyTime', ctypes.c_float),
        ('flag', ctypes.c_int32),
        ('idealLineOn', ctypes.c_int32),
        ('isInPitLine', ctypes.c_int32),
        ('surfaceGrip', ctypes.c_float),
        ('mandatoryPitDone', ctypes.c_int32),
        ('windSpeed', ctypes.c_float),
        ('windDirection', ctypes.c_float),
    ]


class SPageFileStatic(ctypes.Structure):
    """Memory-mapped static vehicle and track configuration layout (acpmf_static)."""
    _pack_ = 4
    _fields_ = [
        ('_smVersion', ctypes.c_wchar * 15),
        ('_acVersion', ctypes.c_wchar * 15),
        ('numberOfSessions', ctypes.c_int32),
        ('numCars', ctypes.c_int32),
        ('carModel', ctypes.c_wchar * 33),
        ('track', ctypes.c_wchar * 33),
        ('playerName', ctypes.c_wchar * 33),
        ('playerSurname', ctypes.c_wchar * 33),
        ('playerNick', ctypes.c_wchar * 33),
        ('sectorCount', ctypes.c_int32),
        ('maxTorque', ctypes.c_float),
        ('maxPower', ctypes.c_float),
        ('maxRpm', ctypes.c_int32),
        ('maxFuel', ctypes.c_float),
        ('suspensionMaxTravel', ctypes.c_float * 4),
        ('tyreRadius', ctypes.c_float * 4),
        ('maxTurboBoost', ctypes.c_float),
        ('airTemp', ctypes.c_float),
        ('roadTemp', ctypes.c_float),
        ('penaltiesEnabled', ctypes.c_int32),
        ('aidFuelRate', ctypes.c_float),
        ('aidTireRate', ctypes.c_float),
        ('aidMechanicalDamage', ctypes.c_float),
        ('aidAllowTyreBlankets', ctypes.c_int32),
        ('aidStability', ctypes.c_float),
        ('aidAutoClutch', ctypes.c_int32),
        ('aidAutoBlip', ctypes.c_int32),
        ('hasDRS', ctypes.c_int32),
        ('hasERS', ctypes.c_int32),
        ('hasKERS', ctypes.c_int32),
        ('kersMaxJ', ctypes.c_float),
        ('engineBrakeSettingsCount', ctypes.c_int32),
        ('ersPowerControllerCount', ctypes.c_int32),
        ('trackSPlineLength', ctypes.c_float),
        ('trackConfiguration', ctypes.c_wchar * 33),
        ('ersMaxJ', ctypes.c_float),
        ('isTimedRace', ctypes.c_int32),
        ('hasExtraLap', ctypes.c_int32),
        ('carSkin', ctypes.c_wchar * 33),
        ('reversedGridPositions', ctypes.c_int32),
        ('pitWindowStart', ctypes.c_int32),
        ('pitWindowEnd', ctypes.c_int32),
    ]


class ACSharedMemoryReader:
    """Manages memory-mapped file handles and reads live Assetto Corsa telemetry."""

    def __init__(self):
        self._handle_physics: Optional[int] = None
        self._ptr_physics: Optional[int] = None
        self._handle_graphics: Optional[int] = None
        self._ptr_graphics: Optional[int] = None
        self._handle_static: Optional[int] = None
        self._ptr_static: Optional[int] = None

        self._override_physics: Optional[SPageFilePhysics] = None
        self._override_graphics: Optional[SPageFileGraphic] = None
        self._override_static: Optional[SPageFileStatic] = None

        self.mmap_physics = None
        self.mmap_graphics = None
        self.mmap_static = None

        self.connected = False
        self._cached_car_model = ""
        self._adaptive_max_rpm = 0
        self._cached_max_power = 0.0
        self._cached_max_torque = 0.0
        self._last_logged_car = ""

        self.last_packet_id = -1
        self.last_packet_change_time = 0.0

    @property
    def physics(self) -> Optional[SPageFilePhysics]:
        return self.read_physics_snapshot()

    @physics.setter
    def physics(self, value: Optional[SPageFilePhysics]):
        self._override_physics = value

    @property
    def graphics(self) -> Optional[SPageFileGraphic]:
        return self.read_graphics_snapshot()

    @graphics.setter
    def graphics(self, value: Optional[SPageFileGraphic]):
        self._override_graphics = value

    @property
    def static(self) -> Optional[SPageFileStatic]:
        return self.read_static_snapshot()

    @static.setter
    def static(self, value: Optional[SPageFileStatic]):
        self._override_static = value

    def read_physics_snapshot(self) -> Optional[SPageFilePhysics]:
        """
        Reads a thread-safe snapshot of physics telemetry via from_buffer_copy.
        Verifies packetId invariance before and after copying to prevent torn reads.
        """
        if self._override_physics is not None:
            return self._override_physics
        if not self._ptr_physics:
            return None
        try:
            sz = ctypes.sizeof(SPageFilePhysics)
            snapshot = None
            for _ in range(3):
                pkt_before = ctypes.c_int32.from_address(self._ptr_physics).value
                raw_bytes = ctypes.string_at(self._ptr_physics, sz)
                snapshot = SPageFilePhysics.from_buffer_copy(raw_bytes)
                if snapshot.packetId == pkt_before:
                    return snapshot
            return snapshot
        except Exception as e:
            logger.debug(f"Error reading physics snapshot: {e}")
            return None

    def read_graphics_snapshot(self) -> Optional[SPageFileGraphic]:
        """
        Reads a thread-safe snapshot of graphics telemetry via from_buffer_copy.
        Verifies packetId invariance before and after copying to prevent torn reads.
        """
        if self._override_graphics is not None:
            return self._override_graphics
        if not self._ptr_graphics:
            return None
        try:
            sz = ctypes.sizeof(SPageFileGraphic)
            snapshot = None
            for _ in range(3):
                pkt_before = ctypes.c_int32.from_address(self._ptr_graphics).value
                raw_bytes = ctypes.string_at(self._ptr_graphics, sz)
                snapshot = SPageFileGraphic.from_buffer_copy(raw_bytes)
                if snapshot.packetId == pkt_before:
                    return snapshot
            return snapshot
        except Exception as e:
            logger.debug(f"Error reading graphics snapshot: {e}")
            return None

    def read_static_snapshot(self) -> Optional[SPageFileStatic]:
        """
        Reads a thread-safe snapshot of static vehicle data via from_buffer_copy.
        """
        if self._override_static is not None:
            return self._override_static
        if not self._ptr_static:
            return None
        try:
            sz = ctypes.sizeof(SPageFileStatic)
            raw_bytes = ctypes.string_at(self._ptr_static, sz)
            return SPageFileStatic.from_buffer_copy(raw_bytes)
        except Exception as e:
            logger.debug(f"Error reading static snapshot: {e}")
            return None

    def _open_shared_mapping(self, tagname: str, size: int) -> Tuple[Optional[int], Optional[int]]:
        """
        Safely opens an existing Windows shared memory mapping via OpenFileMappingW.
        Never creates phantom pagefile allocations if Assetto Corsa is not running.
        Returns (handle, base_address) or (None, None).
        """
        if not _OpenFileMappingW or not _MapViewOfFile:
            return None, None
        try:
            handle = _OpenFileMappingW(FILE_MAP_READ, False, tagname)
            if not handle:
                return None, None
            ptr = _MapViewOfFile(handle, FILE_MAP_READ, 0, 0, size)
            if not ptr:
                if _CloseHandle:
                    _CloseHandle(handle)
                return None, None
            return handle, ptr
        except Exception as e:
            logger.debug(f"Failed to open shared mapping '{tagname}': {e}")
            return None, None

    def _close_shared_mapping(self, handle: Optional[int], ptr: Optional[int]):
        """Unmaps view and closes handle for a shared memory object."""
        if ptr and _UnmapViewOfFile:
            try:
                _UnmapViewOfFile(ptr)
            except Exception:
                pass
        if handle and _CloseHandle:
            try:
                _CloseHandle(handle)
            except Exception:
                pass

    @property
    def car_model(self) -> str:
        """
        Dynamically reads car model string from shared memory static structure.
        Always returns live value for the currently loaded car.
        Resets adaptive overrides if the car model changes.
        """
        if self.static:
            try:
                model = str(self.static.carModel).strip()
                if model:
                    if model != getattr(self, "_cached_car_model", ""):
                        self._cached_car_model = model
                        self._adaptive_max_rpm = 0
                    return model
            except Exception:
                pass
        return getattr(self, "_cached_car_model", "") or ""

    @car_model.setter
    def car_model(self, value: str):
        self._cached_car_model = str(value)

    @property
    def max_rpm(self) -> int:
        """
        Dynamically reads maximum engine RPM from shared memory static structure.
        Always returns live value for the currently loaded car, with adaptive expansion and fallback.
        """
        _ = self.car_model

        static_rpm = 0
        if self.static:
            try:
                static_rpm = int(self.static.maxRpm)
            except Exception:
                pass

        adaptive = getattr(self, "_adaptive_max_rpm", 0) or 0
        if static_rpm > 0:
            return max(static_rpm, adaptive)

        if adaptive > 0:
            return adaptive

        return 7000

    @max_rpm.setter
    def max_rpm(self, value: int):
        self._adaptive_max_rpm = int(value)

    @property
    def max_power(self) -> float:
        """Dynamically reads maximum engine power from static structure."""
        if self.static:
            try:
                power = float(self.static.maxPower)
                if power > 0.0:
                    self._cached_max_power = power
                    return power
            except Exception:
                pass
        return getattr(self, "_cached_max_power", 0.0) or 0.0

    @max_power.setter
    def max_power(self, value: float):
        self._cached_max_power = float(value)

    @property
    def max_torque(self) -> float:
        """Dynamically reads maximum engine torque from static structure."""
        if self.static:
            try:
                torque = float(self.static.maxTorque)
                if torque > 0.0:
                    self._cached_max_torque = torque
                    return torque
            except Exception:
                pass
        return getattr(self, "_cached_max_torque", 0.0) or 0.0

    @max_torque.setter
    def max_torque(self, value: float):
        self._cached_max_torque = float(value)

    def _try_map_graphics(self) -> bool:
        """Attempts to map acpmf_graphics if not already mapped."""
        if self._override_graphics is not None or self._ptr_graphics:
            return True
        h, ptr = self._open_shared_mapping("acpmf_graphics", ctypes.sizeof(SPageFileGraphic))
        if h and ptr:
            self._handle_graphics = h
            self._ptr_graphics = ptr
            return True
        return False

    def _try_map_static(self) -> bool:
        """Attempts to map acpmf_static if not already mapped."""
        if self._override_static is not None or self._ptr_static:
            return True
        h, ptr = self._open_shared_mapping("acpmf_static", ctypes.sizeof(SPageFileStatic))
        if h and ptr:
            self._handle_static = h
            self._ptr_static = ptr
            return True
        return False

    def connect(self) -> bool:
        """
        Attempts to open Assetto Corsa shared memory files via Windows OpenFileMappingW.
        Returns True on success, or False if AC is not running (preventing phantom pagefile allocations).
        """
        if self.connected and (self._ptr_physics or self._override_physics):
            return True

        self._release_mappings()
        h, ptr = self._open_shared_mapping("acpmf_physics", ctypes.sizeof(SPageFilePhysics))
        if not h or not ptr:
            self.connected = False
            return False

        self._handle_physics = h
        self._ptr_physics = ptr

        self._try_map_graphics()
        self._try_map_static()

        self.connected = True
        logger.debug(f"Mapped AC Shared Memory files (Car: {self.car_model or 'None'}, Max RPM: {self.max_rpm}). Waiting for telemetry...")
        return True

    def _release_mappings(self):
        """Unmaps every view and closes every handle that is still open."""
        if self._ptr_physics or self._handle_physics:
            self._close_shared_mapping(self._handle_physics, self._ptr_physics)
            self._handle_physics = None
            self._ptr_physics = None

        if self._ptr_graphics or self._handle_graphics:
            self._close_shared_mapping(self._handle_graphics, self._ptr_graphics)
            self._handle_graphics = None
            self._ptr_graphics = None

        if self._ptr_static or self._handle_static:
            self._close_shared_mapping(self._handle_static, self._ptr_static)
            self._handle_static = None
            self._ptr_static = None

    def close(self):
        """Closes all active memory-mapped file handles and resets structures."""
        self.connected = False
        self._override_physics = None
        self._override_graphics = None
        self._override_static = None

        self._release_mappings()

        for m in (self.mmap_physics, self.mmap_graphics, self.mmap_static):
            if m:
                try:
                    m.close()
                except Exception:
                    pass
        self.mmap_physics = None
        self.mmap_graphics = None
        self.mmap_static = None

        self._cached_car_model = ""
        self._adaptive_max_rpm = 0
        self._cached_max_power = 0.0
        self._cached_max_torque = 0.0
        self._last_logged_car = ""
        self.last_packet_id = -1
        self.last_packet_change_time = 0.0

    def is_game_running(self) -> bool:
        """
        Returns True only if Assetto Corsa is actively sending physics updates.
        Verifies packetId increments and checks that the session status is AC_LIVE (status == 2).
        """
        phys = self.physics
        if not self.connected or not phys:
            if not self.connect():
                return False
            phys = self.physics
            if not phys:
                return False

        # Attempt to map missing structures if they were delayed during game load
        if self._ptr_graphics is None and self._override_graphics is None:
            self._try_map_graphics()
        if self._ptr_static is None and self._override_static is None:
            self._try_map_static()

        # Track car model changes and log when a new car is loaded
        current_car = self.car_model
        if current_car and current_car != getattr(self, "_last_logged_car", ""):
            self._last_logged_car = current_car
            logger.info(f"Assetto Corsa active car: '{current_car}' (Max RPM: {self.max_rpm})")

        try:
            current_pkt = int(phys.packetId)
            now = time.time()

            # 1. AC session status check (graphics.status):
            # 0 = AC_OFF, 1 = AC_REPLAY, 2 = AC_LIVE, 3 = AC_PAUSE
            gfx = self.graphics
            if gfx:
                try:
                    status = int(gfx.status)
                    if status != 2:
                        return False
                except Exception:
                    pass

            # 2. PacketId advancement check
            if current_pkt != self.last_packet_id and current_pkt > 0:
                is_first_detection = (self.last_packet_id == -1)
                # If packetId jumped backwards, a new session was launched
                if current_pkt < self.last_packet_id:
                    is_first_detection = True
                self.last_packet_id = current_pkt
                self.last_packet_change_time = now
                if is_first_detection:
                    # Require at least one more tick to confirm simulation is moving
                    return False
                return True

            # 3. If packetId hasn't changed in > 0.20s, physics simulation is paused or stopped
            if (now - self.last_packet_change_time) > 0.20:
                return False

            return True
        except Exception:
            return False
