"""Regression tests for the haptic audio engine: synthesis, layer timeouts and stream lifecycle."""

import logging
import math
import threading
import time
import tracemalloc
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from DualSenseACBridge.haptics import audio_engine, audio_setup, portaudio_guard
from DualSenseACBridge.haptics.audio_engine import HapticAudioEngine

FS = 48000
N = 1024
OK = SimpleNamespace(output_underflow=False)
UNDERFLOW = SimpleNamespace(output_underflow=True)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(audio_engine, "_now", c, raising=False)
    return c


@pytest.fixture
def engine(clock):
    return HapticAudioEngine(sample_rate=FS, block_size=N)


def render(engine, blocks=1, status=None):
    chunks = []
    for _ in range(blocks):
        out = np.full((N, 4), 9.0, dtype=np.float32)
        engine._audio_callback(out, N, None, status)
        chunks.append(out)
    return np.concatenate(chunks)


def sine(freq, samples, harmonic=1.0):
    return np.array([math.sin(2 * math.pi * freq * harmonic * i / FS) for i in range(samples)])


# --- synthesis -------------------------------------------------------------------------------

@pytest.mark.parametrize("layers, freq, gain_l, gain_r", [
    (dict(gear_shift=0.5), 48.0, 0.475, 0.475),
    (dict(ffb_l=1.0, ffb_r=0.4), 38.0, 0.5, 0.2),
])
def test_single_sine_layers(engine, layers, freq, gain_l, gain_r):
    engine.update_layers(**layers)
    out = render(engine, 4)
    wave = sine(freq, 4 * N)
    np.testing.assert_allclose(out[:, 2], wave * gain_l, atol=2e-4)
    np.testing.assert_allclose(out[:, 3], wave * gain_r, atol=2e-4)
    assert not out[:, :2].any()


def test_direct_tone_has_independent_frequencies(engine):
    engine.update_haptics(0.8, 0.3, 200.0, 75.0)
    out = render(engine, 4)
    np.testing.assert_allclose(out[:, 2], sine(200.0, 4 * N) * 0.8, atol=2e-4)
    np.testing.assert_allclose(out[:, 3], sine(75.0, 4 * N) * 0.3, atol=2e-4)


def test_kerb_waveform(engine):
    engine.update_layers(kerb_l=0.5, kerb_r=0.2)
    out = render(engine, 3)
    wave = sine(190, 3 * N) + 0.5 * sine(190, 3 * N, 2) + 0.25 * sine(190, 3 * N, 4)
    np.testing.assert_allclose(out[:, 2], wave * 0.35, atol=2e-4)
    np.testing.assert_allclose(out[:, 3], wave * 0.14, atol=2e-4)


def test_lockup_is_26hz_square(engine):
    engine.update_layers(lockup_l=1.0, lockup_r=0.5)
    out = render(engine, 4)
    wave = sine(26, 4 * N)
    clear = np.abs(wave) > 1e-3  # ignore samples on the zero crossing itself
    np.testing.assert_allclose(out[clear, 2], np.sign(wave[clear]) * 0.85, atol=1e-6)
    np.testing.assert_allclose(out[clear, 3], np.sign(wave[clear]) * 0.425, atol=1e-6)


def test_drift_is_55hz_plus_bounded_zero_mean_noise(engine):
    engine.update_layers(drift=1.0)
    out = render(engine, 48)
    noise = out[:, 2] / 0.65 - 0.75 * sine(55, 48 * N)
    assert np.abs(noise).max() <= 0.351
    assert abs(noise.mean()) < 0.01
    assert noise.std() == pytest.approx(0.35 / math.sqrt(3), rel=0.05)
    np.testing.assert_array_equal(out[:, 2], out[:, 3])


def test_mix_is_clipped(engine):
    engine.update_layers(kerb_l=1, kerb_r=1, gear_shift=1, lockup_l=1, lockup_r=1, ffb_l=1, ffb_r=1)
    engine.update_haptics(1.0, 1.0)
    out = render(engine, 4)
    assert np.abs(out).max() == 1.0


def test_no_array_allocations_per_block(engine):
    out = np.zeros((N, 4), dtype=np.float32)
    engine.update_layers(1, 1, 1, 1, 1, 1, 1, 1)
    engine.update_haptics(1.0, 1.0, 200.0, 90.0, 1.0, 1.0)
    for _ in range(100):
        engine._audio_callback(out, N, None, OK)
    tracemalloc.start()
    try:
        engine._audio_callback(out, N, None, OK)
        worst = 0
        for _ in range(100):
            base = tracemalloc.get_traced_memory()[0]
            tracemalloc.reset_peak()
            engine._audio_callback(out, N, None, OK)
            worst = max(worst, tracemalloc.get_traced_memory()[1] - base)
    finally:
        tracemalloc.stop()
    assert worst < N * 4  # smaller than a single float32 block


def test_callback_neither_logs_nor_locks(engine, monkeypatch):
    engine.update_layers(ffb_l=0.5)
    monkeypatch.setattr(audio_engine, "logger", MagicMock(side_effect=AssertionError))
    held = threading.Event()
    release = threading.Event()

    def hold():
        with portaudio_guard.LOCK:
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    worker = threading.Thread(target=lambda: render(engine, 5, UNDERFLOW), daemon=True)
    worker.start()
    worker.join(2)
    blocked = worker.is_alive()
    release.set()
    holder.join()
    assert not blocked
    assert audio_engine.logger.mock_calls == []


# --- input sanitising ------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), None, "x", 10 ** 400])
def test_bad_amplitudes_are_silent(engine, bad):
    engine.update_layers(*[bad] * 8)
    engine.update_haptics(bad, bad, 120.0, 120.0, bad, bad)
    assert not render(engine).any()


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -5.0, 9.9, 1000.1, 1e300, None])
def test_bad_frequency_uses_120hz_and_does_not_poison(engine, bad):
    engine.update_haptics(1.0, 1.0, bad, bad)
    np.testing.assert_allclose(render(engine)[:, 2], sine(120, N), atol=2e-4)
    engine.update_haptics(1.0, 1.0, 100.0, 100.0)
    assert np.isfinite(render(engine, 3)).all()


def test_non_finite_phase_heals(engine):
    names = [n for n in vars(engine) if n.startswith("phase_")]
    assert names
    for name in names:
        setattr(engine, name, float("nan"))
    engine.update_layers(1, 1, 1, 1, 1, 1, 1, 1)
    engine.update_haptics(1.0, 1.0)
    out = render(engine, 2)
    assert np.isfinite(out).all()
    assert out.any()
    assert all(math.isfinite(getattr(engine, n)) for n in names)


# --- layer independence ----------------------------------------------------------------------

def test_direct_layer_expires_while_telemetry_runs(engine, clock):
    engine.update_haptics(1.0, 1.0, 120.0, 120.0, 1.0, 1.0)
    for _ in range(20):
        clock.now += 0.016
        engine.update_layers()
    assert not render(engine).any()


def test_telemetry_layer_expires_while_direct_runs(engine, clock):
    engine.update_layers(kerb_l=1.0, kerb_r=1.0)
    clock.now += 0.3
    engine.update_haptics(0.5, 0.0)
    out = render(engine)
    np.testing.assert_allclose(out[:, 2], sine(120, N) * 0.5, atol=2e-4)
    assert not out[:, 3].any()


def test_layers_survive_up_to_timeout(engine, clock):
    engine.update_haptics(0.5, 0.5)
    engine.update_layers(ffb_l=0.5)
    clock.now += 0.24
    assert render(engine).any()
    clock.now += 0.02
    assert not render(engine).any()


def test_sources_mix(engine):
    engine.update_layers(gear_shift=0.4)
    engine.update_haptics(0.3, 0.0, 200.0, 200.0)
    out = render(engine)
    np.testing.assert_allclose(out[:, 2], sine(48, N) * 0.38 + sine(200, N) * 0.3, atol=2e-4)
    np.testing.assert_allclose(out[:, 3], sine(48, N) * 0.38, atol=2e-4)


def test_direct_abs_cleared_by_zero(engine):
    engine.update_haptics(0.0, 0.0, 120.0, 120.0, 1.0, 0.5)
    assert (engine.lockup_l, engine.lockup_r) == (1.0, 0.5)
    assert render(engine).any()
    engine.update_haptics(0.0, 0.0, 120.0, 120.0, 0.0, 0.0)
    assert (engine.lockup_l, engine.lockup_r) == (0.0, 0.0)
    assert not render(engine).any()


def test_stop_telemetry_layers_keeps_direct(engine):
    engine.update_layers(1, 1, 1, 1, 1, 1, 1, 1)
    engine.update_haptics(0.5, 0.25)
    engine.stop_telemetry_layers()
    assert (engine.test_l, engine.test_r, engine.lockup_l) == (0.5, 0.25, 0.0)
    np.testing.assert_allclose(render(engine)[:, 2], sine(120, N) * 0.5, atol=2e-4)
    engine.stop_all()
    assert not render(engine).any()


# --- underflow -------------------------------------------------------------------------------

@pytest.mark.parametrize("healthy", [None, 0, OK])
def test_isolated_underflows_do_not_request_recovery(engine, healthy):
    for _ in range(6):
        render(engine, 2, UNDERFLOW)
        render(engine, 1, healthy)
    assert engine.needs_recovery is False
    render(engine, 3, UNDERFLOW)
    assert engine.needs_recovery is True


# --- lifecycle -------------------------------------------------------------------------------

class FakePortAudio:
    """Stands in for sounddevice and records illegal use of PortAudio."""

    def __init__(self):
        self.devices = [
            dict(name="Speakers", max_output_channels=2, hostapi=0),
            dict(name="Speakers (DualSense Wireless Controller)", max_output_channels=4, hostapi=0),
        ]
        self.streams = []
        self.fail_exclusive_start = False
        self.fail_open = False
        self.enumerations = 0
        self.violations = []
        self.open_delay = 0.0

    @property
    def open(self):
        return [s for s in self.streams if not s.closed]

    def query_devices(self, *a, **k):
        return self.devices

    def query_hostapis(self, *a, **k):
        return [dict(name="Windows WASAPI")]

    def WasapiSettings(self, exclusive=False):
        return "exclusive" if exclusive else "shared"

    def _terminate(self):
        self.enumerations += 1
        if self.open:
            self.violations.append("terminate with open stream")

    def _initialize(self):
        pass

    def OutputStream(self, extra_settings=None, **kwargs):
        if self.fail_open:
            raise RuntimeError("busy")
        pa = self

        class Stream:
            closed = False
            active = False

            def start(self):
                if extra_settings == "exclusive" and pa.fail_exclusive_start:
                    raise RuntimeError("exclusive denied")
                time.sleep(pa.open_delay)
                self.active = True

            def stop(self):
                self.active = False

            def close(self):
                if self.closed:
                    pa.violations.append("double close")
                self.active = False
                self.closed = True

        if self.open:
            self.violations.append("second stream opened")
        stream = Stream()
        self.streams.append(stream)
        return stream


@pytest.fixture
def pa(monkeypatch):
    fake = FakePortAudio()
    monkeypatch.setattr(audio_engine, "sd", fake)
    monkeypatch.setattr(portaudio_guard, "_open_streams", 0)
    monkeypatch.setattr(audio_engine, "_volume_initialised", False, raising=False)
    fake.volume = MagicMock(return_value=(True, "DualSense"))
    fake.configure = MagicMock(return_value={})
    monkeypatch.setattr(audio_setup, "_set_volume_pycaw", fake.volume)
    monkeypatch.setattr(audio_setup, "configure_dualsense_audio", fake.configure, raising=False)
    return fake


def test_start_never_reconfigures_windows_and_sets_volume_once(engine, pa):
    pa.fail_open = True
    assert engine.start() is False
    pa.volume.assert_not_called()
    pa.fail_open = False
    for _ in range(3):
        assert engine.start() is True
        engine.stop()
    assert HapticAudioEngine().start() is True
    pa.volume.assert_called_once_with(1.0)
    pa.configure.assert_not_called()


def test_volume_failure_does_not_break_start(engine, pa, caplog):
    pa.volume.side_effect = OSError("COM")
    with caplog.at_level(logging.INFO):
        assert engine.start() is True
    assert caplog.records == []


def test_failed_exclusive_stream_is_closed_before_shared_fallback(engine, pa):
    pa.fail_exclusive_start = True
    assert engine.start() is True
    assert len(pa.streams) == 2 and len(pa.open) == 1
    assert pa.violations == []
    engine.stop()
    assert pa.open == []
    assert not portaudio_guard.has_open_streams()


def test_failed_start_leaves_nothing_open(engine, pa):
    pa.fail_open = True
    assert engine.start() is False
    assert engine.is_active is False
    assert not portaudio_guard.has_open_streams()


def test_open_stream_is_registered_with_guard(engine, pa):
    engine.start()
    assert portaudio_guard.has_open_streams()
    before = pa.enumerations
    engine.refresh_devices()
    engine.find_dualsense_audio_device(force_refresh=True)
    assert pa.enumerations == before


def test_dead_stream_is_closed_and_reopened(engine, pa, clock):
    engine.start()
    pa.streams[0].active = False  # device unplugged
    pa.devices = []
    assert engine.ensure_started() is False
    assert engine.is_active is False
    assert pa.open == []
    pa.devices = FakePortAudio().devices
    clock.now += 60
    assert engine.ensure_started() is True
    assert pa.violations == []


def test_stop_closes_even_if_stop_raises(engine, pa):
    engine.start()
    pa.streams[0].stop = MagicMock(side_effect=RuntimeError("gone"))
    engine.stop()
    assert pa.open == []
    assert not portaudio_guard.has_open_streams()


def attempts_over(engine, pa, clock, seconds):
    times = []
    for _ in range(int(seconds * 10)):
        before = pa.enumerations
        engine.ensure_started()
        if pa.enumerations != before:
            times.append(clock.now)
        clock.now += 0.1
    return [b - a for a, b in zip(times, times[1:])]


def test_backoff_grows_to_30s_without_device(engine, pa, clock):
    pa.devices = []
    gaps = attempts_over(engine, pa, clock, 200)
    assert gaps[0] == pytest.approx(3.0, abs=0.2)
    assert all(b >= a - 0.2 for a, b in zip(gaps, gaps[1:]))
    assert gaps[-1] == pytest.approx(30.0, abs=0.2)


def test_force_retry_bypasses_backoff_and_success_resets_it(engine, pa, clock):
    pa.devices = []
    attempts_over(engine, pa, clock, 100)
    pa.devices = FakePortAudio().devices
    assert engine.ensure_started(force_retry=True) is True
    engine.stop()
    pa.devices = []
    clock.now += 60
    assert attempts_over(engine, pa, clock, 5)[0] == pytest.approx(3.0, abs=0.2)


def test_recovery_reopens_stream_and_is_logged_outside_callback(engine, pa, clock, caplog):
    engine.start()
    render(engine, 3, UNDERFLOW)
    assert caplog.records == []
    with caplog.at_level(logging.WARNING):
        assert engine.ensure_started() is True
    assert caplog.records
    assert engine.needs_recovery is False
    assert len(pa.streams) == 2 and len(pa.open) == 1
    assert pa.violations == []


def test_underflow_flag_of_dead_stream_does_not_restart_the_new_one(engine, pa):
    engine.start()
    render(engine, 3, UNDERFLOW)
    pa.streams[0].active = False
    assert engine.ensure_started() is True
    assert engine.ensure_started() is True
    assert len(pa.streams) == 2


def test_shutdown_refuses_later_starts(engine, pa):
    engine.start()
    engine.shutdown()
    assert pa.open == []
    assert engine.start() is False
    assert engine.ensure_started(force_retry=True) is False
    engine.needs_recovery = True
    assert engine.ensure_started() is False
    assert engine.recover_stream() is False
    assert pa.open == []


def test_concurrent_forced_starts_open_one_stream(engine, pa):
    pa.open_delay = 0.02
    results = []
    threads = [threading.Thread(target=lambda: results.append(engine.ensure_started(force_retry=True))) for _ in range(8)]
    [t.start() for t in threads]
    [t.join(5) for t in threads]
    assert results == [True] * 8
    assert len(pa.streams) == 1


def test_concurrent_lifecycle_stress(engine, pa):
    errors = []

    def run(action):
        try:
            for _ in range(40):
                action()
        except Exception as e:
            errors.append(e)

    def recover():
        engine.needs_recovery = True
        engine.last_recovery_time = float("-inf")
        engine.recover_stream()

    actions = [engine.start, engine.stop, engine.ensure_started, recover, engine.refresh_devices,
               lambda: engine.ensure_started(force_retry=True)]
    threads = [threading.Thread(target=run, args=(a,)) for a in actions]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert not any(t.is_alive() for t in threads)
    engine.shutdown()
    assert errors == []
    assert pa.violations == []
    assert pa.open == []
    assert not portaudio_guard.has_open_streams()


def test_unforced_ensure_started_does_not_wait_for_busy_portaudio(engine, pa):
    engine.start()
    held, release = threading.Event(), threading.Event()

    def hold():
        with portaudio_guard.LOCK:
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    result = []
    caller = threading.Thread(target=lambda: result.append(engine.ensure_started()))
    caller.start()
    caller.join(2)
    release.set()
    holder.join()
    caller.join(5)
    assert result == [True]
