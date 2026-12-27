"""
Unified Telemetry Math Processor for Assetto Corsa Spatial Haptics.
Computes spatial haptic feedback (Left & Right separation) for:
- Kerb / Road Texture (Suspension velocity High-Pass filter)
- Wheel Lockup / ABS (Pulsating vibration per side)
- Oversteer / Drift (Low-frequency chassis slide rumble)
- Gear Shift Impulse (Short spike on gear change)

Written with cross-compatibility in mind (Python 3.3+ inside AC and Python 3.12+ in Bridge).
"""

import math
import time


def _clamp(val, min_val, max_val):
    if val < min_val:
        return min_val
    if val > max_val:
        return max_val
    return val


def _smoothstep(edge0, edge1, x):
    """Hermite smoothstep: smooth ramp from 0 to 1 between edge0 and edge1."""
    if x <= edge0:
        return 0.0
    if x >= edge1:
        return 1.0
    t = (x - edge0) / (edge1 - edge0)
    return t * t * (3.0 - 2.0 * t)


def _finite(val):
    """float(val), raising ValueError for NaN / infinity."""
    val = float(val)
    if math.isnan(val) or math.isinf(val):
        raise ValueError("non-finite telemetry value")
    return val


DEFAULT_TYRE_RADIUS = 0.33  # metres
MIN_SLIP_SPEED = 5.0 / 3.6  # m/s


def _tyre_radius(tyre_radii, index):
    try:
        radius = _finite(tyre_radii[index])
    except (TypeError, ValueError, IndexError, KeyError, OverflowError):
        return DEFAULT_TYRE_RADIUS
    return radius if 0.1 <= radius <= 1.0 else DEFAULT_TYRE_RADIUS


def compute_slip_ratios(physics_obj, tyre_radii=None):
    """
    Signed longitudinal slip per wheel (FL, FR, RL, RR): (omega * r - v) / v.

    Negative = locking (-1.0 is a fully locked wheel), positive = spinning.
    Returns None below 5 km/h or when the telemetry is unusable.
    """
    try:
        omegas = [_finite(w) for w in list(physics_obj.wheelAngularSpeed)[:4]]
        if len(omegas) < 4:
            return None
        velocity = [_finite(c) for c in list(getattr(physics_obj, "localVelocity", None) or [])[:3]]
        if len(velocity) == 3 and any(velocity):
            speed = abs(velocity[2])
        else:
            speed = abs(_finite(getattr(physics_obj, "speedKmh", 0.0))) / 3.6
        brake = _finite(getattr(physics_obj, "brake", 0.0))
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None

    if speed < MIN_SLIP_SPEED:
        return None
    # Four exact zeros without braking mean the field is not populated, not four locked wheels
    if not any(omegas) and brake <= 0.05:
        return None
    # abs(): in reverse both the wheels and the car move backwards
    return [(abs(omegas[i]) * _tyre_radius(tyre_radii, i) - speed) / speed for i in range(4)]


class HapticTelemetryState(object):
    """Encapsulates computed spatial haptic outputs for audio synthesis & HID rumble."""

    def __init__(
        self,
        left_amp=0.0,
        right_amp=0.0,
        left_freq=130.0,
        right_freq=130.0,
        kerb_l=0.0,
        kerb_r=0.0,
        lockup_l=0.0,
        lockup_r=0.0,
        drift=0.0,
        gear_shift=0.0,
        ffb_l=0.0,
        ffb_r=0.0,
        ffb_rack=0.0,
        slip_ratios=None,
    ):
        self.left_amp = float(_clamp(left_amp, 0.0, 1.0))
        self.right_amp = float(_clamp(right_amp, 0.0, 1.0))
        self.left_freq = float(left_freq)
        self.right_freq = float(right_freq)

        # Detailed breakdown for GUI visualization
        self.kerb_l = float(kerb_l)
        self.kerb_r = float(kerb_r)
        self.lockup_l = float(lockup_l)
        self.lockup_r = float(lockup_r)
        self.drift = float(drift)
        self.gear_shift = float(gear_shift)
        self.ffb_l = float(ffb_l)
        self.ffb_r = float(ffb_r)
        self.ffb_rack = float(ffb_rack)
        self.slip_ratios = list(slip_ratios) if slip_ratios else [0.0, 0.0, 0.0, 0.0]

        # Legacy aliases for receiver.py compatibility
        self.abs_l = self.lockup_l
        self.abs_r = self.lockup_r

    def audio_layers(self, master_gain):
        """Arguments for HapticAudioEngine.update_layers, scaled by master_gain and clamped to [0, 1]."""
        try:
            gain = max(0.0, _finite(master_gain))
        except (TypeError, ValueError, OverflowError):
            gain = 0.0
        return {
            "kerb_l": _clamp(self.kerb_l * gain, 0.0, 1.0),
            "kerb_r": _clamp(self.kerb_r * gain, 0.0, 1.0),
            "drift": _clamp(self.drift * gain, 0.0, 1.0),
            "gear_shift": _clamp(self.gear_shift * gain, 0.0, 1.0),
            "lockup_l": _clamp(self.lockup_l * gain, 0.0, 1.0),
            "lockup_r": _clamp(self.lockup_r * gain, 0.0, 1.0),
            "ffb_l": _clamp(self.ffb_l * gain, 0.0, 1.0),
            "ffb_r": _clamp(self.ffb_r * gain, 0.0, 1.0),
        }

    def to_dict(self):
        return {
            "left_amp": self.left_amp,
            "right_amp": self.right_amp,
            "left_freq": self.left_freq,
            "right_freq": self.right_freq,
            "kerb_l": self.kerb_l,
            "kerb_r": self.kerb_r,
            "lockup_l": self.lockup_l,
            "lockup_r": self.lockup_r,
            "drift": self.drift,
            "gear_shift": self.gear_shift,
            "ffb_l": self.ffb_l,
            "ffb_r": self.ffb_r,
            "ffb_rack": self.ffb_rack,
        }


class HapticTelemetryProcessor(object):
    """
    Stateful processor converting Assetto Corsa physics telemetry
    into precise, balanced, spatial tactile feedback signals.

    Effects:
    1. Kerb — suspension travel derivative (delta velocity) → high-freq bursts
    2. Lockup — wheel slip under braking → pulsating vibration
    3. Drift — body slip angle from velocity vector → deep rumble
    4. Gear Shift — one-shot impulse on gear change
    5. Force Feedback (FFB) — dynamic rack load & transient road kicks (DirectInput)
    """

    def __init__(self):
        # Tunable gain factors (0.0 = off, 1.0 = default, 2.0 = double)
        self.master_gain = 1.0
        self.kerb_gain = 1.0      # Kerb rumble strips
        self.lockup_gain = 1.0    # Wheel lockup / ABS
        self.drift_gain = 0.85    # Oversteer / body slip
        self.gearshift_gain = 0.8 # Gear shift impulse
        self.ffb_gain = 1.0       # Direct Force Feedback gain

        # Physical Thresholds
        # Kerb: suspension velocity thresholds (m/s)
        # Flat road in AC produces ~0.02-0.08 m/s noise; kerbs produce 0.15+ m/s
        self.kerb_threshold_low = 0.06   # Triggers even on shallow / low-profile kerbs
        self.kerb_threshold_high = 0.35  # Suspension velocity threshold for peak kerb intensity

        # Lockup: wheel slip ratio thresholds (negative = locked wheel)
        self.lockup_slip_threshold = -0.12   # Start sensing lockup
        self.lockup_slip_max = -0.50         # Full lockup intensity

        # Drift: body slip angle thresholds (radians)
        self.drift_threshold_rad = 0.18   # ~10 deg threshold
        self.drift_max_rad = 0.52         # ~30 deg maximum intensity

        # Gear shift impulse duration (seconds)
        self.gearshift_impulse_duration = 0.06  # 60ms pulse

        self.reset()

    def reset(self):
        """Resets state histories and zero-reference timestamps."""
        self.last_time = None
        self.prev_gear = None  # None = unknown; AC uses 0=R, 1=N, 2=1st
        self._clear_motion_history()
        self.last_state = HapticTelemetryState()

    def _clear_motion_history(self):
        """Forgets derivative inputs so the next frame cannot produce a false spike."""
        self.prev_suspension_travel = None  # FL, FR, RL, RR
        self.prev_suspension_vel = [0.0, 0.0, 0.0, 0.0]
        self.prev_final_ff = None
        self.gearshift_timer = 0.0  # Countdown for gear shift impulse

    def process(self, physics_obj, delta_t=None, in_kerb_l=0.0, in_kerb_r=0.0, tyre_radii=None):
        """
        Processes a single Assetto Corsa physics telemetry frame.

        Args:
            physics_obj: AC physics shared memory ctypes struct
            delta_t: Frame delta time in seconds (calculated if None)
            in_kerb_l: External left kerb / rumble input [0.0, 1.0]
            in_kerb_r: External right kerb / rumble input [0.0, 1.0]
            tyre_radii: Tyre radii in metres (FL, FR, RL, RR), 0.33 when unknown

        Returns:
            HapticTelemetryState with synthesized channel amplitudes and target frequencies.
        """
        now = time.perf_counter()
        if delta_t is None:
            if self.last_time is None:
                dt = 0.016
            else:
                dt = now - self.last_time
        else:
            dt = delta_t

        if math.isnan(dt):
            dt = 0.016
        is_gap = dt > 0.1
        dt = _clamp(dt, 0.001, 0.1)
        self.last_time = now

        if physics_obj is None:
            self._clear_motion_history()
            self.last_state = HapticTelemetryState()
            return self.last_state

        try:
            speed_kmh = _finite(getattr(physics_obj, "speedKmh", 0.0))
            brake = _finite(getattr(physics_obj, "brake", 0.0))
            gear = int(getattr(physics_obj, "gear", 0))
            final_ff = _finite(getattr(physics_obj, "finalFF", 0.0))

            raw_travel = [_finite(v) for v in getattr(physics_obj, "suspensionTravel", [0.0, 0.0, 0.0, 0.0])]
            raw_slips = [_finite(v) for v in getattr(physics_obj, "wheelSlip", [0.0, 0.0, 0.0, 0.0])]
            # Prefer localVelocity for drift, fallback to velocity
            raw_vel = [_finite(v) for v in getattr(physics_obj, "localVelocity", getattr(physics_obj, "velocity", [0.0, 0.0, 0.0]))]
        except Exception:
            self._clear_motion_history()
            self.last_state = HapticTelemetryState()
            return self.last_state

        if len(raw_travel) < 4:
            raw_travel = [0.0, 0.0, 0.0, 0.0]
        if len(raw_slips) < 4:
            raw_slips = [0.0, 0.0, 0.0, 0.0]
        if len(raw_vel) < 3:
            raw_vel = [0.0, 0.0, 0.0]

        # Zero vibration when vehicle is stationary
        if speed_kmh < 3.0:
            self._clear_motion_history()
            self.prev_gear = gear
            self.last_state = HapticTelemetryState()
            return self.last_state

        # Differences across a gap would turn into a false kerb or steering jolt
        if is_gap:
            self._clear_motion_history()
        if self.prev_suspension_travel is None:
            self.prev_suspension_travel = list(raw_travel)
        if self.prev_final_ff is None:
            self.prev_final_ff = final_ff

        # 1. Kerb / Rumble Strips (suspension velocity derivative)
        susp_vel = [0.0, 0.0, 0.0, 0.0]
        for i in range(4):
            susp_vel[i] = (raw_travel[i] - self.prev_suspension_travel[i]) / dt
        self.prev_suspension_travel = list(raw_travel)

        # EMA filter (alpha=0.70) preserves sharp impact transients without high-frequency derivative noise
        for i in range(4):
            susp_vel[i] = susp_vel[i] * 0.70 + self.prev_suspension_vel[i] * 0.30
        self.prev_suspension_vel = list(susp_vel)

        # Separate left and right suspension shocks: Left = max(FL, RL), Right = max(FR, RR)
        left_susp_shock = max(abs(susp_vel[0]), abs(susp_vel[2]))
        right_susp_shock = max(abs(susp_vel[1]), abs(susp_vel[3]))

        kerb_l = max(_smoothstep(self.kerb_threshold_low, self.kerb_threshold_high, left_susp_shock) * self.kerb_gain, float(in_kerb_l) * self.kerb_gain)
        kerb_r = max(_smoothstep(self.kerb_threshold_low, self.kerb_threshold_high, right_susp_shock) * self.kerb_gain, float(in_kerb_r) * self.kerb_gain)

        # 2. Wheel Lockup / ABS (pulsating vibration under heavy braking)
        lockup_l = 0.0
        lockup_r = 0.0

        slip_ratios = compute_slip_ratios(physics_obj, tyre_radii)

        if brake > 0.05 and speed_kmh > 5.0:
            # The sign of AC's wheelSlip is undocumented: only a negative value is taken as lockup
            slips = [min(raw_slips[i], slip_ratios[i] if slip_ratios else 0.0, 0.0) for i in range(4)]

            # Per-side lockup: FL+RL (left), FR+RR (right)
            lockup_l = self._lockup_severity(min(slips[0], slips[2])) * self.lockup_gain
            lockup_r = self._lockup_severity(min(slips[1], slips[3])) * self.lockup_gain

        # 3. Drift / Oversteer (body slip angle beta from velocity vector)
        drift_amp = 0.0
        drift_l = 0.0
        drift_r = 0.0

        # In AC: velocity[0] = lateral (X), velocity[2] = longitudinal (Z)
        vx = raw_vel[0]
        vz = raw_vel[2]

        if abs(vz) > 3.0:  # Only compute when moving meaningfully forward
            beta = abs(math.atan2(vx, abs(vz)))
            if beta > self.drift_threshold_rad:
                drift_amp = _smoothstep(
                    self.drift_threshold_rad,
                    self.drift_max_rad,
                    beta
                ) * self.drift_gain

                # Spatial: drift direction
                if vx > 0.0:
                    drift_l = drift_amp * 1.0
                    drift_r = drift_amp * 0.35
                else:
                    drift_r = drift_amp * 1.0
                    drift_l = drift_amp * 0.35

        # 4. Gear Shift Impulse (transient decay on gear change)
        gear_shift_amp = 0.0

        if self.prev_gear is not None and gear != self.prev_gear:
            self.gearshift_timer = self.gearshift_impulse_duration
        self.prev_gear = gear

        if self.gearshift_timer > 0.0:
            gear_shift_amp = (self.gearshift_timer / self.gearshift_impulse_duration) * self.gearshift_gain
            self.gearshift_timer -= dt
            if self.gearshift_timer < 0.0:
                self.gearshift_timer = 0.0

        # 5. Direct Force Feedback (Rack Torque & Transient High-Pass)
        # Prevents constant 24/7 drone while providing physical steering resistance and road jolt transients
        ffb_l = 0.0
        ffb_r = 0.0
        ffb_rack = 0.0

        if abs(final_ff) > 0.001:
            d_ffb = (final_ff - self.prev_final_ff) / dt
            self.prev_final_ff = final_ff

            rack_load = abs(final_ff)
            # Deadzone at center (< 0.03) so car is completely quiet on straight lines
            if rack_load > 0.03:
                ffb_rack = _smoothstep(0.03, 1.0, rack_load) * 0.40 * self.ffb_gain

            # High-pass filter for sharp road jolts / kerb impact impulses from rack
            transient_impact = _smoothstep(0.4, 3.5, abs(d_ffb)) * 0.55 * self.ffb_gain

            # Spatial separation: outside hand feels more steering rack resistance
            if final_ff > 0.0:
                ffb_l = (ffb_rack * 0.35 + transient_impact)
                ffb_r = (ffb_rack * 0.90 + transient_impact)
            else:
                ffb_l = (ffb_rack * 0.90 + transient_impact)
                ffb_r = (ffb_rack * 0.35 + transient_impact)

            # If rack experienced high transient shock, sharpen kerb/road transients
            if transient_impact > 0.15:
                kerb_l = max(kerb_l, transient_impact * 0.6)
                kerb_r = max(kerb_r, transient_impact * 0.6)
        else:
            self.prev_final_ff = 0.0

        # Channel summation (weighted mix across all active telemetry layers)
        total_left = _clamp(
            kerb_l * 0.90 +
            lockup_l * 0.85 +
            drift_l * 0.65 +
            gear_shift_amp * 1.0 +
            ffb_l * 0.50,
            0.0, 1.0
        ) * self.master_gain

        total_right = _clamp(
            kerb_r * 0.90 +
            lockup_r * 0.85 +
            drift_r * 0.65 +
            gear_shift_amp * 1.0 +
            ffb_r * 0.50,
            0.0, 1.0
        ) * self.master_gain

        # Dominant frequency estimation per channel (Kerb > Lockup > Drift > FFB)
        freq_l = 135.0
        freq_r = 135.0

        if kerb_l > 0.15:
            freq_l = 180.0  # Sharp kerb texture
        elif lockup_l > 0.15:
            freq_l = 145.0  # ABS pulse feel
        elif drift_l > 0.15:
            freq_l = 85.0   # Deep chassis rumble
        elif ffb_l > 0.15:
            freq_l = 42.0   # Steering rack sub-bass weight

        if kerb_r > 0.15:
            freq_r = 180.0
        elif lockup_r > 0.15:
            freq_r = 145.0
        elif drift_r > 0.15:
            freq_r = 85.0
        elif ffb_r > 0.15:
            freq_r = 42.0

        self.last_state = HapticTelemetryState(
            left_amp=total_left,
            right_amp=total_right,
            left_freq=freq_l,
            right_freq=freq_r,
            kerb_l=kerb_l,
            kerb_r=kerb_r,
            lockup_l=lockup_l,
            lockup_r=lockup_r,
            drift=drift_amp,
            gear_shift=gear_shift_amp,
            ffb_l=ffb_l,
            ffb_r=ffb_r,
            ffb_rack=ffb_rack,
            slip_ratios=slip_ratios,
        )
        return self.last_state

    def _lockup_severity(self, slip):
        return _smoothstep(abs(self.lockup_slip_threshold), abs(self.lockup_slip_max), -slip)
