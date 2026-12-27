"""DualSenseController behaviour against a fake HID device and the real vgamepad report structures."""

import logging
import struct
import threading
import time
import zlib

import hid
import keyboard
import pytest
import vgamepad as vg

from DualSenseACBridge.controller import dualsense
from DualSenseACBridge.controller.dualsense import (
    CONN_BT, CONN_DISCONNECTED, CONN_USB, DualSenseController,
)

LEVEL = (0, 0, 0, 0, 0, 8192)  # gx gy gz ax ay az


def usb_report(lx=128, ly=128, rx=128, ry=128, b0=0x08, b1=0, b2=0, imu=LEVEL):
    r = bytearray(64)
    r[0] = 0x01
    r[1:5] = bytes((lx, ly, rx, ry))
    r[8:11] = bytes((b0, b1, b2))
    r[16:28] = struct.pack("<6h", *imu)
    return bytes(r)


def bt_report(**kw):
    return (bytes([0x31, 0x01]) + usb_report(**kw)[1:]).ljust(78, b"\0")


class FakeHid:
    """Stands in for the hid module's device layer and records unsafe use."""

    def __init__(self):
        self.report = usb_report()
        self.path = b"\\\\?\\hid#vid_054c&mi_03"
        self.interface = 3
        self.devices = []
        self.fail_writes = False
        self.enumerate_delay = 0.0
        self.write_delay = 0.0

    def enumerate(self, *a):
        if self.enumerate_delay:
            time.sleep(self.enumerate_delay)
        return [{"product_id": 0x0CE6, "path": self.path, "product_string": "Pad",
                 "interface_number": self.interface, "usage_page": 1, "usage": 5}]

    def device(self):
        dev = FakeDevice(self)
        self.devices.append(dev)
        return dev

    @property
    def open_devices(self):
        return [d for d in self.devices if d.is_open]


class FakeDevice:
    def __init__(self, bus):
        self.bus = bus
        self.is_open = False
        self.busy = 0
        self.violations = []
        self.writes = []
        self.reads = 0

    def open_path(self, path):
        self.is_open = True

    def set_nonblocking(self, flag):
        pass

    def get_feature_report(self, rid, n):
        return [rid] + [0] * (n - 1)

    def _io(self):
        if not self.is_open:
            self.violations.append("io on closed handle")
        self.busy += 1
        time.sleep(self.bus.write_delay)
        self.busy -= 1

    def read(self, n, *a):
        self.reads += 1
        self._io()
        time.sleep(0.0005)
        return list(self.bus.report)

    def write(self, data):
        self._io()
        self.writes.append(bytes(data))
        return -1 if self.bus.fail_writes else len(data)

    def close(self):
        if self.busy:
            self.violations.append("closed during io")
        self.is_open = False


def wait_until(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.002)
    return False


@pytest.fixture
def bus(monkeypatch):
    b = FakeHid()
    monkeypatch.setattr(hid, "enumerate", b.enumerate)
    monkeypatch.setattr(hid, "device", b.device)
    return b


@pytest.fixture
def keys(monkeypatch):
    log = []
    monkeypatch.setattr(keyboard._os_keyboard, "press", lambda c: log.append(("down", c)))
    monkeypatch.setattr(keyboard._os_keyboard, "release", lambda c: log.append(("up", c)))
    return log


@pytest.fixture
def ctrl(bus, keys):
    c = DualSenseController()
    c.gyro.deadzone = 0.0
    yield c
    c.stop()


def run_frames(ctrl, n=5):
    """Wait until the worker has consumed n more reports with the current input."""
    dev = ctrl.dev
    start = dev.reads
    assert wait_until(lambda: ctrl.dev is not None and ctrl.dev.reads >= (start if ctrl.dev is dev else 0) + n)


def started(ctrl):
    ctrl.start()
    assert wait_until(lambda: ctrl.dev is not None and ctrl.dev.reads > 3)
    return ctrl


# --- steering source ---------------------------------------------------------------------------

def steer(ctrl, gyro_out, lx):
    ctrl._ensure_virtual_gamepad()
    ctrl._sync_gamepad(gyro_out, lx, 0, 0, 0, 0, 0, 0x08, 0, 0)
    return ctrl.virtual_gamepad.report.sThumbLX / 32767


@pytest.mark.parametrize("override", [True, False])
@pytest.mark.parametrize("lx", [-1.0, -0.1, 0.05, 0.19, 0.5, 1.0])
def test_stick_passes_through_when_gyro_off(ctrl, override, lx):
    ctrl.gyro.enabled = False
    ctrl.gyro.stick_override = override
    assert steer(ctrl, 0.0, lx) == pytest.approx(lx, abs=0.001)


@pytest.mark.parametrize("gyro_out", [-1.0, 0.0, 0.6])
@pytest.mark.parametrize("threshold", [0.0, 0.2, 0.9, 1.0])
def test_stick_override_is_continuous(ctrl, gyro_out, threshold):
    ctrl.gyro.enabled = True
    ctrl.gyro.stick_override = True
    ctrl.gyro.stick_override_threshold = threshold
    assert steer(ctrl, gyro_out, 0.0) == pytest.approx(gyro_out, abs=0.001)
    assert steer(ctrl, gyro_out, -1.0) == pytest.approx(-1.0, abs=0.001)
    if threshold == 0.2:
        out = [steer(ctrl, gyro_out, i / 1000) for i in range(1001)]
        assert out[200] == pytest.approx(gyro_out, abs=0.001)
        assert out[350] == pytest.approx(0.35, abs=0.001)
        assert max(abs(a - b) for a, b in zip(out, out[1:])) < 0.02


def test_gyro_only_when_override_off(ctrl):
    ctrl.gyro.enabled = True
    ctrl.gyro.stick_override = False
    assert steer(ctrl, 0.3, 1.0) == pytest.approx(0.3, abs=0.001)


# --- virtual pads ------------------------------------------------------------------------------

def test_ds4_stick_up_is_raw_zero(ctrl):
    ctrl.controller_mode = "directinput"
    ctrl._ensure_virtual_gamepad()
    assert isinstance(ctrl.virtual_gamepad, vg.VDS4Gamepad)
    ctrl._sync_gamepad(0, 0, 1.0, 0, -1.0, 0, 0, 0x08, 0, 0)
    assert ctrl.virtual_gamepad.report.bThumbLY <= 1
    assert ctrl.virtual_gamepad.report.bThumbRY == 255


def test_xinput_stick_up_is_positive(ctrl):
    ctrl._ensure_virtual_gamepad()
    ctrl._sync_gamepad(0, 0, 1.0, 0, -1.0, 0, 0, 0x08, 0, 0)
    assert ctrl.virtual_gamepad.report.sThumbLY == 32767
    assert ctrl.virtual_gamepad.report.sThumbRY == -32767


def test_vigem_failure_keeps_physical_pad(ctrl, bus, monkeypatch, caplog):
    started(ctrl)
    created = []
    broken = [True]

    class Pad(vg.VX360Gamepad):
        def __init__(self):
            created.append(time.monotonic())
            super().__init__()

        def update(self):
            if broken[0] and len(created) and hasattr(self, "ready"):
                raise RuntimeError("bus gone")
            self.ready = True

    monkeypatch.setattr(dualsense.vg, "VX360Gamepad", Pad)
    with caplog.at_level(logging.WARNING):
        with ctrl._write_lock:
            ctrl.virtual_gamepad = Pad()
        assert wait_until(lambda: ctrl.virtual_gamepad is None)
        run_frames(ctrl, 50)
    assert len(created) == 1  # no immediate retry storm
    assert len(caplog.records) == 1
    assert ctrl.conn_type == CONN_USB and len(bus.devices) == 1
    assert ctrl.vigem_ok is False and "bus gone" in ctrl.vigem_error

    broken[0] = False
    monkeypatch.setattr(dualsense, "VIGEM_RETRY_INTERVAL", 0.0)
    ctrl._next_pad_attempt = 0.0
    assert wait_until(lambda: ctrl.virtual_gamepad is not None)
    run_frames(ctrl, 5)
    assert ctrl.vigem_ok and len(created) == 2


# --- output reports ----------------------------------------------------------------------------

def test_usb_flags_only_enable_lightbar_and_player_leds(ctrl, bus):
    assert ctrl.connect()
    assert ctrl._write_report()
    assert bus.devices[0].writes[-1][2] == 0x14


def test_bt_sequence_flags_and_crc(ctrl, bus):
    bus.path, bus.interface = b"bthenum", -1
    assert ctrl.connect()
    bus.devices[0].writes.clear()
    for _ in range(18):
        assert ctrl._write_report()
    packets = bus.devices[0].writes
    first = packets[0][1] >> 4
    assert [p[1] for p in packets] == [((first + i) % 16) << 4 for i in range(18)]
    for p in packets:
        assert p[2] == 0x10 and p[4] == 0x14
        assert p[74:] == zlib.crc32(b"\xa2" + p[:74]).to_bytes(4, "little")


# --- input reports -----------------------------------------------------------------------------

def test_bt_basic_report_ignored_until_full_report(ctrl, bus):
    bus.path, bus.interface = b"bthenum", -1
    ctrl.gyro.enabled = False
    bus.report = usb_report(lx=255, b0=0x28).ljust(78, b"\0")
    started(ctrl)
    run_frames(ctrl)
    assert ctrl.virtual_gamepad.report.sThumbLX == 0
    assert not any(ctrl.button_states.values())
    bus.report = bt_report(lx=255, b0=0x28)
    assert wait_until(lambda: ctrl.button_states["cross"])
    assert ctrl.virtual_gamepad.report.sThumbLX > 32000


@pytest.mark.parametrize("report_id", [0x31, 0x05, 0x77])
def test_unknown_usb_report_ignored(ctrl, bus, report_id):
    bus.report = bytes([report_id]) + usb_report(b0=0x28, b1=0xFF, b2=0xFF)[1:]
    started(ctrl)
    run_frames(ctrl)
    assert not any(ctrl.button_states.values())


def test_bound_touchpad_does_not_recentre(ctrl, bus):
    rad30 = (0, 0, 0, -4096, 0, 7094)
    ctrl.keyboard_emulator.update_binds({"touchpad": "a"})
    bus.report = usb_report(imu=rad30, b2=0x02)
    started(ctrl)
    run_frames(ctrl, 10)
    assert ctrl.gyro.filtered_angle == pytest.approx(30, abs=1)
    ctrl.keyboard_emulator.update_binds({})
    bus.report = usb_report(imu=rad30)
    run_frames(ctrl, 5)
    bus.report = usb_report(imu=rad30, b2=0x02)
    assert wait_until(lambda: abs(ctrl.gyro.filtered_angle) < 1)


# --- pause / disconnect ------------------------------------------------------------------------

def test_pause_neutralises_outputs_and_resumes(ctrl, bus, keys):
    ctrl.gyro.enabled = False
    ctrl.keyboard_emulator.update_binds({"circle": "a"})
    bus.report = usb_report(lx=255, b0=0x68)  # cross + circle
    started(ctrl)
    assert wait_until(lambda: ctrl.virtual_gamepad.report.wButtons and keys)
    assert ctrl.paused is False
    ctrl.set_left_trigger(2, 3, 8)

    ctrl.set_paused(True)
    assert ctrl.paused is True
    pad = ctrl.virtual_gamepad
    updates = []
    pad.update = lambda: updates.append(1)
    run_frames(ctrl, 10)
    assert (pad.report.sThumbLX, pad.report.wButtons) == (0, 0)
    assert updates == []
    assert [k for k, _ in keys] == ["down", "up"]
    assert bus.devices[0].writes[-1][22] == 0x05  # left trigger effect off

    before = ctrl.state_ax
    bus.report = usb_report(b0=0x08, imu=(0, 0, 0, 1000, 0, 8000))
    assert wait_until(lambda: ctrl.state_ax == 1000) and before == 0
    bus.report = usb_report(b0=0x48)
    run_frames(ctrl, 5)
    assert len(keys) == 2

    ctrl.set_paused(False)
    bus.report = usb_report(lx=255, b0=0x28)
    assert wait_until(lambda: pad.report.sThumbLX > 32000 and updates)


def test_disconnect_clears_input_state(ctrl, bus, keys):
    ctrl.keyboard_emulator.update_binds({"cross": "a"})
    assert ctrl.connect()
    ctrl.button_states["cross"] = True
    ctrl.game_rumble_left = ctrl.game_rumble_right = 0.7
    ctrl.disconnect()
    assert not any(ctrl.button_states.values()) and "cross" in ctrl.button_states
    assert (ctrl.game_rumble_left, ctrl.game_rumble_right) == (0.0, 0.0)


def test_reconnect_resets_gyro(ctrl):
    ctrl.gyro.current_angle = 85.0
    ctrl.gyro.is_initialized = True
    assert ctrl.connect()
    assert ctrl.gyro.current_angle == 0.0


# --- threading ---------------------------------------------------------------------------------

def in_threads(n, fn):
    errors = []

    def run():
        try:
            fn()
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=run, daemon=True) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert not any(t.is_alive() for t in threads), "deadlock"
    assert errors == []


def test_concurrent_connect_opens_one_handle_and_one_pad(ctrl, bus, monkeypatch):
    bus.enumerate_delay = 0.01
    pads = []
    real = vg.VX360Gamepad

    def make():
        time.sleep(0.01)
        pads.append(1)
        return real()

    monkeypatch.setattr(dualsense.vg, "VX360Gamepad", make)
    results = []
    in_threads(6, lambda: results.append(ctrl.connect()))
    assert results == [True] * 6
    assert len(bus.devices) == 1 and len(pads) == 1


def test_connect_keeps_existing_handle(ctrl, bus):
    assert ctrl.connect() and ctrl.connect()
    assert len(bus.devices) == 1 and bus.devices[0].is_open


def test_no_io_on_closed_handle_under_contention(ctrl, bus):
    bus.write_delay = 0.001
    started(ctrl)

    def churn():
        for _ in range(15):
            ctrl.disconnect()
            ctrl.connect()
            ctrl.reset_effects()

    in_threads(3, churn)
    ctrl.stop()
    assert [v for d in bus.devices for v in d.violations] == []
    assert bus.open_devices == []


def test_callbacks_run_without_connection_lock(ctrl, bus):
    """A callback that waits for another thread using the controller must not deadlock."""
    outcome = []

    def callback():
        t = threading.Thread(target=ctrl.reset_effects, daemon=True)
        t.start()
        t.join(1)
        outcome.append(not t.is_alive())

    ctrl.on_state_change = callback
    ctrl.on_disconnect = callback
    assert ctrl.connect()
    bus.fail_writes = True
    ctrl.reset_effects()  # failing write disconnects from this non-worker thread
    assert ctrl.conn_type == CONN_DISCONNECTED
    assert len(outcome) == 3 and all(outcome)
    assert bus.open_devices == []


def test_failed_initial_write_does_not_leak_handle(ctrl, bus):
    bus.fail_writes = True
    assert ctrl.connect() is False
    assert ctrl.conn_type == CONN_DISCONNECTED
    assert bus.open_devices == []
