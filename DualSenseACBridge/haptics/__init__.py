"""
Spatial Haptic Feedback and Telemetry Math Package for DualSense AC Bridge.
"""

from .telemetry_math import HapticTelemetryProcessor, HapticTelemetryState, compute_slip_ratios
from .audio_engine import HapticAudioEngine

__all__ = [
    "HapticTelemetryProcessor",
    "HapticTelemetryState",
    "HapticAudioEngine",
    "compute_slip_ratios",
]
