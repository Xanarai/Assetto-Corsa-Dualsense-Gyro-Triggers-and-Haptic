"""Audio setup: registry contents, COM lifetime, elevated worker protocol. No real system changes."""

import ctypes
import sys
import threading
import types
from ctypes import wintypes
from unittest import mock

import pytest

from DualSenseACBridge.haptics import audio_setup, audio_setup_worker, portaudio_guard

# Read from a working DualSense endpoint (48 kHz, 4 ch, 16-bit, mask 0x33).
GOLDEN_BLOB = bytes.fromhex(
    "4100000001000000"
    "feff040080bb000000dc05000800100016001000330000000100000000001000800000aa00389b71"
)
GOLDEN_FORMAT = GOLDEN_BLOB[8:]
STEREO_FORMAT = bytes.fromhex("0100020080bb000000ee0200040010000000")

RENDER = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Render"
DEVICE_FORMAT = "{f19f064d-082c-4e27-bc73-6882a1bb8e4c},0"
FORM_FACTOR = "{1da5d803-d492-4edd-8c23-e0c0ffee7f0e},0"
SPEAKERS = "{1da5d803-d492-4edd-8c23-e0c0ffee7f0e},3"
INTERFACE_NAME = "{b3f8fa53-0004-438e-9003-51a46e139bfc},6"
DEVICE_PATH = "{b3f8fa53-0004-438e-9003-51a46e139bfc},2"
REG_SZ, REG_BINARY, REG_DWORD = 1, 3, 4


class FakeWinreg:
    """In-memory MMDevices tree with the ACL of the real one (no CreateSubKey for admins)."""

    HKEY_LOCAL_MACHINE = "HKLM"
    KEY_READ, KEY_SET_VALUE, KEY_WRITE, KEY_WOW64_64KEY = 0x20019, 0x2, 0x20006, 0x100
    REG_BINARY, REG_DWORD = REG_BINARY, REG_DWORD

    def __init__(self):
        self.keys = {}
        self.writes = []
        self.fail_on = None

    def add(self, guid, state, name="DualSense Wireless Controller", usb="VID_054C&PID_0CE6", **values):
        props = {INTERFACE_NAME: (name, REG_SZ), FORM_FACTOR: (1, REG_DWORD), SPEAKERS: (51, REG_DWORD)}
        if usb:
            props[DEVICE_PATH] = (rf"{{1}}.USB\{usb}&MI_00\7&0&0000", REG_SZ)
        props.update(values.get("props", {}))
        self.keys[f"{RENDER}\\{guid}"] = {"DeviceState": (state, REG_DWORD)}
        self.keys[f"{RENDER}\\{guid}\\Properties"] = props

    def props(self, guid):
        return self.keys[f"{RENDER}\\{guid}\\Properties"]

    def state(self, guid):
        return self.keys[f"{RENDER}\\{guid}"]["DeviceState"][0]

    def OpenKey(self, root, path, reserved=0, access=0x20019):
        assert root == "HKLM"
        if access & 0x4:
            raise PermissionError("CreateSubKey is not granted to administrators")
        if path != RENDER and path not in self.keys:
            raise FileNotFoundError(path)
        handle = mock.MagicMock()
        handle.__enter__.return_value = handle
        handle.path, handle.writable = path, bool(access & 0x2)
        return handle

    def _guids(self):
        return [k.rsplit("\\", 1)[1] for k in self.keys if not k.endswith("Properties")]

    def QueryInfoKey(self, key):
        if key.path == RENDER:
            return (len(self._guids()), 0, 0)
        return (0, len(self.keys[key.path]), 0)

    def EnumKey(self, key, i):
        return self._guids()[i]

    def EnumValue(self, key, i):
        name, (data, kind) = list(self.keys[key.path].items())[i]
        return name, data, kind

    def QueryValueEx(self, key, name):
        if name not in self.keys[key.path]:
            raise FileNotFoundError(name)
        return self.keys[key.path][name]

    def SetValueEx(self, key, name, reserved, kind, data):
        assert key.writable
        if self.fail_on == (key.path, name):
            self.fail_on = None
            raise PermissionError("denied")
        self.writes.append(name)
        self.keys[key.path][name] = (data, kind)

    def DeleteValue(self, key, name):
        assert key.writable
        del self.keys[key.path][name]


@pytest.fixture(autouse=True)
def no_system_access(monkeypatch):
    """Every route to a system change is replaced; tests opt in to fakes."""
    monkeypatch.setattr(audio_setup, "_sleep", lambda s: None)
    monkeypatch.setattr(audio_setup, "_shell32", mock.MagicMock())
    monkeypatch.setattr(audio_setup, "_kernel32", mock.MagicMock())
    monkeypatch.setattr(audio_setup, "subprocess", mock.MagicMock())
    monkeypatch.setattr(audio_setup, "_create_policy_config", mock.MagicMock(side_effect=OSError("no COM")))


@pytest.fixture
def reg(monkeypatch):
    fake = FakeWinreg()
    monkeypatch.setattr(audio_setup, "winreg", fake)
    return fake


@pytest.fixture
def restarts(monkeypatch):
    calls = []
    monkeypatch.setattr(audio_setup, "_restart_audio_services", lambda: calls.append(1))
    return calls


class FakePolicyConfig:
    """A COM object with the IPolicyConfig vtable layout, called through the real ABI."""

    def __init__(self, fmt=STEREO_FORMAT, set_works=True, set_hr=0):
        self.fmt, self.set_works, self.set_hr = fmt, set_works, set_hr
        self.set_calls, self.visible, self.releases = [], [], 0
        p, w, l = ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_long
        ole32 = ctypes.WinDLL("ole32")
        ole32.CoTaskMemAlloc.restype = p
        ole32.CoTaskMemAlloc.argtypes = [ctypes.c_size_t]

        def release(this):
            self.releases += 1
            return 0

        def get_format(this, dev, default, out):
            mem = ole32.CoTaskMemAlloc(len(self.fmt))
            ctypes.memmove(mem, self.fmt, len(self.fmt))
            out[0] = mem
            return 0

        def set_format(this, dev, endpoint, mix):
            data = ctypes.string_at(endpoint, 40), ctypes.string_at(mix, 40)
            self.set_calls.append((dev, *data))
            if self.set_works:
                self.fmt = data[0]
            return self.set_hr

        def set_visible(this, dev, visible):
            self.visible.append((dev, visible))
            return 0

        self._refs = [
            ctypes.WINFUNCTYPE(l, p)(release),
            ctypes.WINFUNCTYPE(l, p, w, ctypes.c_int, ctypes.POINTER(p))(get_format),
            ctypes.WINFUNCTYPE(l, p, w, p, p)(set_format),
            ctypes.WINFUNCTYPE(l, p, w, ctypes.c_int)(set_visible),
        ]
        self._vtable = (p * 15)()
        for index, func in zip((2, 4, 6, 14), self._refs):
            self._vtable[index] = ctypes.cast(func, p).value
        self._object = (p * 1)(ctypes.addressof(self._vtable))

    def create(self):
        return ctypes.c_void_p(ctypes.addressof(self._object))


def use_policy(monkeypatch, **kwargs):
    policy = FakePolicyConfig(**kwargs)
    monkeypatch.setattr(audio_setup, "_create_policy_config", policy.create)
    return policy


def com_initialized():
    kind, qualifier = ctypes.c_int(), ctypes.c_int()
    return ctypes.WinDLL("ole32").CoGetApartmentType(ctypes.byref(kind), ctypes.byref(qualifier)) == 0


class FakeDevice:
    def __init__(self, state=1, name="Speakers (DualSense Wireless Controller)",
                 usb="VID_054C&PID_0CE6", volume=1.0, id="ds"):
        self.id, self.FriendlyName = id, name
        self.state = types.SimpleNamespace(value=state)
        self.properties = {"path": f"USB\\{usb}&MI_00"} if usb else {}
        self.volume = mock.MagicMock()
        if isinstance(volume, Exception):
            self.volume.GetMasterVolumeLevelScalar.side_effect = volume
        else:
            self.volume.GetMasterVolumeLevelScalar.return_value = volume
        self._dev = mock.MagicMock()
        self._dev.Activate.return_value.QueryInterface.return_value = self.volume


@pytest.fixture
def pycaw(monkeypatch):
    """Fake pycaw that, like the real one, fails on a thread without COM."""
    state = types.SimpleNamespace(devices=[], calls=0)

    def get_all(data_flow=None, device_state=None):
        state.calls += 1
        if not com_initialized():
            raise OSError("[WinError -2147221008] CoInitialize has not been called")
        return [d for d in state.devices if d.state.value & device_state]

    import pycaw.pycaw as real

    monkeypatch.setattr(real.AudioUtilities, "GetAllDevices", staticmethod(get_all))
    return state


def in_thread(func):
    box = {}

    def run():
        box["before"] = com_initialized()
        box["result"] = func()
        box["after"] = com_initialized()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(10)
    return box


def portaudio(monkeypatch, *devices):
    import sounddevice as sd

    monkeypatch.setattr(sd, "query_hostapis", lambda: [{"name": "MME"}, {"name": "Windows WASAPI"}])
    monkeypatch.setattr(
        sd, "query_devices",
        lambda: [{"name": n, "max_output_channels": c, "hostapi": 1} for n, c in devices],
    )


# ── Registry fallback ────────────────────────────────────────────────────────


def test_registry_gets_exact_device_format_and_no_other_property(reg, restarts, monkeypatch):
    use_policy(monkeypatch, fmt=GOLDEN_FORMAT)
    reg.add("{ds}", 1, props={DEVICE_FORMAT: (b"old", REG_BINARY)})
    assert audio_setup._enable_and_format_device_registry() == (True, True)
    assert reg.props("{ds}")[DEVICE_FORMAT] == (GOLDEN_BLOB, REG_BINARY)
    assert reg.props("{ds}")[FORM_FACTOR] == (1, REG_DWORD)
    assert reg.props("{ds}")[SPEAKERS] == (51, REG_DWORD)
    assert reg.writes == [DEVICE_FORMAT]
    assert restarts == [1]


def test_registry_unchanged_means_no_service_restart(reg, restarts, monkeypatch):
    use_policy(monkeypatch, fmt=GOLDEN_FORMAT)
    reg.add("{ds}", 1, props={DEVICE_FORMAT: (GOLDEN_BLOB, REG_BINARY)})
    assert audio_setup._enable_and_format_device_registry() == (True, True)
    assert reg.writes == [] and restarts == []


def test_registry_skips_absent_and_foreign_endpoints(reg, restarts, monkeypatch):
    use_policy(monkeypatch, fmt=GOLDEN_FORMAT)
    reg.add("{notpresent}", 4)
    reg.add("{unplugged}", 0x10000008)
    reg.add("{ds4}", 1, name="Wireless Controller", usb="VID_054C&PID_09CC")
    reg.add("{xbox}", 1, name="Xbox Wireless Controller", usb=None)
    reg.add("{headset}", 1, name="PlayStation Headset", usb="VID_054C&PID_0D01")
    assert audio_setup._enable_and_format_device_registry() == (False, False)
    assert reg.writes == [] and restarts == []


def test_registry_enables_disabled_edge_and_keeps_high_state_bits(reg, restarts, monkeypatch):
    use_policy(monkeypatch, fmt=GOLDEN_FORMAT)
    reg.add("{edge}", 0x10000002, name="Wireless Controller", usb="VID_054C&PID_0DF2")
    assert audio_setup._enable_and_format_device_registry() == (True, True)
    assert reg.state("{edge}") == 0x10000001


def test_failed_readback_restores_registry(reg, restarts, monkeypatch):
    use_policy(monkeypatch, fmt=STEREO_FORMAT)
    reg.add("{ds}", 2)
    assert audio_setup._enable_and_format_device_registry() == (False, False)
    assert reg.state("{ds}") == 2
    assert DEVICE_FORMAT not in reg.props("{ds}")
    assert len(restarts) == 2


def test_failed_write_restores_earlier_writes_without_restart(reg, restarts):
    reg.add("{ds}", 2, props={DEVICE_FORMAT: (b"old", REG_BINARY)})
    reg.fail_on = (f"{RENDER}\\{{ds}}\\Properties", DEVICE_FORMAT)
    assert audio_setup._enable_and_format_device_registry() == (False, False)
    assert reg.state("{ds}") == 2
    assert reg.props("{ds}")[DEVICE_FORMAT] == (b"old", REG_BINARY)
    assert restarts == []


def test_repair_restores_only_damaged_dwords(reg):
    reg.add("{bad}", 1, props={FORM_FACTOR: (b"blob", REG_BINARY), SPEAKERS: (b"blob", REG_BINARY)})
    reg.add("{custom}", 1, props={SPEAKERS: (3, REG_DWORD)})
    assert audio_setup.dualsense_endpoint_damaged() is True
    assert audio_setup._repair_endpoint_properties() is True
    assert reg.props("{bad}")[FORM_FACTOR] == (1, REG_DWORD)
    assert reg.props("{bad}")[SPEAKERS] == (51, REG_DWORD)
    assert reg.props("{custom}")[SPEAKERS] == (3, REG_DWORD)
    assert audio_setup.dualsense_endpoint_damaged() is False
    assert audio_setup._repair_endpoint_properties() is False


def test_services_are_started_even_if_stop_times_out(monkeypatch):
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd[1:])
        if cmd[1] == "stop":
            raise TimeoutError("stop timed out")
        return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(audio_setup.subprocess, "run", run)
    audio_setup._restart_audio_services()
    assert commands[-2:] == [["start", "AudioEndpointBuilder"], ["start", "audiosrv"]]


# ── COM route ────────────────────────────────────────────────────────────────


def test_com_format_sends_waveformat_and_releases(pycaw, monkeypatch):
    policy = use_policy(monkeypatch)
    pycaw.devices = [FakeDevice(id="{0.0.0.00000000}.{x}")]
    assert in_thread(audio_setup.set_dualsense_format_com)["result"] is True
    assert policy.set_calls == [("{0.0.0.00000000}.{x}", GOLDEN_FORMAT, GOLDEN_FORMAT)]
    assert policy.releases == 1


def test_com_format_success_needs_readback(pycaw, monkeypatch):
    use_policy(monkeypatch, set_works=False, set_hr=0)
    pycaw.devices = [FakeDevice()]
    assert audio_setup.set_dualsense_format_com() is False


def test_com_format_leaves_4ch_device_alone(pycaw, monkeypatch):
    policy = use_policy(monkeypatch, fmt=GOLDEN_FORMAT)
    pycaw.devices = [FakeDevice()]
    assert audio_setup.set_dualsense_format_com() is True
    assert policy.set_calls == []


def test_com_enable_from_worker_thread(pycaw, monkeypatch):
    policy = use_policy(monkeypatch)
    pycaw.devices = [FakeDevice(state=2, id="off"), FakeDevice(state=4, id="gone")]
    box = in_thread(audio_setup.enable_dualsense_endpoint_com)
    assert box["result"] is True
    assert policy.visible == [("off", 1)]


def test_volume_from_worker_thread_balances_com(pycaw):
    device = FakeDevice(volume=0.4)
    pycaw.devices = [FakeDevice(name="Speakers (Realtek)", usb=None), device]
    box = in_thread(lambda: audio_setup._set_volume_pycaw(1.0))
    assert box["result"] == (True, device.FriendlyName)
    device.volume.SetMasterVolumeLevelScalar.assert_called_once_with(1.0, None)
    assert box["before"] == box["after"]


@pytest.mark.parametrize("flags", [0x0, 0x2])
def test_existing_com_apartment_survives(pycaw, flags):
    pycaw.devices = [FakeDevice()]
    ole32 = ctypes.WinDLL("ole32")

    def run():
        assert ole32.CoInitializeEx(None, flags) >= 0
        try:
            return audio_setup._set_volume_pycaw(1.0)[0], com_initialized()
        finally:
            ole32.CoUninitialize()

    assert in_thread(run)["result"] == (True, True)


def test_objects_are_released_before_com_uninitialize(monkeypatch):
    events = []

    class Interface:
        def __del__(self):
            events.append("release")

    fake = mock.MagicMock()
    fake.CoInitializeEx.return_value = 1  # S_FALSE still needs a CoUninitialize
    fake.CoUninitialize.side_effect = lambda: events.append("uninitialize")
    monkeypatch.setattr(audio_setup, "_ole32", fake)

    def failing():
        iface = Interface()
        raise OSError("boom")

    assert audio_setup._run_in_com(failing, "default") == "default"
    assert events == ["release", "uninitialize"]


# ── Status ───────────────────────────────────────────────────────────────────


def test_status_ready_from_worker_thread(pycaw, monkeypatch):
    pycaw.devices = [FakeDevice()]
    portaudio(monkeypatch, ("Speakers (DualSense Wireless Controller)", 4))
    status = in_thread(audio_setup.check_dualsense_audio_status)["result"]
    assert status == {
        "device_found": True, "device_disabled": False,
        "device_name": "Speakers (DualSense Wireless Controller)",
        "channels": 4, "is_4ch": True, "volume_ok": True, "volume_level": 1.0, "needs_setup": False,
    }
    assert pycaw.calls == 1


@pytest.mark.parametrize("volume, ok", [(OSError("denied"), True), (0.5, False)])
def test_status_volume(pycaw, monkeypatch, volume, ok):
    pycaw.devices = [FakeDevice(volume=volume)]
    portaudio(monkeypatch, ("Speakers (DualSense Wireless Controller)", 4))
    status = audio_setup.check_dualsense_audio_status()
    assert status["volume_ok"] is ok
    assert status["needs_setup"] is not ok


def test_status_disabled_device(pycaw):
    pycaw.devices = [FakeDevice(state=2)]
    status = audio_setup.check_dualsense_audio_status()
    assert (status["device_found"], status["device_disabled"], status["needs_setup"]) == (True, True, True)
    assert (status["channels"], status["is_4ch"], status["volume_ok"]) == (0, False, False)


def test_status_ignores_dualshock4_and_unplugged_dualsense(pycaw, monkeypatch):
    ds4 = "Speakers (Wireless Controller)"
    pycaw.devices = [FakeDevice(name=ds4, usb="VID_054C&PID_09CC"), FakeDevice(state=4)]
    portaudio(monkeypatch, (ds4, 2))
    assert audio_setup.check_dualsense_audio_status()["device_found"] is False


def test_status_does_not_reinitialize_portaudio_under_open_stream(pycaw, monkeypatch):
    import sounddevice as sd

    use_policy(monkeypatch, fmt=GOLDEN_FORMAT)
    pycaw.devices = [FakeDevice()]
    portaudio(monkeypatch, ("Speakers (DualSense Wireless Controller)", 2))  # stale list
    terminate = mock.MagicMock()
    monkeypatch.setattr(sd, "_terminate", terminate)
    portaudio_guard.stream_opened()
    try:
        status = audio_setup.check_dualsense_audio_status()
    finally:
        portaudio_guard.stream_closed()
    terminate.assert_not_called()
    assert status["channels"] == 4


# ── Elevated process ─────────────────────────────────────────────────────────


@pytest.fixture
def elevated(monkeypatch):
    """Fake ShellExecuteExW/process: set .exit_code, .wait or .launch_error."""
    state = types.SimpleNamespace(exit_code=0, wait=0, launch_error=None, launched=None, closed=[])

    def execute(ref):
        info = ref._obj
        state.launched = (info.lpVerb, info.lpFile, info.lpParameters, info.nShow)
        if state.launch_error is not None:
            ctypes.set_last_error(state.launch_error)
            return 0
        info.hProcess = 77
        return 1

    def get_exit_code(handle, ref):
        ref._obj.value = state.exit_code
        return 1

    audio_setup._shell32.ShellExecuteExW.side_effect = execute
    audio_setup._kernel32.WaitForSingleObject.side_effect = lambda h, ms: state.wait
    audio_setup._kernel32.GetExitCodeProcess.side_effect = get_exit_code
    audio_setup._kernel32.CloseHandle.side_effect = state.closed.append
    return state


def test_elevated_command_line_frozen(elevated, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\My Apps\DualSenseACBridge.exe")
    audio_setup.run_elevated_setup()
    assert elevated.launched == ("runas", r"C:\My Apps\DualSenseACBridge.exe", "--elevated-audio-worker", 0)


def test_elevated_command_line_from_source(elevated):
    import os

    import conftest

    audio_setup.run_elevated_setup()
    main_py = os.path.join(conftest.ROOT, "main.py")
    assert os.path.isfile(main_py)
    assert elevated.launched[1:3] == (sys.executable, f'"{main_py}" --elevated-audio-worker')


@pytest.mark.parametrize("code, fmt, enabled, volume", [
    (0x47, True, True, True), (0x43, True, True, False), (0x46, False, True, True), (0x40, False, False, False),
])
def test_exit_code_bits(elevated, code, fmt, enabled, volume):
    elevated.exit_code = code
    result = audio_setup.run_elevated_setup()
    assert set(result) == {"format_ok", "device_enabled", "volume_ok", "error"}
    assert (result["format_ok"], result["device_enabled"], result["volume_ok"]) == (fmt, enabled, volume)
    assert (result["error"] is None) is fmt
    assert elevated.closed == [77]


@pytest.mark.parametrize("code", [0, 1, 2, 3, 7, 0xFF, 0xC0000005, 0xC0000374, 0xC0000047])
def test_foreign_exit_codes_are_failures(elevated, code):
    elevated.exit_code = code
    result = audio_setup.run_elevated_setup()
    assert not (result["format_ok"] or result["device_enabled"] or result["volume_ok"])
    assert result["error"]


def test_uac_declined_and_timeout(elevated):
    elevated.launch_error = 1223
    assert "declined" in audio_setup.run_elevated_setup()["error"]
    elevated.launch_error, elevated.wait = None, 0x102
    assert "timed out" in audio_setup.run_elevated_setup()["error"]
    assert elevated.closed == [77]


@pytest.fixture
def worker(monkeypatch):
    steps = types.SimpleNamespace(
        repair=mock.MagicMock(return_value=False), enable=mock.MagicMock(return_value=True),
        com_format=mock.MagicMock(return_value=True), registry=mock.MagicMock(return_value=(True, True)),
        volume=mock.MagicMock(return_value=(True, "ds")),
    )
    monkeypatch.setattr(audio_setup, "_is_admin", lambda: True)
    monkeypatch.setattr(audio_setup, "_repair_endpoint_properties", steps.repair)
    monkeypatch.setattr(audio_setup, "enable_dualsense_endpoint_com", steps.enable)
    monkeypatch.setattr(audio_setup, "set_dualsense_format_com", steps.com_format)
    monkeypatch.setattr(audio_setup, "_enable_and_format_device_registry", steps.registry)
    monkeypatch.setattr(audio_setup, "_set_volume_pycaw", steps.volume)
    return steps


def test_worker_prefers_com_and_survives_missing_stdio(worker, monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    assert audio_setup_worker.run_worker_main() == 0x47
    worker.registry.assert_not_called()


def test_worker_falls_back_to_registry(worker):
    worker.enable.return_value = worker.com_format.return_value = False
    worker.volume.return_value = (False, "")
    assert audio_setup_worker.run_worker_main() == 0x43


def test_worker_exception_and_missing_admin_report_no_success(worker, monkeypatch):
    worker.enable.side_effect = RuntimeError("boom")
    assert audio_setup_worker.run_worker_main() == 0x40
    worker.repair.reset_mock()
    monkeypatch.setattr(audio_setup, "_is_admin", lambda: False)
    assert audio_setup_worker.run_worker_main() == 0x40
    worker.repair.assert_not_called()
