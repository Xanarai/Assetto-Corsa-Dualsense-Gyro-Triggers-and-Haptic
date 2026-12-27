"""Regression tests for slip ratios, lockup, master gain, gear impulse and history handling."""

import math
from types import SimpleNamespace

import pytest

from DualSenseACBridge.haptics import telemetry_math
from DualSenseACBridge.haptics.telemetry_math import HapticTelemetryProcessor, HapticTelemetryState

DT = 0.016


def phys(**overrides):
    """A car rolling straight at 72 km/h (20 m/s) on 0.33 m tyres without slip."""
    values = dict(
        speedKmh=72.0,
        brake=0.0,
        gear=3,
        finalFF=0.0,
        abs=0.0,
        suspensionTravel=[0.05] * 4,
        wheelSlip=[0.0] * 4,
        wheelAngularSpeed=[60.606] * 4,
        localVelocity=[0.0, 0.0, 20.0],
        velocity=[0.0, 0.0, 20.0],
    )
    values.update(overrides)
    return SimpleNamespace(**values)


# --- compute_slip_ratios ---------------------------------------------------------------------

def test_slip_ratio_known_values():
    # 0.5 m tyres at 20 m/s: 40 rad/s rolls freely, 20 is half speed, 60 is 50% overspeed, 0 is locked.
    p = phys(brake=0.5, wheelAngularSpeed=[40.0, 20.0, 60.0, 0.0])
    assert telemetry_math.compute_slip_ratios(p, [0.5] * 4) == pytest.approx([0.0, -0.5, 0.5, -1.0])


def test_slip_ratio_reverse_travel_is_symmetric():
    p = phys(localVelocity=[0.0, 0.0, -20.0], wheelAngularSpeed=[-40.0] * 4)
    assert telemetry_math.compute_slip_ratios(p, [0.5] * 4) == pytest.approx([0.0] * 4)


@pytest.mark.parametrize("radii", [None, [], [0.0, -1.0, float("nan"), None], [float("inf")] * 4, "x"])
def test_slip_ratio_invalid_radius_uses_default(radii):
    p = phys(wheelAngularSpeed=[30.0] * 4)  # 30 * 0.33 = 9.9 m/s of 20 m/s
    assert telemetry_math.compute_slip_ratios(p, radii) == pytest.approx([-0.505] * 4)


def test_slip_ratio_falls_back_to_speedometer():
    p = phys(speedKmh=36.0, wheelAngularSpeed=[10.0] * 4)
    del p.localVelocity
    assert telemetry_math.compute_slip_ratios(p, [0.5] * 4) == pytest.approx([-0.5] * 4)


@pytest.mark.parametrize("bad", [
    dict(localVelocity=[0.0, 0.0, 1.3], speedKmh=4.7),
    dict(wheelAngularSpeed=[]),
    dict(wheelAngularSpeed=[float("nan")] * 4),
    dict(wheelAngularSpeed=None),
    dict(wheelAngularSpeed=[0.0] * 4),
])
def test_slip_ratio_unusable_data(bad):
    p = phys(**bad)
    assert telemetry_math.compute_slip_ratios(p) is None
    assert HapticTelemetryProcessor().process(p, delta_t=DT).slip_ratios == [0.0] * 4


def test_all_wheels_zero_counts_as_locked_only_when_braking():
    p = phys(brake=0.8, wheelAngularSpeed=[0.0] * 4)
    assert telemetry_math.compute_slip_ratios(p) == pytest.approx([-1.0] * 4)


def test_slip_ratio_none_physics():
    assert telemetry_math.compute_slip_ratios(None) is None


# --- lockup ----------------------------------------------------------------------------------

def test_lockup_from_wheel_speed_is_per_side():
    p = phys(brake=0.8, wheelAngularSpeed=[0.0, 60.606, 60.606, 60.606], wheelSlip=[3.0, 0.1, 0.1, 0.1])
    st = HapticTelemetryProcessor().process(p, delta_t=DT)
    assert st.lockup_l == pytest.approx(1.0)
    assert st.lockup_r == 0.0
    assert st.slip_ratios[0] == pytest.approx(-1.0)


def test_lockup_uses_supplied_tyre_radii():
    p = phys(brake=0.8, wheelAngularSpeed=[40.0] * 4)
    assert HapticTelemetryProcessor().process(p, delta_t=DT, tyre_radii=[0.5] * 4).lockup_l == 0.0
    assert HapticTelemetryProcessor().process(p, delta_t=DT, tyre_radii=[0.25] * 4).lockup_l == pytest.approx(1.0)


def test_positive_wheel_slip_is_never_lockup():
    p = phys(brake=0.8, wheelSlip=[5.0] * 4)
    st = HapticTelemetryProcessor().process(p, delta_t=DT)
    assert (st.lockup_l, st.lockup_r) == (0.0, 0.0)


def test_negative_wheel_slip_still_honoured():
    p = phys(brake=0.8, wheelSlip=[0.0, -0.6, 0.0, 0.0])
    st = HapticTelemetryProcessor().process(p, delta_t=DT)
    assert st.lockup_l == 0.0
    assert st.lockup_r == pytest.approx(1.0)


def test_lockup_requires_brake():
    p = phys(brake=0.0, wheelAngularSpeed=[0.0, 0.0, 60.0, 60.0], wheelSlip=[-1.0] * 4)
    st = HapticTelemetryProcessor().process(p, delta_t=DT)
    assert (st.lockup_l, st.lockup_r) == (0.0, 0.0)


def test_configured_abs_level_does_not_lower_threshold():
    # 10% slip is below the 12% threshold whatever the ABS setting says.
    p = phys(brake=0.8, abs=0.5, wheelAngularSpeed=[36.0] * 4)
    assert HapticTelemetryProcessor().process(p, delta_t=DT, tyre_radii=[0.5] * 4).lockup_l == 0.0


# --- master gain -----------------------------------------------------------------------------

LAYERS = dict(kerb_l=0.8, kerb_r=0.6, drift=0.4, gear_shift=1.0, lockup_l=0.2, lockup_r=2.0, ffb_l=0.1, ffb_r=0.0)


def test_audio_layers_scaled_and_clamped():
    state = HapticTelemetryState(**LAYERS)
    assert state.audio_layers(1.0) == pytest.approx(dict(LAYERS, lockup_r=1.0))
    assert state.audio_layers(0.5) == pytest.approx(
        dict(kerb_l=0.4, kerb_r=0.3, drift=0.2, gear_shift=0.5, lockup_l=0.1, lockup_r=1.0, ffb_l=0.05, ffb_r=0.0)
    )


@pytest.mark.parametrize("gain", [0.0, -1.0, float("nan"), float("inf")])
def test_audio_layers_silent_for_zero_or_invalid_gain(gain):
    assert set(HapticTelemetryState(**LAYERS).audio_layers(gain).values()) == {0.0}


def test_state_layers_are_not_scaled_by_master_gain():
    proc = HapticTelemetryProcessor()
    proc.master_gain = 0.0
    st = proc.process(phys(brake=0.8, wheelAngularSpeed=[0.0] * 4), delta_t=DT)
    assert st.lockup_l == pytest.approx(1.0)
    assert st.left_amp == 0.0


# --- gear shift ------------------------------------------------------------------------------

@pytest.mark.parametrize("before, after", [(0, 1), (1, 0), (0, 2), (2, 0), (3, 4)])
def test_gear_change_gives_impulse(before, after):
    proc = HapticTelemetryProcessor()
    assert proc.process(phys(gear=before), delta_t=DT).gear_shift == 0.0
    assert proc.process(phys(gear=after), delta_t=DT).gear_shift > 0.0


def test_first_frame_after_reset_has_no_gear_impulse():
    proc = HapticTelemetryProcessor()
    proc.process(phys(gear=2), delta_t=DT)
    proc.reset()
    assert proc.process(phys(gear=4), delta_t=DT).gear_shift == 0.0


# --- histories -------------------------------------------------------------------------------

def test_suspension_velocity_uses_measured_delta():
    def kerb(dt):
        proc = HapticTelemetryProcessor()
        proc.process(phys(), delta_t=dt)
        return proc.process(phys(suspensionTravel=[0.054] * 4), delta_t=dt).kerb_l

    # 4 mm in 8 ms = 0.5 m/s, x0.7 filter = 0.35 (full scale); in 80 ms = 0.05 m/s (road noise).
    assert kerb(0.008) == pytest.approx(1.0)
    assert kerb(0.080) == 0.0


def test_gap_does_not_create_kerb_or_ffb_spike():
    proc = HapticTelemetryProcessor()
    proc.process(phys(finalFF=0.1), delta_t=DT)
    st = proc.process(phys(suspensionTravel=[0.15] * 4, finalFF=0.9), delta_t=2.0)
    assert (st.kerb_l, st.kerb_r) == (0.0, 0.0)
    st = proc.process(phys(suspensionTravel=[0.15] * 4, finalFF=0.9), delta_t=DT)
    assert (st.kerb_l, st.kerb_r) == (0.0, 0.0)


@pytest.mark.parametrize("interrupt", ["stationary", "reset", "no_physics"])
def test_history_does_not_leak_across_interruption(interrupt):
    proc = HapticTelemetryProcessor()
    proc.process(phys(), delta_t=DT)
    assert proc.process(phys(suspensionTravel=[0.12] * 4, finalFF=-0.9), delta_t=DT).kerb_l > 0.5
    if interrupt == "stationary":
        proc.process(phys(speedKmh=0.0, suspensionTravel=[0.12] * 4, finalFF=-0.9), delta_t=DT)
    elif interrupt == "reset":
        proc.reset()
    else:
        proc.process(None, delta_t=DT)
    st = proc.process(phys(suspensionTravel=[0.12] * 4, finalFF=0.5), delta_t=DT)
    assert (st.kerb_l, st.kerb_r) == (0.0, 0.0)


def test_non_finite_frame_is_silent_and_does_not_poison_later_frames():
    nan = float("nan")
    proc = HapticTelemetryProcessor()
    proc.process(phys(), delta_t=DT)
    st = proc.process(phys(suspensionTravel=[nan] * 4, finalFF=nan), delta_t=DT)
    assert st.left_amp == 0.0
    st = proc.process(phys(finalFF=0.5), delta_t=DT)
    assert all(math.isfinite(v) for v in st.to_dict().values())
    assert st.kerb_l == 0.0
