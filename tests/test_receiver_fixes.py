"""Black-box regression tests for TelemetryReceiver: UDP validation, effects, game lifecycle and threading."""

import json
import logging
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from DualSenseACBridge.ac_integration import receiver as receiver_module
from DualSenseACBridge.ac_integration.ac_shared_memory import (
    ACSharedMemoryReader,
    SPageFileGraphic,
    SPageFilePhysics,
    SPageFileStatic,
)
from DualSenseACBridge.ac_integration.receiver import TelemetryReceiver
from DualSenseACBridge.controller.dualsense import CONN_BT, CONN_DISCONNECTED, CONN_USB

LAYERS = ("kerb_l", "kerb_r", "drift", "gear_shift", "lockup_l", "lockup_r", "ffb_l", "ffb_r")


class FakeController:
    """Records the effect state the receiver leaves on the controller."""

    def __init__(self, conn_type=CONN_USB):
        self.conn_type = conn_type
        self.speed_kmh = 0.0
        self.game_rumble_left = self.game_rumble_right = 0.0
        self.on_disconnect = None
        self.touches = 0
        self.resets = 0
        self.reset_effects()
        self.resets = 0

    def reset_effects(self):
        self.resets += 1
        self.left = self.right = (0, 0, 0, 0)
        self.led = (0, 0, 0)
        self.player_leds = 0

    def set_left_trigger(self, mode, pos, strength, freq=0):
        self.left = (mode, pos, strength, freq)

    def set_right_trigger(self, mode, pos, strength, freq=0):
        self.right = (mode, pos, strength, freq)

    def set_led(self, r, g, b):
        self.led = (r, g, b)

    def set_player_leds(self, mask):
        self.player_leds = mask

    def set_rumble(self, left, right):
        pass

    def touch_telemetry(self):
        self.touches += 1


class FakeEngine:
    def __init__(self, active=True):
        self.is_active = active
        self.layers = {}
        self.direct = {}
        self.calls = []
        self.start_threads = []

    def ensure_started(self, force_retry=False):
        self.start_threads.append(threading.current_thread())
        return self.is_active

    def update_layers(self, **layers):
        self.layers = layers

    def update_haptics(self, **direct):
        self.direct = direct

    def stop_telemetry_layers(self):
        self.calls.append("stop_telemetry_layers")
        self.layers = {}

    def stop_all(self):
        self.calls.append("stop_all")
        self.layers = {}
        self.direct = {}

    def stop(self):
        self.calls.append("stop")

    def shutdown(self):
        self.calls.append("shutdown")


class FakeProcessor:
    """Returns a fixed state and records the frames it was fed."""

    def __init__(self, slip=(0.0, 0.0, 0.0, 0.0), **values):
        self.master_gain = 1.0
        self.values = values
        self.slip = list(slip)
        self.dts = []
        self.radii = None
        self.resets = 0

    def reset(self):
        self.resets += 1

    def process(self, phys, delta_t=None, in_kerb_l=0.0, in_kerb_r=0.0, tyre_radii=None):
        self.dts.append(delta_t)
        self.radii = tyre_radii
        layers = {name: self.values.get(name, 0.0) for name in LAYERS}
        return SimpleNamespace(
            slip_ratios=self.slip,
            audio_layers=lambda gain: {k: min(1.0, v * gain) for k, v in layers.items()},
            **layers,
        )


def physics(**values):
    """A car rolling at 100 km/h in 3rd gear unless overridden."""
    phys = SPageFilePhysics()
    defaults = dict(packetId=10, speedKmh=100.0, gear=4, rpms=3000, clutch=1.0,
                    wheelAngularSpeed=(84.0,) * 4, localVelocity=(0.0, 0.0, 27.78))
    for name, value in {**defaults, **values}.items():
        setattr(phys, name, value)
    return phys


class Clock:
    def __init__(self):
        self.t = 1000.0

    def install(self, monkeypatch):
        fake = SimpleNamespace(time=lambda: self.t, perf_counter=lambda: self.t, monotonic=lambda: self.t,
                               sleep=lambda s: None)
        monkeypatch.setattr(receiver_module, "time", fake)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    c.install(monkeypatch)
    return c


@pytest.fixture
def rec():
    r = TelemetryReceiver(FakeController(), port=0)
    r.audio_engine = FakeEngine()
    r.haptic_processor = FakeProcessor()
    yield r
    r.stop()


def drive(rec, phys, sim=True):
    """Makes the receiver see a live simulation with the given physics frame."""
    rec._sim_running = sim
    rec.sm = MagicMock(connected=True, max_rpm=8000)
    rec.sm.is_game_running.return_value = sim
    rec.sm.physics = phys
    rec.sm.graphics = SPageFileGraphic()
    rec.sm.static = SPageFileStatic()


def udp(*instructions):
    return json.dumps({"instructions": list(instructions)}).encode()


def inst(itype, *params):
    return {"type": itype, "parameters": [0, *params]}


# --- 1. master gain -------------------------------------------------------------------------------

def test_master_gain_scales_telemetry_layers(rec, clock):
    rec.haptic_processor = FakeProcessor(kerb_l=0.6, drift=0.4)
    drive(rec, physics())
    rec.haptic_processor.master_gain = 0.5
    rec._sm_tick()
    assert rec.audio_engine.layers["kerb_l"] == pytest.approx(0.3)
    assert rec.audio_engine.layers["drift"] == pytest.approx(0.2)
    rec.haptic_processor.master_gain = 0.0
    rec.sm.physics = physics(packetId=11)
    rec._sm_tick()
    assert set(rec.audio_engine.layers.values()) == {0.0}


def test_master_gain_scales_udp_haptics(rec):
    rec.haptic_processor.master_gain = 0.5
    rec._handle_packet(udp(inst(4, 0.8, 0.4, 100, 120, 0.2, 1.0)))
    d = rec.audio_engine.direct
    assert [d[k] for k in ("left_amp", "right_amp", "abs_l", "abs_r")] == pytest.approx([0.4, 0.2, 0.1, 0.5])
    assert (d["left_freq"], d["right_freq"]) == (100, 120)


# --- 2. traction ----------------------------------------------------------------------------------

@pytest.mark.parametrize("slip, values, vibrates", [
    ((0, 0, 0, 0), dict(gas=0.8, tc=4.0), False),
    ((0, 0, 0, 0), dict(gas=0.8, wheelSlip=(0.9,) * 4), False),
    ((0, 0, 0.3, 0.0), dict(gas=0.8), True),
    ((0, 0, 0.3, 0.0), dict(gas=0.8, clutch=0.0), True),
    ((0, 0, 0.3, 0.3), dict(gas=0.05), False),
    ((0, 0, 0.3, 0.3), dict(gas=0.8, gear=1), False),
    # rears spinning a third faster than the fronts, slip ratios unavailable
    ((0, 0, 0, 0), dict(gas=0.8, wheelAngularSpeed=(84.0, 84.0, 112.0, 112.0)), True),
    # fronts locked under braking while the driver blips the throttle
    ((-1, -1, 0, 0), dict(gas=0.8, brake=0.9, wheelAngularSpeed=(0.0, 0.0, 84.0, 84.0)), False),
    ((0, 0, 0, 0), dict(gas=0.8, brake=0.9, wheelAngularSpeed=(0.0, 0.0, 84.0, 84.0)), False),
    # handbrake: rears locked, no brake pedal
    ((0, 0, -1, -1), dict(gas=0.8, wheelAngularSpeed=(84.0, 84.0, 0.0, 0.0)), False),
    # standing start
    ((0, 0, 0, 0), dict(gas=1.0, speedKmh=1.0, wheelAngularSpeed=(0.5, 0.5, 40.0, 40.0)), True),
    ((0, 0, 0, 0), dict(gas=1.0, speedKmh=4.0, wheelAngularSpeed=(3.4,) * 4), False),
])
def test_throttle_vibrates_only_on_wheelspin(rec, clock, slip, values, vibrates):
    rec.haptic_processor = FakeProcessor(slip=slip)
    drive(rec, physics(**values))
    rec._sm_tick()
    assert (rec.controller.right[0] == 17) is vibrates


# --- 3 & 12. lockup -------------------------------------------------------------------------------

@pytest.mark.parametrize("slip, values, vibrates", [
    ((-0.6, 0, 0, 0), dict(brake=0.9), True),
    ((0, 0, 0, 0), dict(brake=0.9, wheelSlip=(-0.5, 0, 0, 0)), True),
    ((-0.6, 0, 0, 0), dict(brake=0.0), False),
    ((-0.04, -0.04, -0.02, -0.02), dict(brake=0.5), False),
])
def test_brake_vibrates_on_lockup_without_audio_gains(rec, clock, slip, values, vibrates):
    rec.haptic_processor = FakeProcessor(slip=slip)  # lockup layers stay 0, as with lockup gain 0
    rec.haptic_processor.master_gain = 0.0
    drive(rec, physics(**values))
    rec._sm_tick()
    assert (rec.controller.left[0] == 17) is vibrates


def test_tyre_radii_come_from_static_data(rec, clock):
    drive(rec, physics())
    rec.sm.static.tyreRadius = (0.25, 0.25, 0.5, 0.5)
    rec._sm_tick()
    assert rec.haptic_processor.radii == [0.25, 0.25, 0.5, 0.5]


def test_lightbar_flashes_red_during_lockup(rec, clock):
    rec.haptic_processor = FakeProcessor(slip=(-0.8, -0.8, 0, 0))
    seen = []
    for i in range(20):
        drive(rec, physics(packetId=10 + i, brake=1.0))
        rec._sm_tick()
        seen.append(rec.controller.led)
        clock.t += 0.016
    assert set(seen) == {(255, 0, 0), (0, 0, 0)}
    assert seen[0] == (255, 0, 0)

    rec.haptic_processor.slip = [0, 0, 0, 0]
    clock.t += 0.09
    rec.sm.physics = physics(packetId=100)
    rec._sm_tick()
    r, g, _ = rec.controller.led
    assert g > r


# --- 4. UDP without shared memory -----------------------------------------------------------------

def test_udp_haptics_survive_without_shared_memory(rec, clock):
    rec._handle_packet(udp(inst(4, 0.8, 0.8, 100, 100, 0, 0)))
    clock.t += 0.016
    rec._sm_tick()
    assert rec.audio_engine.direct["left_amp"] == pytest.approx(0.8)
    clock.t += 1.0
    rec._sm_tick()
    assert rec.audio_engine.direct == {}
    assert "stop_all" in rec.audio_engine.calls


def test_stale_physics_is_not_used_while_only_udp_is_live(rec, clock):
    drive(rec, physics(speedKmh=250.0), sim=False)
    rec._handle_packet(udp(inst(2, 1, 2, 3)))
    rec._sm_tick()
    assert rec.controller.speed_kmh == 0.0
    assert rec.haptic_processor.dts == []


# --- 5. UDP validation ----------------------------------------------------------------------------

BAD_PACKETS = [
    b"\xff\x00garbage",
    b"[]",
    b"5",
    b"null",
    b"{}",
    b'{"instructions": {"type": 1}}',
    b'{"instructions": [1, null, "x", []]}',
    b'{"instructions": [{"type": 1}]}',
    b'{"instructions": [{"type": 1, "parameters": "abcdef"}]}',
    b'{"instructions": [{"type": 1, "parameters": [0, 1]}]}',
    b'{"instructions": [{"type": 1, "parameters": [0, 1, 13, 0, "8"]}]}',
    b'{"instructions": [{"type": 1, "parameters": [0, 7, 13, 0, 8]}]}',
    b'{"instructions": [{"type": 1, "parameters": [0, 1, 13, 0, NaN]}]}',
    b'{"instructions": [{"type": 2, "parameters": [0, Infinity, 0, 0]}]}',
    b'{"instructions": [{"type": 2, "parameters": [0, 1' + b"0" * 400 + b', 0, 0]}]}',
    b'{"instructions": [{"type": 2, "parameters": [0, 1' + b"0" * 5000 + b', 0, 0]}]}',
    b'{"instructions": [{"type": 3, "parameters": [0, "on"]}]}',
    b'{"instructions": [{"type": 4, "parameters": [0, 1e999, 0, 0, 0, 0, 0]}]}',
    b'{"instructions": [{"type": 99, "parameters": [0]}]}',
    b'{"instructions": ' + b"[" * 100000,
]


@pytest.mark.parametrize("packet", BAD_PACKETS, ids=range(len(BAD_PACKETS)))
def test_malformed_packet_is_not_telemetry(rec, packet):
    rec._handle_packet(packet)
    assert rec.last_udp_packet_time == 0.0
    assert rec.packet_count == 0
    assert rec.controller.touches == 0
    assert rec.controller.led == (0, 0, 0)
    assert rec.controller.left == (0, 0, 0, 0)


def test_bad_instruction_does_not_drop_valid_ones(rec):
    rec._handle_packet(udp(inst(2, 10, 20, 30), inst(1, 1), "junk", inst(1, 2, 13, 0, 5)))
    assert rec.controller.led == (10, 20, 30)
    assert rec.controller.right[:3] == (13, 0, 5)
    assert rec.packet_count == 1 and rec.controller.touches == 1
    assert rec.last_udp_packet_time > 0


def test_malformed_packets_do_not_spam_the_log(rec, caplog):
    with caplog.at_level(logging.INFO):
        for _ in range(500):
            rec._handle_packet(b"[]")
            rec._handle_packet(b'{"instructions": [3]}')
    assert 1 <= len(caplog.records) <= 4


# --- 6. start errors ------------------------------------------------------------------------------

def test_port_in_use_is_reported_and_port_is_exclusive():
    first = TelemetryReceiver(FakeController(), port=0)
    first.audio_engine = FakeEngine()
    assert first.start()
    try:
        assert (first.start_error, first.start_error_kind) == ("", "")
        port = first.sock.getsockname()[1]
        second = TelemetryReceiver(FakeController(), port=port)
        assert second.start() is False
        assert second.start_error_kind == "port_in_use"
        assert second.start_error
        assert second.sock is None and not second.running

        hijacker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            hijacker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with pytest.raises(OSError):
                hijacker.bind(("127.0.0.1", port))
        finally:
            hijacker.close()
    finally:
        first.stop()


@pytest.mark.parametrize("host, port", [
    ("203.0.113.7", 0),
    ("127.0.0.1", 70000),
    ("127.0.0.1", "6969"),
    ("127.0.0.1", None),
    (None, 0),
])
def test_bad_address_is_reported(host, port):
    r = TelemetryReceiver(FakeController(), host=host, port=port)
    assert r.start() is False
    assert r.start_error_kind == "bad_address"
    assert r.sock is None and not r.running


@pytest.mark.parametrize("error, kind", [
    (socket.gaierror(11001, "getaddrinfo failed"), "bad_address"),
    (OSError(10013, "access denied"), "port_in_use"),
    (OSError(10050, "network down"), "other"),
])
def test_bind_errors_close_the_socket(error, kind):
    r = TelemetryReceiver(FakeController(), host="example.invalid", port=0)
    sock = MagicMock()
    sock.bind.side_effect = error
    with patch.object(receiver_module.socket, "socket", return_value=sock):
        assert r.start() is False
    assert r.start_error_kind == kind
    sock.close.assert_called_once()


def test_non_loopback_host_warns_once(caplog):
    r = TelemetryReceiver(FakeController(), host="0.0.0.0", port=0)
    r.audio_engine = FakeEngine()
    sock = MagicMock()
    sock.getsockname.return_value = ("0.0.0.0", 6969)
    sock.recvfrom.side_effect = socket.timeout
    with patch.object(receiver_module.socket, "socket", return_value=sock), caplog.at_level(logging.WARNING):
        with patch.object(r, "_listen_loop"), patch.object(r, "_sm_loop"):
            assert r.start()
        r.stop()
    assert sum("unauthenticated" in rec.getMessage() for rec in caplog.records) == 1


# --- 7. pause -------------------------------------------------------------------------------------

def test_pause_clears_once_and_ignores_everything(rec, clock):
    drive(rec, physics())
    rec._sm_tick()
    assert rec.controller.left[0] == 13
    time.sleep(0.02)
    rec.audio_engine.start_threads.clear()

    rec.paused = True
    assert rec.controller.left == (0, 0, 0, 0) and rec.controller.player_leds == 0
    assert rec.audio_engine.layers == {}
    for i in range(5):
        clock.t += 1.0
        rec.sm.physics = physics(packetId=20 + i)
        rec._sm_tick()
        rec._handle_packet(udp(inst(2, 9, 9, 9), inst(4, 1, 1, 100, 100, 0, 0)))
    assert rec.controller.resets == 1
    assert rec.controller.led == (0, 0, 0)
    assert rec.audio_engine.layers == {} and rec.audio_engine.direct == {}
    assert rec.audio_engine.start_threads == []

    rec.paused = False
    rec._sm_tick()
    assert rec.controller.left[0] == 13


# --- 8. time base ---------------------------------------------------------------------------------

def test_real_elapsed_time_is_used_and_duplicates_accumulate(rec, clock):
    rec.haptic_processor = FakeProcessor(kerb_l=0.5)
    drive(rec, physics(packetId=1))
    rec._sm_tick()
    clock.t += 0.030
    rec._sm_tick()  # duplicate frame
    assert len(rec.haptic_processor.dts) == 1
    assert rec.audio_engine.layers["kerb_l"] == 0.5
    clock.t += 0.020
    rec.sm.physics = physics(packetId=2)
    rec._sm_tick()
    assert rec.haptic_processor.dts[1] == pytest.approx(0.050)


def test_long_gap_restarts_history(rec, clock):
    drive(rec, physics(packetId=1))
    rec._sm_tick()
    clock.t += 3.0
    rec.sm.physics = physics(packetId=2)
    rec._sm_tick()
    assert rec.haptic_processor.resets == 1


def test_trigger_hold_uses_real_time(rec, clock):
    rec.haptic_processor = FakeProcessor(slip=(-0.8, 0, 0, 0))
    drive(rec, physics(packetId=1, brake=1.0))
    rec._sm_tick()
    rec.haptic_processor.slip = [0, 0, 0, 0]
    clock.t += 0.05
    rec.sm.physics = physics(packetId=2, brake=1.0)
    rec._sm_tick()
    assert rec.controller.left[0] == 17
    clock.t += 0.05
    rec.sm.physics = physics(packetId=3, brake=1.0)
    rec._sm_tick()
    assert rec.controller.left[0] == 13


# --- 9 & 14. process monitor and game close -------------------------------------------------------

def scan(rec, *results):
    for result in results:
        if result is None:
            with patch("psutil.process_iter", side_effect=RuntimeError("boom")):
                rec._last_process_check_time = -10.0
                rec._poll_processes()
        else:
            procs = [SimpleNamespace(info={"name": n}) for n in result]
            with patch("psutil.process_iter", return_value=procs):
                rec._last_process_check_time = -10.0
                rec._poll_processes()


def test_scan_failures_and_single_misses_do_not_close_the_game(rec, clock):
    rec.on_game_closed = MagicMock()
    scan(rec, ["acs.exe"], None, None, None)
    clock.t += 10
    rec._sm_tick()
    assert rec._sim_running
    scan(rec, [])
    clock.t += 10
    rec._sm_tick()
    assert rec._sim_running
    rec.on_game_closed.assert_not_called()


@pytest.mark.parametrize("launcher", ["AssettoCorsa.exe", "Content Manager.exe"])
def test_game_closed_fires_once_after_delay(rec, clock, launcher):
    rec.on_game_closed = MagicMock()
    rec.auto_exit_on_game_close = True
    scan(rec, ["acs.exe", launcher])
    scan(rec, [launcher], [launcher])
    clock.t += 60
    rec._sm_tick()
    rec.on_game_closed.assert_not_called()

    scan(rec, [], [])
    clock.t += 1.0
    rec._sm_tick()
    rec.on_game_closed.assert_not_called()
    for _ in range(5):
        clock.t += 1.5
        rec._sm_tick()
    rec.on_game_closed.assert_called_once()

    scan(rec, ["acs.exe"])
    drive(rec, physics())
    rec._sm_tick()
    assert rec.is_game_active


def test_game_closed_needs_a_seen_game_and_the_option(rec, clock):
    rec.on_game_closed = MagicMock()
    rec.auto_exit_on_game_close = True
    rec._handle_packet(udp(inst(2, 1, 1, 1)))
    scan(rec, [], [])
    clock.t += 60
    rec._sm_tick()
    rec.on_game_closed.assert_not_called()

    rec.auto_exit_on_game_close = False
    scan(rec, ["acs.exe"], [], [])
    clock.t += 60
    rec._sm_tick()
    rec.on_game_closed.assert_not_called()


# --- 10. audio start ------------------------------------------------------------------------------

@pytest.mark.parametrize("conn, starts", [(CONN_USB, True), (CONN_BT, False), (CONN_DISCONNECTED, False)])
def test_audio_starts_only_over_usb_and_off_the_telemetry_thread(rec, conn, starts):
    rec.controller.conn_type = conn
    rec.audio_engine.is_active = False
    release = threading.Event()
    started = threading.Event()

    def slow_start(force_retry=False):
        rec.audio_engine.start_threads.append(threading.current_thread())
        started.set()
        release.wait(5)

    rec.audio_engine.ensure_started = slow_start
    drive(rec, physics())
    begin = time.perf_counter()
    for i in range(10):
        rec._last_audio_request = float("-inf")
        rec._sm_tick()
    assert time.perf_counter() - begin < 1.0
    assert started.wait(1.0 if starts else 0.05) is starts
    release.set()
    assert len(rec.audio_engine.start_threads) == (1 if starts else 0)
    assert threading.current_thread() not in rec.audio_engine.start_threads


def test_disconnect_during_audio_start_does_not_block(rec):
    release, started, stopped = threading.Event(), threading.Event(), threading.Event()
    rec.audio_engine.ensure_started = lambda force_retry=False: (started.set(), release.wait(5))
    rec.audio_engine.stop = stopped.set
    rec._request_audio_start()
    assert started.wait(1)
    rec.controller.on_disconnect()
    assert not stopped.is_set()
    release.set()
    assert stopped.wait(1)


def test_disconnect_stops_audio(rec):
    rec.controller.on_disconnect()
    assert rec.audio_engine.calls == ["stop"]


# --- 11. gear LEDs --------------------------------------------------------------------------------

@pytest.mark.parametrize("gear, mask", [
    (0, 0b00100), (1, 0), (2, 0b00001), (3, 0b00011), (4, 0b00111), (5, 0b01111), (6, 0b11111), (7, 0b11111),
    (9, 0b11111),
])
def test_player_leds_show_gear(rec, clock, gear, mask):
    drive(rec, physics(gear=gear))
    rec._sm_tick()
    assert rec.controller.player_leds == mask == rec.last_player_leds
    rec.enable_player_leds = False
    rec._sm_tick()
    assert rec.controller.player_leds == 0


def test_effects_clear_when_session_pauses(rec, clock):
    drive(rec, physics())
    rec._sm_tick()
    assert rec.controller.player_leds
    rec.sm.is_game_running.return_value = False
    rec._sm_tick()
    assert rec.controller.player_leds == 0 and rec.controller.left[0] == 0
    assert rec.haptic_processor.resets == 1
    assert rec.is_game_active is False


# --- 13. lifecycle --------------------------------------------------------------------------------

def live_receiver():
    r = TelemetryReceiver(FakeController(), port=0)
    r.audio_engine = FakeEngine()
    r.haptic_processor = FakeProcessor()
    r._check_ac_processes = lambda: (True, True)
    drive(r, physics())
    assert r.start()
    return r


def test_stop_joins_threads_before_releasing_resources():
    r = live_receiver()
    workers = [r.thread, r.sm_thread]
    alive_at = {}
    r.sm.close.side_effect = lambda: alive_at.setdefault("sm", workers[1].is_alive()
                                                         and threading.current_thread() is not workers[1])
    r.audio_engine.shutdown = lambda: alive_at.setdefault("audio", any(t.is_alive() for t in workers))
    time.sleep(0.05)
    r.stop()
    assert alive_at == {"sm": False, "audio": False}
    assert r.controller.left == (0, 0, 0, 0)
    r.stop()


def test_stop_from_game_closed_callback_on_telemetry_thread():
    r = live_receiver()
    done = threading.Event()
    sm_thread = r.sm_thread
    r.on_telemetry_updated = lambda: (r.stop(), done.set())
    assert done.wait(3)
    sm_thread.join(2)
    assert not sm_thread.is_alive()
    r.sm.close.assert_called()
    assert "shutdown" in r.audio_engine.calls


def test_receiver_can_be_restarted():
    r = live_receiver()
    old_engine = r.audio_engine
    r.stop()
    assert r.start()
    try:
        assert r.audio_engine is not old_engine
        assert r.thread.is_alive() and r.sm_thread.is_alive()
    finally:
        r.stop()


def test_udp_packet_over_a_real_socket_survives_garbage():
    r = TelemetryReceiver(FakeController(), port=0)
    r.audio_engine = FakeEngine()
    r._check_ac_processes = lambda: (False, False)
    got = threading.Event()
    r.on_telemetry_updated = got.set
    assert r.start()
    try:
        address = r.sock.getsockname()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(b"[]", address)
            sender.sendto(b"x" * 9000, address)
            sender.sendto(udp(inst(2, 1, 2, 3)), address)
        assert got.wait(2)
        assert r.last_rgb == (1, 2, 3)
    finally:
        r.stop()


# --- 15. shared memory reader ---------------------------------------------------------------------

def test_connect_releases_partially_open_mappings():
    reader = ACSharedMemoryReader()
    open_handles = set()
    counter = iter(range(1, 100))

    def fake_open(tag, size):
        if tag == "acpmf_static":
            return None, None
        handle = next(counter)
        open_handles.add(handle)
        return handle, handle * 1000

    with patch.object(reader, "_open_shared_mapping", side_effect=fake_open), \
            patch.object(reader, "_close_shared_mapping", side_effect=lambda h, p: open_handles.discard(h)), \
            patch.object(ACSharedMemoryReader, "car_model", ""), \
            patch.object(ACSharedMemoryReader, "max_rpm", 7000):
        assert reader.connect()
        reader.connected = False
        assert reader.connect()
        assert len(open_handles) == 2
        reader.close()
    assert not open_handles


# --- integration with the real telemetry processor and audio engine --------------------------------

@pytest.fixture
def real():
    r = TelemetryReceiver(FakeController(), port=0)
    # No stream: only the layer state is inspected
    r.audio_engine.ensure_started = lambda force_retry=False: True
    r.audio_engine.is_active = True
    yield r
    r.stop()


def test_real_lockup_drives_trigger_and_lightbar_with_zero_gains(real, clock):
    real.haptic_processor.master_gain = 0.0
    real.haptic_processor.lockup_gain = 0.0
    # wheelSlip is an unsigned magnitude here, as AC reports it; only the locked front left wheel tells
    drive(real, physics(brake=1.0, wheelSlip=(2.0, 0.1, 0.1, 0.1), wheelAngularSpeed=(0.0, 84.0, 84.0, 84.0)))
    real._sm_tick()
    assert real.controller.left[0] == 17
    assert real.controller.led == (255, 0, 0)
    assert real.audio_engine.lockup_l == 0.0


def test_real_wheelspin_and_cruising(real, clock):
    drive(real, physics(gas=1.0, tc=3.0, wheelSlip=(0.5,) * 4))
    real._sm_tick()
    assert real.controller.right[0] == 13
    clock.t += 0.016
    real.sm.physics = physics(packetId=11, gas=1.0, wheelAngularSpeed=(84.0, 84.0, 84.0, 130.0))
    real._sm_tick()
    assert real.controller.right[0] == 17


def test_real_engine_receives_scaled_layers(real, clock):
    levels = {}
    for gain in (1.0, 0.5):
        real.paused = True
        real.paused = False
        real.haptic_processor.master_gain = gain
        # sliding sideways at about 20 degrees
        drive(real, physics(localVelocity=(10.0, 0.0, 27.78)))
        real._sm_tick()
        levels[gain] = real.audio_engine.drift
    assert levels[1.0] > 0.1
    assert levels[0.5] == pytest.approx(levels[1.0] / 2)
