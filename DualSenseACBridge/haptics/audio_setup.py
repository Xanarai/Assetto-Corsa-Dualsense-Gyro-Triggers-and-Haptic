"""
DualSense Windows Audio Auto-Configurator.

Provides read-only diagnostics (check_dualsense_audio_status) and the explicit
setup wizard: endpoint enable, 4-channel format and volume. The wizard uses COM
where possible; an elevated worker with a registry fallback covers the rest.

Requirements: pip install pycaw comtypes
"""

import os
import re
import sys
import time
import struct
import logging
import ctypes
import subprocess
import winreg
from ctypes import wintypes
from typing import Callable, List, NamedTuple, Optional, Tuple

from . import portaudio_guard

logger = logging.getLogger("DualSenseACBridge.AudioSetup")

_WAVE_FORMAT_EXTENSIBLE = 0xFFFE
_KSDATAFORMAT_SUBTYPE_PCM = (
    b"\x01\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
)
_CHANNEL_MASK_QUAD = 0x00000033  # FL | FR | BL | BR

# DualSense, DualSense Edge
_DS_USB_IDS = (("054C", "0CE6"), ("054C", "0DF2"))
_USB_ID_RE = re.compile(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})", re.IGNORECASE)
# Older Windows builds name the endpoint just "Wireless Controller" (optionally "2- ..."),
# which must not match e.g. "Xbox Wireless Controller".
_DS_NAME_RE = re.compile(
    r"dualsense|(?:^|\()\s*(?:\d+\s*-\s*)?wireless controller\s*\)?\s*$", re.IGNORECASE
)

# MMDevices property values ("{fmtid},pid")
_PKEY_AudioEngine_DeviceFormat = "{f19f064d-082c-4e27-bc73-6882a1bb8e4c},0"
_PKEY_AudioEndpoint_FormFactor = "{1da5d803-d492-4edd-8c23-e0c0ffee7f0e},0"
_PKEY_AudioEndpoint_PhysicalSpeakers = "{1da5d803-d492-4edd-8c23-e0c0ffee7f0e},3"
_PKEY_Device_DeviceDesc = "{a45c254e-df1c-4efd-8020-67d146a850e0},2"
_PKEY_DeviceInterface_FriendlyName = "{b3f8fa53-0004-438e-9003-51a46e139bfc},6"
_MMDEVICES_RENDER_KEY = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Render"
)
_RENDER_ENDPOINT_ID_PREFIX = "{0.0.0.00000000}."

# Values a healthy DualSense endpoint has; earlier versions overwrote them with a format blob.
_HEALTHY_ENDPOINT_DWORDS = {
    _PKEY_AudioEndpoint_FormFactor: 1,
    _PKEY_AudioEndpoint_PhysicalSpeakers: 51,
}

_KEY_READ = winreg.KEY_READ | winreg.KEY_WOW64_64KEY
# Administrators hold only SetValue on these keys: asking for KEY_WRITE is denied.
_KEY_EDIT = winreg.KEY_READ | winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY

# Endpoint state, low four bits
_STATE_MASK = 0xF
_STATE_ACTIVE = 1
_STATE_DISABLED = 2

# Worker exit code: marker bit plus result bits, so that a crash or usage error is never a success.
EXIT_MARKER = 0x40
EXIT_FORMAT_OK = 0x01
EXIT_DEVICE_ENABLED = 0x02
EXIT_VOLUME_OK = 0x04
ELEVATED_WORKER_FLAG = "--elevated-audio-worker"
_ELEVATED_TIMEOUT_MS = 30000

_ole32 = ctypes.WinDLL("ole32")
_ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
_ole32.CoInitializeEx.restype = ctypes.c_long
_ole32.CoUninitialize.argtypes = []
_ole32.CoUninitialize.restype = None
_ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
_ole32.CoTaskMemFree.restype = None
_ole32.CLSIDFromString.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
_ole32.CLSIDFromString.restype = ctypes.c_long
_ole32.CoCreateInstance.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
]
_ole32.CoCreateInstance.restype = ctypes.c_long


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIconOrMonitor", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
_shell32.ShellExecuteExW.restype = wintypes.BOOL
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = wintypes.DWORD
_kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
_kernel32.GetExitCodeProcess.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL

_sleep = time.sleep


def open_mmsys_cpl() -> bool:
    """
    Directly opens classic Windows Sound Control Panel (mmsys.cpl).
    This is the fastest and most reliable place for users to enable disabled devices.
    """
    try:
        subprocess.Popen(["control", "mmsys.cpl", "sounds"])
        return True
    except Exception:
        try:
            os.startfile("mmsys.cpl")
            return True
        except Exception as e:
            logger.warning(f"Could not open mmsys.cpl: {e}")
            return False


def open_sound_settings() -> bool:
    """
    Opens Windows Sound Settings page (ms-settings:sound) or mmsys.cpl as fallback.
    Returns True if launched successfully.
    """
    try:
        os.startfile("ms-settings:sound")
        return True
    except Exception:
        return open_mmsys_cpl()


# ─────────────────────────────────────────────────────────────────────────────
# COM HELPERS
# ─────────────────────────────────────────────────────────────────────────────

_COINIT_APARTMENTTHREADED = 0x2
_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106


def _run_in_com(func: Callable, default):
    """
    Runs func() with COM initialised on the current thread; returns default if it raises.
    func must return plain data only: its interface pointers have to be gone before CoUninitialize.
    """
    hr = _ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
    try:
        if hr == _RPC_E_CHANGED_MODE and "comtypes" not in sys.modules:
            # comtypes initialises COM on import and would fail on a multithreaded-apartment thread.
            sys.coinit_flags = 0
            try:
                import comtypes  # noqa: F401
            finally:
                del sys.coinit_flags
        return func()
    except Exception as e:
        logger.warning(f"{getattr(func, '__name__', 'COM call')} failed: {e}")
        return default
    finally:
        # S_OK and S_FALSE both add a reference; failures (including RPC_E_CHANGED_MODE) do not.
        if hr >= 0:
            _ole32.CoUninitialize()


def _create_policy_config() -> ctypes.c_void_p:
    """Creates the IPolicyConfig COM object. Raises OSError on failure."""
    clsid = ctypes.create_string_buffer(16)
    iid = ctypes.create_string_buffer(16)
    _ole32.CLSIDFromString("{870af99c-171d-4f9e-af0d-e63df40c2bc9}", clsid)
    _ole32.CLSIDFromString("{f8679f50-850a-41cf-9c72-430f290290c8}", iid)
    ptr = ctypes.c_void_p()
    hr = _ole32.CoCreateInstance(clsid, None, 1, iid, ctypes.byref(ptr))
    if hr != 0 or not ptr.value:
        raise OSError(f"IPolicyConfig CoCreateInstance failed: hr={hr & 0xFFFFFFFF:#010x}")
    return ptr


class _PolicyConfig:
    """Minimal wrapper over the undocumented IPolicyConfig vtable. Use inside _run_in_com."""

    def __enter__(self):
        self._ptr = _create_policy_config()
        return self

    def __exit__(self, *exc):
        self._call(2, [])  # IUnknown::Release

    def _call(self, index: int, argtypes: list, *args) -> int:
        vtable = ctypes.cast(self._ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)
        return proto(vtable[index])(self._ptr, *args)

    def get_channels(self, endpoint_id: str) -> int:
        """Channel count of the endpoint's device format, 0 if it cannot be read."""
        fmt = ctypes.c_void_p()
        hr = self._call(
            4,
            [ctypes.c_wchar_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
            endpoint_id, 0, ctypes.byref(fmt),
        )
        if not fmt.value:
            return 0
        try:
            return struct.unpack_from("<H", ctypes.string_at(fmt, 18), 2)[0] if hr == 0 else 0
        finally:
            _ole32.CoTaskMemFree(fmt)

    def set_format(self, endpoint_id: str, wave_format: bytes) -> int:
        endpoint_fmt = ctypes.create_string_buffer(wave_format, len(wave_format))
        mix_fmt = ctypes.create_string_buffer(wave_format, len(wave_format))
        return self._call(
            6, [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p], endpoint_id, endpoint_fmt, mix_fmt
        )

    def set_visible(self, endpoint_id: str) -> int:
        return self._call(14, [ctypes.c_wchar_p, ctypes.c_int], endpoint_id, 1)


def _is_dualsense(names, strings) -> bool:
    """USB IDs decide when present among the endpoint's strings; otherwise the names do."""
    ids = {
        (m.group(1).upper(), m.group(2).upper())
        for s in strings if isinstance(s, str)
        for m in _USB_ID_RE.finditer(s)
    }
    if ids:
        return any(i in _DS_USB_IDS for i in ids)
    return any(isinstance(n, str) and _DS_NAME_RE.search(n) for n in names)


def _com_dualsense_endpoints(states: int) -> list:
    """pycaw devices of DualSense render endpoints in the given states. Use inside _run_in_com."""
    from pycaw.pycaw import AudioUtilities
    from pycaw.constants import EDataFlow

    devices = AudioUtilities.GetAllDevices(data_flow=EDataFlow.eRender.value, device_state=states)
    return [
        d for d in devices
        if d is not None
        and _com_state(d) & states
        and _is_dualsense([d.FriendlyName], (getattr(d, "properties", None) or {}).values())
    ]


def _com_state(dev) -> int:
    return int(getattr(dev.state, "value", dev.state)) & _STATE_MASK


def _endpoint_volume(dev):
    from pycaw.pycaw import IAudioEndpointVolume
    from comtypes import CLSCTX_ALL

    iface = dev._dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return iface.QueryInterface(IAudioEndpointVolume)


def enable_dualsense_endpoint_com() -> bool:
    """
    Enables the DualSense audio endpoint through IPolicyConfig, like 'Enable' in mmsys.cpl.
    Does NOT require administrator elevation or audio service restart.
    Returns True if a DualSense endpoint is active or was enabled.
    """

    def enable_endpoints() -> bool:
        enabled_any = False
        for dev in _com_dualsense_endpoints(_STATE_ACTIVE | _STATE_DISABLED):
            if _com_state(dev) == _STATE_ACTIVE:
                enabled_any = True
                continue
            with _PolicyConfig() as policy:
                hr = policy.set_visible(dev.id)
            if hr == 0:
                logger.info(f"Enabled DualSense audio endpoint '{dev.FriendlyName}' ({dev.id})")
                enabled_any = True
            else:
                logger.warning(f"SetEndpointVisibility for '{dev.FriendlyName}' returned {hr & 0xFFFFFFFF:#010x}")
        return enabled_any

    return _run_in_com(enable_endpoints, False)


def set_dualsense_format_com() -> bool:
    """
    Switches every present DualSense endpoint to 4 channels through IPolicyConfig (no admin needed).
    Returns True only if the format reads back as 4 channels.
    """

    def set_format() -> bool:
        devices = _com_dualsense_endpoints(_STATE_ACTIVE | _STATE_DISABLED)
        if not devices:
            return False
        all_ok = True
        with _PolicyConfig() as policy:
            for dev in devices:
                if policy.get_channels(dev.id) == 4:
                    continue
                hr = policy.set_format(dev.id, _build_waveformatextensible())
                channels = policy.get_channels(dev.id)
                logger.info(
                    f"SetDeviceFormat for '{dev.FriendlyName}' returned {hr & 0xFFFFFFFF:#010x}, "
                    f"device now has {channels} channels"
                )
                all_ok = all_ok and channels == 4
        return all_ok

    return _run_in_com(set_format, False)


def _build_waveformatextensible() -> bytes:
    """WAVEFORMATEXTENSIBLE for the DualSense: 48 kHz, 4 channels, 16-bit PCM."""
    channels, sample_rate, bits = 4, 48000, 16
    block_align = channels * bits // 8
    return struct.pack(
        "<HHIIHHHHI",
        _WAVE_FORMAT_EXTENSIBLE,
        channels,
        sample_rate,
        sample_rate * block_align,
        block_align,
        bits,
        22,  # size of the extension that follows WAVEFORMATEX
        bits,
        _CHANNEL_MASK_QUAD,
    ) + _KSDATAFORMAT_SUBTYPE_PCM


def _build_device_format_blob() -> bytes:
    """PKEY_AudioEngine_DeviceFormat registry data: serialized VT_BLOB header, then the format."""
    wave_format = _build_waveformatextensible()
    return struct.pack("<HHI", 0x41, 0, 1) + wave_format


def _is_admin() -> bool:
    """Returns True if the current process has administrator privileges."""
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


# ─────────────────────────────────────────────────────────────────────────────
# READ-ONLY DIAGNOSTICS  (no admin required)
# ─────────────────────────────────────────────────────────────────────────────


class _RegistryEndpoint(NamedTuple):
    guid: str
    name: str
    state: int  # raw DeviceState value

    @property
    def device_path(self) -> str:
        return f"{_MMDEVICES_RENDER_KEY}\\{self.guid}"

    @property
    def properties_path(self) -> str:
        return f"{self.device_path}\\Properties"


def _registry_dualsense_endpoints() -> List[_RegistryEndpoint]:
    """DualSense render endpoints in the registry that are active or disabled (i.e. plugged in)."""
    found = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _MMDEVICES_RENDER_KEY, 0, _KEY_READ) as render:
        guids = [winreg.EnumKey(render, i) for i in range(winreg.QueryInfoKey(render)[0])]
    for guid in guids:
        endpoint = _RegistryEndpoint(guid, "", 0)
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, endpoint.device_path, 0, _KEY_READ) as key:
                state = winreg.QueryValueEx(key, "DeviceState")[0]
            if state & _STATE_MASK not in (_STATE_ACTIVE, _STATE_DISABLED):
                continue
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, endpoint.properties_path, 0, _KEY_READ) as key:
                props = {}
                for i in range(winreg.QueryInfoKey(key)[1]):
                    value_name, data, _ = winreg.EnumValue(key, i)
                    props[value_name.lower()] = data
        except OSError as e:
            logger.debug(f"Skipping endpoint {guid}: {e}")
            continue
        interface = props.get(_PKEY_DeviceInterface_FriendlyName)
        description = props.get(_PKEY_Device_DeviceDesc)
        if _is_dualsense([interface, description], props.values()):
            found.append(_RegistryEndpoint(guid, str(interface or description or guid), state))
    return found


def _damaged_values(endpoint: _RegistryEndpoint) -> List[str]:
    """Endpoint properties that earlier versions overwrote with a binary format blob."""
    damaged = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, endpoint.properties_path, 0, _KEY_READ) as key:
        for value_name in _HEALTHY_ENDPOINT_DWORDS:
            try:
                if winreg.QueryValueEx(key, value_name)[1] == winreg.REG_BINARY:
                    damaged.append(value_name)
            except OSError:
                pass
    return damaged


def dualsense_endpoint_damaged() -> bool:
    """Read-only: True if a plugged-in DualSense endpoint needs the registry repair (admin)."""
    try:
        return any(_damaged_values(ep) for ep in _registry_dualsense_endpoints())
    except OSError as e:
        logger.debug(f"Endpoint damage check failed: {e}")
        return False


def _query_com_status() -> dict:
    """Plain-data snapshot of the DualSense endpoint. Use inside _run_in_com."""
    status = {"found": False, "disabled": False, "name": "", "volume": None, "channels": 0}
    devices = _com_dualsense_endpoints(_STATE_ACTIVE | _STATE_DISABLED)
    if not devices:
        return status
    dev = next((d for d in devices if _com_state(d) == _STATE_ACTIVE), devices[0])
    status.update(found=True, disabled=_com_state(dev) != _STATE_ACTIVE, name=dev.FriendlyName or "")
    if status["disabled"]:
        return status
    try:
        status["volume"] = float(_endpoint_volume(dev).GetMasterVolumeLevelScalar())
    except Exception as e:
        logger.debug(f"Volume check for {status['name']} failed: {e}")
    try:
        with _PolicyConfig() as policy:
            status["channels"] = policy.get_channels(dev.id)
    except Exception as e:
        logger.debug(f"Format check for {status['name']} failed: {e}")
    return status


def _query_portaudio(endpoint_name: str) -> Tuple[str, int]:
    """
    (name, output channels) of the DualSense as PortAudio sees it, ("", 0) if absent.
    An empty endpoint_name means COM could not identify the device: match by name pattern.
    """
    import sounddevice as sd

    with portaudio_guard.LOCK:
        # Refused while a stream is open; the cached list is all that can be read then.
        fresh = portaudio_guard.reinitialize(sd)
        devices = list(sd.query_devices())
        hostapis = list(sd.query_hostapis())
    if not fresh and endpoint_name:
        return "", 0

    best = None
    for dev in devices:
        name = dev.get("name", "")
        channels = dev.get("max_output_channels", 0)
        matches = name == endpoint_name if endpoint_name else _DS_NAME_RE.search(name)
        if channels <= 0 or not matches:
            continue
        api = dev.get("hostapi", -1)
        is_wasapi = 0 <= api < len(hostapis) and "WASAPI" in hostapis[api].get("name", "").upper()
        score = (10 if is_wasapi else 1) + (10 if channels >= 4 else 0)
        if best is None or score > best[0]:
            best = (score, name, channels)
    return (best[1], best[2]) if best else ("", 0)


def check_dualsense_audio_status() -> dict:
    """
    Non-destructive check of DualSense audio device status.
    Returns a dict describing what is configured and what needs setup.

    Keys:
        device_found     (bool): DualSense audio device present in Windows.
        device_disabled  (bool): True if device is disabled / restricted in Windows.
        device_name      (str):  Friendly name of the device.
        channels         (int):  Current max output channels (0 if disabled/not found).
        is_4ch           (bool): True if device already exposes >= 4 channels and is active.
        volume_ok        (bool): True if master volume is >= 0.99, or could not be read.
        volume_level     (float): Current master volume scalar [0.0, 1.0] (1.0 if unreadable).
        needs_setup      (bool): True if any configuration step is still needed.
    """
    result = {
        "device_found": False,
        "device_disabled": False,
        "device_name": "",
        "channels": 0,
        "is_4ch": False,
        "volume_ok": False,
        "volume_level": 0.0,
        "needs_setup": True,
    }

    com = _run_in_com(_query_com_status, None)
    if com is not None:
        result["device_found"] = com["found"]
        result["device_disabled"] = com["disabled"]
        result["device_name"] = com["name"]
    else:
        try:
            endpoints = _registry_dualsense_endpoints()
            if endpoints:
                result["device_found"] = True
                result["device_name"] = endpoints[0].name
                result["device_disabled"] = all(
                    ep.state & _STATE_MASK != _STATE_ACTIVE for ep in endpoints
                )
        except OSError as e:
            logger.debug(f"Registry fallback check failed: {e}")

    if result["device_disabled"] or (com is not None and not com["found"]):
        return result

    try:
        name, channels = _query_portaudio(com["name"] if com else "")
        if channels:
            result["device_found"] = True
            result["device_name"] = result["device_name"] or name
            result["channels"] = channels
    except Exception as e:
        logger.debug(f"sounddevice check failed: {e}")

    if not result["device_found"]:
        return result
    if not result["channels"] and com:
        result["channels"] = com["channels"]
    result["is_4ch"] = result["channels"] >= 4

    level = com["volume"] if com else None
    result["volume_ok"] = level is None or level >= 0.99
    result["volume_level"] = 1.0 if level is None else round(level, 3)
    result["needs_setup"] = not (result["is_4ch"] and result["volume_ok"])
    return result


# ─────────────────────────────────────────────────────────────────────────────
# WRITE OPERATIONS
# ─────────────────────────────────────────────────────────────────────────────


def _set_volume_pycaw(target_volume: float) -> Tuple[bool, str]:
    """Sets DualSense master volume via pycaw for ACTIVE render device. No admin required."""

    def set_volume() -> Tuple[bool, str]:
        for dev in _com_dualsense_endpoints(_STATE_ACTIVE):
            try:
                _endpoint_volume(dev).SetMasterVolumeLevelScalar(float(target_volume), None)
                logger.info(f"Volume set to {int(target_volume * 100)}% for '{dev.FriendlyName}'")
                return True, dev.FriendlyName
            except Exception as e:
                logger.debug(f"Could not set volume on {dev.FriendlyName}: {e}")
        logger.warning("DualSense active audio render device not found for volume config.")
        return False, ""

    return _run_in_com(set_volume, (False, ""))


def _repair_endpoint_properties() -> bool:
    """
    Restores FormFactor/PhysicalSpeakers that earlier versions overwrote with a format blob.
    Requires admin. Returns True if anything was changed.
    """
    changed = False
    try:
        for ep in _registry_dualsense_endpoints():
            damaged = _damaged_values(ep)
            if not damaged:
                continue
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, ep.properties_path, 0, _KEY_EDIT) as key:
                for value_name in damaged:
                    winreg.SetValueEx(
                        key, value_name, 0, winreg.REG_DWORD, _HEALTHY_ENDPOINT_DWORDS[value_name]
                    )
                    changed = True
            logger.info(f"Repaired endpoint properties of '{ep.name}' ({ep.guid})")
    except OSError as e:
        logger.warning(f"Endpoint property repair failed: {e}")
    return changed


class _RegistryTransaction:
    """Registry writes that remember the previous values so they can be undone."""

    def __init__(self):
        self._backup = []

    @property
    def changed(self) -> bool:
        return bool(self._backup)

    def set(self, path: str, value_name: str, value_type: int, data) -> None:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, _KEY_EDIT) as key:
            try:
                previous = winreg.QueryValueEx(key, value_name)
            except FileNotFoundError:
                previous = None
            if previous == (data, value_type):
                return
            self._backup.append((path, value_name, previous))
            winreg.SetValueEx(key, value_name, 0, value_type, data)

    def rollback(self) -> None:
        while self._backup:
            path, value_name, previous = self._backup.pop()
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, _KEY_EDIT) as key:
                    if previous is None:
                        winreg.DeleteValue(key, value_name)
                    else:
                        winreg.SetValueEx(key, value_name, 0, previous[1], previous[0])
            except OSError as e:
                logger.error(f"Could not restore {path}\\{value_name}: {e}")


def _net(*args) -> bool:
    """Runs net.exe; True if it succeeded or the service was already started."""
    # Absolute path: this runs elevated and must not pick up a net.exe from elsewhere.
    net_exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "net.exe")
    try:
        proc = subprocess.run(
            [net_exe, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=8,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return proc.returncode == 0 or b"2182" in (proc.stdout or b"") + (proc.stderr or b"")
    except Exception as e:
        logger.warning(f"net {' '.join(args)} failed: {e}")
        return False


def _restart_audio_services() -> None:
    """Restarts Windows Audio. Both services are started again even if stopping failed."""
    try:
        _net("stop", "AudioEndpointBuilder", "/y")  # also stops the dependent audiosrv
    finally:
        for service in ("AudioEndpointBuilder", "audiosrv"):
            for _ in range(3):
                if _net("start", service):
                    break
                _sleep(1.0)
            else:
                logger.error(f"Could not start the {service} service")


def _wait_for_channels(endpoints: List[_RegistryEndpoint]) -> bool:
    """Waits for the audio service to report 4 channels on all the endpoints."""

    def read_channels() -> List[int]:
        with _PolicyConfig() as policy:
            return [policy.get_channels(_RENDER_ENDPOINT_ID_PREFIX + ep.guid) for ep in endpoints]

    for attempt in range(6):
        if attempt:
            _sleep(0.5)
        channels = _run_in_com(read_channels, [])
        if channels and all(c == 4 for c in channels):
            return True
    return False


def _enable_and_format_device_registry(force_restart: bool = False) -> Tuple[bool, bool]:
    """
    Registry fallback for when IPolicyConfig is not usable: activates plugged-in DualSense
    endpoints and writes their 4-channel device format, then restarts the audio services.
    Everything is rolled back if a write or the read-back fails.
    force_restart: the caller already changed the registry (repair), so the services must re-read it.
    Returns (device_enabled, format_ok). Requires Administrator rights.
    """
    try:
        endpoints = _registry_dualsense_endpoints()
    except OSError as e:
        logger.warning(f"Cannot read MMDevices registry key: {e}")
        return False, False
    if not endpoints:
        logger.warning("No plugged-in DualSense render device found in MMDevices registry.")
        return False, False

    transaction = _RegistryTransaction()
    try:
        for ep in endpoints:
            active_state = (ep.state & ~_STATE_MASK) | _STATE_ACTIVE
            transaction.set(ep.device_path, "DeviceState", winreg.REG_DWORD, active_state)
            transaction.set(
                ep.properties_path,
                _PKEY_AudioEngine_DeviceFormat,
                winreg.REG_BINARY,
                _build_device_format_blob(),
            )
    except OSError as e:
        logger.warning(f"Registry write failed, restoring previous values: {e}")
        transaction.rollback()
        return any(ep.state & _STATE_MASK == _STATE_ACTIVE for ep in endpoints), False

    changed = transaction.changed
    if changed or force_restart:
        _restart_audio_services()
    if _wait_for_channels(endpoints):
        return True, True

    logger.warning("4-channel format did not take effect")
    if changed:
        transaction.rollback()
        _restart_audio_services()
    return any(ep.state & _STATE_MASK == _STATE_ACTIVE for ep in endpoints), False


# ─────────────────────────────────────────────────────────────────────────────
# ELEVATED SUBPROCESS WIZARD
# ─────────────────────────────────────────────────────────────────────────────

_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_SEE_MASK_NOASYNC = 0x00000100
_SW_HIDE = 0
_ERROR_CANCELLED = 1223
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 0x102


def _run_elevated(exe: str, params: str) -> Tuple[Optional[int], Optional[str]]:
    """Runs a program through the UAC prompt and waits for it. Returns (exit_code, error)."""
    info = _SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = _SEE_MASK_NOCLOSEPROCESS | _SEE_MASK_NOASYNC
    info.lpVerb = "runas"
    info.lpFile = exe
    info.lpParameters = params
    info.nShow = _SW_HIDE
    if not _shell32.ShellExecuteExW(ctypes.byref(info)):
        code = ctypes.get_last_error()
        if code == _ERROR_CANCELLED:
            return None, "Administrator permission was declined (UAC prompt cancelled)."
        return None, f"Could not start the elevated setup (Windows error {code})."
    if not info.hProcess:
        return None, "Could not track the elevated setup process."
    try:
        wait = _kernel32.WaitForSingleObject(info.hProcess, _ELEVATED_TIMEOUT_MS)
        if wait == _WAIT_TIMEOUT:
            return None, "Elevated setup timed out."
        exit_code = wintypes.DWORD()
        if wait != _WAIT_OBJECT_0 or not _kernel32.GetExitCodeProcess(
            info.hProcess, ctypes.byref(exit_code)
        ):
            return None, "Could not read the elevated setup result."
        return exit_code.value, None
    finally:
        _kernel32.CloseHandle(info.hProcess)


def run_elevated_setup() -> dict:
    """
    Runs the setup worker (audio_setup_worker.run_worker_main) in an elevated process via UAC.
    The outcome comes back in the exit code only: an admin process must not write files at
    paths an unprivileged process could predict or choose.

    Returns dict: format_ok, device_enabled, volume_ok, error (str or None).
    """
    result = {"format_ok": False, "device_enabled": False, "volume_ok": False, "error": None}
    try:
        args = [ELEVATED_WORKER_FLAG]
        if not getattr(sys, "frozen", False):
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            args.insert(0, os.path.join(project_root, "main.py"))
        # Always quote the script path; list2cmdline would only do so when it contains spaces.
        params = " ".join(a if a.startswith("--") else f'"{a}"' for a in args)
        logger.info(f"Launching elevated audio setup worker: {sys.executable} {params}")
        exit_code, error = _run_elevated(sys.executable, params)
    except Exception as e:
        logger.error(f"run_elevated_setup exception: {e}", exc_info=True)
        exit_code, error = None, str(e)

    if error is None:
        all_bits = EXIT_FORMAT_OK | EXIT_DEVICE_ENABLED | EXIT_VOLUME_OK
        if exit_code & ~all_bits != EXIT_MARKER:
            error = f"Elevated setup failed (exit code {exit_code:#x})."
        else:
            result["format_ok"] = bool(exit_code & EXIT_FORMAT_OK)
            result["device_enabled"] = bool(exit_code & EXIT_DEVICE_ENABLED)
            result["volume_ok"] = bool(exit_code & EXIT_VOLUME_OK)
            if not result["format_ok"]:
                error = "The 4-channel format could not be applied."
    if error:
        logger.warning(error)
    result["error"] = error
    return result
