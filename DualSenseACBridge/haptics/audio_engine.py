"""
Multi-layer audio haptics synthesizer for DualSense Voice Coil Actuators.
Synthesizes distinct frequency profiles routed directly to DualSense haptic channels (channels 2 & 3).
"""

import math
import time
import logging
from typing import NamedTuple, Optional, Tuple

from . import portaudio_guard

try:
    import numpy as np
    import sounddevice as sd
    HAS_AUDIO_LIBS = True
except Exception:
    np = None
    sd = None
    HAS_AUDIO_LIBS = False

logger = logging.getLogger("DualSenseACBridge.AudioHaptics")

_now = time.perf_counter

LAYER_TIMEOUT = 0.25  # seconds without updates before a source is silenced
RETRY_DELAY_MIN = 3.0
RETRY_DELAY_MAX = 30.0
DEFAULT_FREQ = 120.0

_NEVER = float("-inf")
_TWO_PI = 2.0 * math.pi
_NOISE_SAMPLES = 1 << 17

_volume_initialised = False


def _amplitude(value) -> float:
    """Converts untrusted input to an amplitude in [0, 1]; anything unusable is silence."""
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, value))


def _frequency(value) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_FREQ
    return value if 10.0 <= value <= 1000.0 else DEFAULT_FREQ


class _TelemetryLayers(NamedTuple):
    updated: float = _NEVER
    kerb_l: float = 0.0
    kerb_r: float = 0.0
    drift: float = 0.0
    gear_shift: float = 0.0
    lockup_l: float = 0.0
    lockup_r: float = 0.0
    ffb_l: float = 0.0
    ffb_r: float = 0.0


class _DirectLayer(NamedTuple):
    updated: float = _NEVER
    amp_l: float = 0.0
    amp_r: float = 0.0
    freq_l: float = DEFAULT_FREQ
    freq_r: float = DEFAULT_FREQ
    abs_l: float = 0.0
    abs_r: float = 0.0


_NO_TELEMETRY = _TelemetryLayers()
_NO_DIRECT = _DirectLayer()


def _set_endpoint_volume_once():
    """Raises the DualSense endpoint volume to 100% once per process, keeping later user changes."""
    global _volume_initialised
    if _volume_initialised:
        return
    _volume_initialised = True
    try:
        from .audio_setup import _set_volume_pycaw
        ok, _ = _set_volume_pycaw(1.0)
        if not ok:
            logger.debug("DualSense endpoint volume was not set.")
    except Exception as e:
        logger.debug(f"DualSense endpoint volume was not set: {e}")


class HapticAudioEngine:
    """
    Manages 4-channel audio stream to drive DualSense voice coil haptic actuators.

    Threading: portaudio_guard.LOCK (re-entrant, process-wide) is the only lock and serializes the
    whole stream lifecycle. The audio callback never takes it: layer parameters are immutable tuples
    that writers replace atomically, and the callback only raises flags for ensure_started() to handle.
    """

    def __init__(self, sample_rate: int = 48000, block_size: int = 1024):
        self.sample_rate = sample_rate
        self.block_size = block_size

        self.stream: Optional[sd.OutputStream] = None
        self.running: bool = False
        self.is_active: bool = False
        self.device_index: Optional[int] = None
        self.device_name: str = "Not Found"
        self.device_channels: int = 0
        self.last_retry_time: float = _NEVER
        self._missing_device_count: int = 0
        self._shutdown: bool = False

        # Independent parameter sources, each with its own timeout
        self._telemetry = _NO_TELEMETRY
        self._direct = _NO_DIRECT

        # Continuous phase accumulators for seamless waveform synthesis across audio blocks
        self.phase_kerb: float = 0.0
        self.phase_drift: float = 0.0
        self.phase_gear: float = 0.0
        self.phase_abs: float = 0.0
        self.phase_ffb: float = 0.0
        self.phase_test_l: float = 0.0
        self.phase_test_r: float = 0.0
        self._noise_pos: int = 0

        # Stability & self-healing state
        self.underflow_count: int = 0
        self.consecutive_underflows: int = 0
        self.needs_recovery: bool = False
        self.last_recovery_time: float = _NEVER

        # Pre-allocated synthesis buffer pool to prevent GC pauses inside audio callback
        self._preallocated: dict = {}
        self._init_buffers(self.block_size)

    def _init_buffers(self, size: int):
        """Pre-allocates synthesis work buffers for zero-allocation audio callback processing."""
        if not HAS_AUDIO_LIBS or np is None:
            self._preallocated = {}
            return
        dt = 1.0 / self.sample_rate
        self._preallocated = {
            "t": (np.arange(size, dtype=np.float32) * dt),
            "phase": np.zeros(size, dtype=np.float32),
            "wave": np.zeros(size, dtype=np.float32),
            "tmp": np.zeros(size, dtype=np.float32),
            "mask": np.zeros(size, dtype=bool),
            "noise": np.random.uniform(-0.35, 0.35, max(_NOISE_SAMPLES, 2 * size)).astype(np.float32),
            "mix_left": np.zeros(size, dtype=np.float32),
            "mix_right": np.zeros(size, dtype=np.float32),
        }

    # Current layer intensities (read-only views of the published parameters)
    kerb_l = property(lambda self: self._telemetry.kerb_l)
    kerb_r = property(lambda self: self._telemetry.kerb_r)
    drift = property(lambda self: self._telemetry.drift)
    gear_shift = property(lambda self: self._telemetry.gear_shift)
    lockup_l = property(lambda self: max(self._telemetry.lockup_l, self._direct.abs_l))
    lockup_r = property(lambda self: max(self._telemetry.lockup_r, self._direct.abs_r))
    ffb_l = property(lambda self: self._telemetry.ffb_l)
    ffb_r = property(lambda self: self._telemetry.ffb_r)
    test_l = property(lambda self: self._direct.amp_l)
    test_r = property(lambda self: self._direct.amp_r)
    test_freq_l = property(lambda self: self._direct.freq_l)
    test_freq_r = property(lambda self: self._direct.freq_r)

    def refresh_devices(self):
        """Forces PortAudio to re-enumerate Windows audio devices without restarting Python."""
        if HAS_AUDIO_LIBS and sd is not None:
            if portaudio_guard.reinitialize(sd):
                logger.debug("PortAudio device cache re-initialized.")

    @staticmethod
    def _query_candidates() -> list:
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
        wasapi_api_indices = [i for i, h in enumerate(hostapis) if "WASAPI" in h.get("name", "").upper()]

        candidates = []
        keywords = ("WIRELESS CONTROLLER", "DUALSENSE", "PLAYSTATION")
        for idx, dev in enumerate(devices):
            name = dev.get("name", "").upper()
            out_ch = dev.get("max_output_channels", 0)
            if out_ch > 0 and any(kw in name for kw in keywords):
                is_wasapi = dev.get("hostapi", -1) in wasapi_api_indices
                score = (10 if is_wasapi else 1) + (10 if out_ch >= 4 else 0)
                candidates.append((score, idx, dev.get("name", ""), out_ch))
        return candidates

    def find_dualsense_audio_device(self, force_refresh: bool = False) -> Tuple[Optional[int], str, int]:
        """Locates DualSense 4-channel audio endpoint, prioritizing WASAPI on Windows."""
        if not HAS_AUDIO_LIBS or sd is None:
            return None, "sounddevice library missing", 0
        with portaudio_guard.LOCK:
            try:
                if force_refresh:
                    self.refresh_devices()
                candidates = self._query_candidates()

                # If not found on the cached list and we haven't refreshed yet, refresh PortAudio and retry once
                if not candidates and not force_refresh:
                    self.refresh_devices()
                    candidates = self._query_candidates()

                if not candidates:
                    return None, "Not Detected", 0
                candidates.sort(key=lambda c: c[0], reverse=True)
                return candidates[0][1], candidates[0][2], candidates[0][3]
            except Exception as e:
                return None, f"Error: {e}", 0

    def _stream_alive(self) -> bool:
        """Call while holding portaudio_guard.LOCK: another thread could free the native stream."""
        try:
            return bool(self.running and self.stream and self.stream.active)
        except Exception:
            return False

    def _open_stream(self, **extra):
        """Opens and starts a stream; a stream that fails to start is closed before re-raising."""
        stream = sd.OutputStream(
            device=self.device_index,
            channels=4,
            samplerate=self.sample_rate,
            blocksize=self.block_size,
            dtype="float32",
            latency="low",
            callback=self._audio_callback,
            **extra,
        )
        portaudio_guard.stream_opened()
        try:
            stream.start()
        except Exception:
            self._close_stream(stream)
            raise
        return stream

    @staticmethod
    def _close_stream(stream):
        try:
            stream.close()
        except Exception as e:
            logger.debug(f"Audio stream close note: {e}")
        finally:
            portaudio_guard.stream_closed()

    def start(self, force_refresh: bool = False) -> bool:
        """Initializes and starts the 4-channel low-latency audio stream."""
        if not HAS_AUDIO_LIBS:
            self.is_active = False
            return False
        with portaudio_guard.LOCK:
            if self._shutdown:
                return False
            if self._stream_alive():
                return True
            # A dead stream must be closed first: it would block device re-enumeration
            self.stop()
            self.needs_recovery = False  # raised by the previous stream
            self.consecutive_underflows = 0

            dev_idx, dev_name, dev_channels = self.find_dualsense_audio_device(force_refresh=force_refresh)
            self.device_index = dev_idx
            self.device_name = dev_name
            self.device_channels = dev_channels
            if dev_idx is None or dev_channels < 4:
                return False

            try:
                self.stream = self._open_stream(extra_settings=sd.WasapiSettings(exclusive=True))
            except Exception as exclusive_err:
                logger.debug(f"Exclusive audio stream unavailable, trying shared mode: {exclusive_err}")
                try:
                    self.stream = self._open_stream()
                except Exception as e:
                    logger.debug(f"Haptic audio stream could not be opened: {e}")
                    return False

            self.running = True
            self.is_active = True
            self._missing_device_count = 0
            _set_endpoint_volume_once()
            return True

    def recover_stream(self) -> bool:
        """Performs a clean, fast reset/reopen of PortAudio stream when underflow loop occurs."""
        with portaudio_guard.LOCK:
            if self._shutdown:
                return False
            now = _now()
            if now - self.last_recovery_time < 2.0:
                return self._stream_alive()
            self.last_recovery_time = now
            logger.warning(
                f"Haptic audio underflow loop detected ({self.underflow_count} underflows); restarting the stream..."
            )
            self.stop()
            self.needs_recovery = False
            self.underflow_count = 0
            self.consecutive_underflows = 0
            return self.start(force_refresh=True)

    def ensure_started(self, force_retry: bool = False) -> bool:
        """Attempts to start the engine with retry backoff or triggers recovery if underflow loop detected."""
        # The 60 Hz telemetry loop must not stall while another thread opens or enumerates devices
        if not portaudio_guard.LOCK.acquire(blocking=force_retry):
            return self.is_active
        try:
            if self._shutdown:
                return False
            if self._stream_alive():
                return self.recover_stream() if self.needs_recovery else True
            if self.stream is not None:
                self.stop()
            now = _now()
            # 3, 6, 12, 24, 30, 30... seconds between attempts while no device is found
            doublings = min(max(self._missing_device_count - 1, 0), 10)
            retry_delay = min(RETRY_DELAY_MAX, RETRY_DELAY_MIN * 2 ** doublings)
            if not force_retry and now - self.last_retry_time < retry_delay:
                return False
            self.last_retry_time = now
            if self.start(force_refresh=True):
                return True
            if self.device_index is not None and self.device_channels >= 4:
                self._missing_device_count = 0
            elif not force_retry:
                self._missing_device_count += 1
            return False
        finally:
            portaudio_guard.LOCK.release()

    def stop(self):
        """Stops and closes active audio stream."""
        with portaudio_guard.LOCK:
            self.running = False
            self.is_active = False
            stream, self.stream = self.stream, None
            if stream is None:
                return
            try:
                stream.stop()
            except Exception as e:
                logger.debug(f"Audio stream stop note: {e}")
            self._close_stream(stream)

    def shutdown(self):
        """Stops the engine permanently; later start attempts are refused."""
        self._shutdown = True
        self.stop_all()
        self.stop()

    def update_layers(self, kerb_l=0.0, kerb_r=0.0, drift=0.0, gear_shift=0.0, lockup_l=0.0, lockup_r=0.0, ffb_l=0.0, ffb_r=0.0, *args, **kwargs):
        """Thread-safe update of individual telemetry effect layer intensities."""
        self._telemetry = _TelemetryLayers(
            _now(),
            _amplitude(kerb_l),
            _amplitude(kerb_r),
            _amplitude(drift),
            _amplitude(gear_shift),
            _amplitude(lockup_l),
            _amplitude(lockup_r),
            _amplitude(ffb_l),
            _amplitude(ffb_r),
        )

    def update_haptics(self, left_amp: float, right_amp: float, left_freq: float = 120.0, right_freq: float = 120.0, abs_l: float = 0.0, abs_r: float = 0.0, *args, **kwargs):
        """Direct / Diagnostic haptics update with progressive amplitude and frequency."""
        self._direct = _DirectLayer(
            _now(),
            _amplitude(left_amp),
            _amplitude(right_amp),
            _frequency(left_freq),
            _frequency(right_freq),
            _amplitude(abs_l),
            _amplitude(abs_r),
        )

    def stop_telemetry_layers(self):
        """Silences telemetry layers only; the direct / diagnostic layer keeps playing."""
        self._telemetry = _NO_TELEMETRY

    def stop_all(self):
        """Reset all active telemetry and test haptic layers to zero."""
        self._telemetry = _NO_TELEMETRY
        self._direct = _NO_DIRECT

    def _advance_phase(self, phase: float, freq: float, frames: int, buf: dict) -> float:
        """Fills buf["phase"] with this block's phase ramp and returns the next block's start phase."""
        if not math.isfinite(phase):
            phase = 0.0
        ramp = buf["phase"][:frames]
        np.multiply(buf["t"][:frames], _TWO_PI * freq, out=ramp)
        np.add(ramp, phase, out=ramp)
        return (phase + _TWO_PI * freq * frames / self.sample_rate) % _TWO_PI

    @staticmethod
    def _add_scaled(mix, wave, gain: float, tmp):
        np.multiply(wave, gain, out=tmp)
        np.add(mix, tmp, out=mix)

    def _audio_callback(self, outdata, frames, time_info, status):
        """Real-time audio callback synthesizing and mixing tactile waveforms into buffer."""
        # Real-time thread: no locks, no logging, no array allocations.
        # 1. Track PortAudio buffer underflows; ensure_started() performs and logs the recovery
        if status and getattr(status, "output_underflow", False):
            self.underflow_count += 1
            self.consecutive_underflows += 1
            if self.consecutive_underflows >= 3:
                self.needs_recovery = True
        else:
            self.consecutive_underflows = 0

        # 2. Watchdog: each source is silenced on its own after 250ms without updates
        now = _now()
        tele = self._telemetry
        direct = self._direct
        if now - tele.updated > LAYER_TIMEOUT:
            tele = _NO_TELEMETRY
        if now - direct.updated > LAYER_TIMEOUT:
            direct = _NO_DIRECT

        _, k_l, k_r, drift, gear, l_l, l_r, f_l, f_r = tele
        _, t_l, t_r, freq_t_l, freq_t_r, abs_l, abs_r = direct
        # Both sources may report the same lockup: take the stronger one instead of doubling it
        l_l = max(l_l, abs_l)
        l_r = max(l_r, abs_r)

        # Mute output if all effect layers are zeroed
        if max(k_l, k_r, drift, gear, l_l, l_r, f_l, f_r, t_l, t_r) < 0.001:
            outdata.fill(0.0)
            return

        # Ensure preallocated buffers are appropriately sized
        if not self._preallocated or len(self._preallocated.get("t", [])) < frames:
            self._init_buffers(max(frames, self.block_size))

        buf = self._preallocated
        phase = buf["phase"][:frames]
        wave = buf["wave"][:frames]
        tmp = buf["tmp"][:frames]
        mix_left = buf["mix_left"][:frames]
        mix_right = buf["mix_right"][:frames]
        mix_left.fill(0.0)
        mix_right.fill(0.0)

        # 1. Kerbs: 190 Hz composite wave with 2nd and 4th harmonics for sharp transient bite
        if k_l > 0.01 or k_r > 0.01:
            self.phase_kerb = self._advance_phase(self.phase_kerb, 190.0, frames, buf)
            np.sin(phase, out=wave)
            for gain in (0.5, 0.25):
                np.multiply(phase, 2.0, out=phase)
                np.sin(phase, out=tmp)
                np.multiply(tmp, gain, out=tmp)
                np.add(wave, tmp, out=wave)
            self._add_scaled(mix_left, wave, k_l * 0.7, tmp)
            self._add_scaled(mix_right, wave, k_r * 0.7, tmp)

        # 2. Drift / Slip: 55 Hz fundamental mixed with white noise for tire scrub
        if drift > 0.01:
            self.phase_drift = self._advance_phase(self.phase_drift, 55.0, frames, buf)
            np.sin(phase, out=wave)
            np.multiply(wave, 0.75, out=wave)
            noise = buf["noise"]
            if self._noise_pos + frames > len(noise):
                self._noise_pos = 0
            np.add(wave, noise[self._noise_pos:self._noise_pos + frames], out=wave)
            self._noise_pos += frames
            self._add_scaled(mix_left, wave, drift * 0.65, tmp)
            self._add_scaled(mix_right, wave, drift * 0.65, tmp)

        # 3. Gear Shift: 48 Hz single-pulse kick transient
        if gear > 0.01:
            self.phase_gear = self._advance_phase(self.phase_gear, 48.0, frames, buf)
            np.sin(phase, out=wave)
            self._add_scaled(mix_left, wave, gear * 0.95, tmp)
            self._add_scaled(mix_right, wave, gear * 0.95, tmp)

        # 4. Lockup / ABS: 26 Hz square pulse simulating hydraulic valve cycling
        # Symmetric bipolar pulse (+0.85 / -0.85) ensures ZERO DC offset
        if l_l > 0.01 or l_r > 0.01:
            self.phase_abs = self._advance_phase(self.phase_abs, 26.0, frames, buf)
            mask = buf["mask"][:frames]
            np.sin(phase, out=tmp)
            np.greater(tmp, 0.0, out=mask)
            wave.fill(-0.85)
            np.copyto(wave, 0.85, where=mask)
            self._add_scaled(mix_left, wave, l_l, tmp)
            self._add_scaled(mix_right, wave, l_r, tmp)

        # 5. Diagnostic / Test Vibration: progressive smooth tone (120 Hz)
        if t_l > 0.005 or t_r > 0.005:
            self.phase_test_l = self._advance_phase(self.phase_test_l, freq_t_l, frames, buf)
            np.sin(phase, out=wave)
            self._add_scaled(mix_left, wave, t_l, tmp)
            self.phase_test_r = self._advance_phase(self.phase_test_r, freq_t_r, frames, buf)
            np.sin(phase, out=wave)
            self._add_scaled(mix_right, wave, t_r, tmp)

        # 6. Force Feedback (FFB): 38 Hz smooth mechanical rack load & transient jolts
        if f_l > 0.01 or f_r > 0.01:
            self.phase_ffb = self._advance_phase(self.phase_ffb, 38.0, frames, buf)
            np.sin(phase, out=wave)
            self._add_scaled(mix_left, wave, f_l * 0.50, tmp)
            self._add_scaled(mix_right, wave, f_r * 0.50, tmp)

        # DualSense USB audio endpoint routing:
        # Channels 0 & 1: 3.5mm headphone jack
        # Channels 2 & 3: Left & Right Voice Coil Actuators (haptic motors)
        outdata[:, 0] = 0.0
        outdata[:, 1] = 0.0
        np.clip(mix_left, -1.0, 1.0, out=outdata[:, 2])
        np.clip(mix_right, -1.0, 1.0, out=outdata[:, 3])
