"""
Unit tests for HapticAudioEngine stability, underflow self-healing,
zero-allocation callback synthesis, and controller lifecycle audio reset.
"""

import math
import time
import pytest
from unittest.mock import MagicMock, patch

import numpy as np
from DualSenseACBridge.haptics.audio_engine import HapticAudioEngine


def test_default_block_size_is_stable():
    """Verify that default audio block size is increased to at least 1024 (21ms) for WASAPI stability."""
    engine = HapticAudioEngine()
    assert engine.block_size >= 1024, f"block_size {engine.block_size} is too small for Windows WASAPI; should be >= 1024"


def test_audio_callback_detects_underflow_and_requests_recovery():
    """
    Verify that _audio_callback tracks PortAudio status.output_underflow.
    When consecutive underflows exceed threshold (e.g. 3+), engine flags needs_recovery.
    """
    engine = HapticAudioEngine(sample_rate=48000, block_size=1024)
    engine.update_layers(ffb_l=0.5, ffb_r=0.5)

    outdata = np.zeros((1024, 4), dtype=np.float32)
    mock_status = MagicMock()
    mock_status.output_underflow = True

    assert hasattr(engine, "needs_recovery"), "HapticAudioEngine must have needs_recovery attribute"
    assert hasattr(engine, "underflow_count"), "HapticAudioEngine must track underflow_count"
    assert engine.needs_recovery is False

    # Simulate 5 consecutive underflow callbacks
    for _ in range(5):
        engine._audio_callback(outdata, 1024, None, mock_status)

    assert engine.underflow_count >= 5
    assert engine.needs_recovery is True


def test_abs_waveform_has_zero_dc_offset():
    """
    Verify that ABS / lockup pulse waveform has zero DC bias (|mean| < 0.05).
    Asymmetric pulses (+0.85 / -0.15) inject continuous DC into voice coils,
    triggering hardware/OS limiter pumping and distortion.
    """
    engine = HapticAudioEngine(sample_rate=48000, block_size=1024)
    engine.update_layers(lockup_l=1.0, lockup_r=1.0)

    outdata = np.zeros((1024, 4), dtype=np.float32)
    mock_status = MagicMock()
    mock_status.output_underflow = False

    # Generate audio over several periods of 26 Hz ABS
    total_samples = 48000 // 26 * 10  # 10 full cycles
    collected_l = []
    
    # Process in block chunks
    frames = 1024
    for _ in range((total_samples // frames) + 2):
        engine._audio_callback(outdata, frames, None, mock_status)
        collected_l.extend(outdata[:, 2].tolist())

    abs_signal = np.array(collected_l[:total_samples])
    dc_offset = float(np.mean(abs_signal))
    assert abs(dc_offset) < 0.05, f"ABS pulse has excessive DC offset: {dc_offset:.4f}, must be < 0.05"


def test_preallocated_buffers_used_in_callback():
    """
    Verify that HapticAudioEngine preallocates synthesis buffers to avoid
    continuous memory allocation inside the high-frequency PortAudio callback loop.
    """
    engine = HapticAudioEngine(sample_rate=48000, block_size=1024)
    assert hasattr(engine, "_preallocated"), "HapticAudioEngine must maintain pre-allocated buffer structures"
    assert "t" in engine._preallocated, "Time vector 't' must be pre-allocated"
    assert len(engine._preallocated["t"]) >= engine.block_size


def test_recover_stream_resets_underflow_state():
    """
    Verify that recover_stream restarts the stream cleanly and resets recovery flags.
    """
    engine = HapticAudioEngine(sample_rate=48000, block_size=1024)
    engine.needs_recovery = True
    engine.underflow_count = 10

    with patch.object(engine, "stop") as mock_stop, patch.object(engine, "start", return_value=True) as mock_start:
        res = engine.recover_stream()
        assert res is True
        mock_stop.assert_called_once()
        mock_start.assert_called_once()
        assert engine.needs_recovery is False
        assert engine.underflow_count == 0


def test_controller_disconnect_triggers_audio_reset_hook():
    """
    Verify that DualSenseController allows registering an on_disconnect callback
    or resets audio engine so that unplugging USB resets PortAudio stream.
    """
    from DualSenseACBridge.controller.dualsense import DualSenseController

    ctrl = DualSenseController()
    hook_called = []

    def on_disconnect_hook():
        hook_called.append(True)

    ctrl.on_disconnect = on_disconnect_hook
    ctrl.disconnect(reset=False)

    assert len(hook_called) > 0, "DualSenseController.disconnect() must invoke on_disconnect hook if registered"
