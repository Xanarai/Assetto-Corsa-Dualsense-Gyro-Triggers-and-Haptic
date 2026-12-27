"""Steering physics: missed motion recovery, big-angle holds, centre offset and axis selection."""

import math

import pytest

from DualSenseACBridge.controller import gyro_processor
from DualSenseACBridge.controller.gyro_processor import GyroProcessor

G = 8192
DPS = 16.384
DT = 0.004


class Rig:
    """Feeds a simulated pad with a deterministic clock."""

    def __init__(self, monkeypatch, axis="y"):
        self.now = 50.0
        monkeypatch.setattr(gyro_processor.time, "perf_counter", lambda: self.now)
        self.gyro = GyroProcessor()
        self.gyro.enabled = True
        self.gyro.gyro_axis = axis
        self.gyro.max_steer_angle = 100.0
        self.gyro.deadzone = 0.0
        self.gyro.gamma = 1.0
        self.gyro.enable_speed_sensitivity = False
        self.axis = axis
        self.angle = 0.0

    def frame(self, rate=0.0, click=False, accel=None):
        self.now += DT
        self.angle += rate * DT
        rad = math.radians(self.angle)
        reg = -int(round(rate * DPS))
        if self.axis == "x":
            acc, gyr = (0, G * math.cos(rad), G * math.sin(rad)), (reg, 0, 0)
        elif self.axis == "z":
            acc, gyr = (0, G, 0), (0, 0, reg)
        else:
            acc, gyr = (-G * math.sin(rad), 0, G * math.cos(rad)), (0, reg, 0)
        acc = [int(round(v)) for v in (accel or acc)]
        return self.gyro.process_imu(*acc, *gyr, touchpad_clicked=click)

    def turn_to(self, target, rate=180.0):
        steps = int(round(abs(target - self.angle) / rate / DT))
        for _ in range(steps):
            self.frame(math.copysign(rate, target - self.angle))

    def hold(self, seconds, **kw):
        for _ in range(int(seconds / DT)):
            out = self.frame(**kw)
        return out


@pytest.mark.parametrize("seen, real", [(85, 0), (-85, 0), (85, 30), (100, 0), (-120, 0), (100, 50), (70, 0)])
def test_missed_motion_recovers_within_a_second(monkeypatch, seen, real):
    rig = Rig(monkeypatch)
    rig.hold(0.1)
    rig.turn_to(seen)
    rig.hold(0.1)
    rig.angle = real  # rotation lost during a stall
    rig.hold(1.0)
    assert rig.gyro.filtered_angle == pytest.approx(real, abs=3)


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("angle", [60, 85, 90, 100, 120, 150])
def test_genuine_hold_stays(monkeypatch, sign, angle):
    rig = Rig(monkeypatch)
    rig.hold(0.1)
    rig.turn_to(sign * angle)
    rig.hold(5.0)
    assert rig.gyro.filtered_angle == pytest.approx(sign * angle, abs=4)
    rig.turn_to(0)
    rig.hold(0.5)
    assert rig.gyro.filtered_angle == pytest.approx(0, abs=2)


def test_no_recovery_during_shock(monkeypatch):
    rig = Rig(monkeypatch)
    rig.hold(0.1)
    rig.turn_to(90)
    rig.hold(1.0, accel=(0, 0, 2 * G))
    assert rig.gyro.filtered_angle == pytest.approx(90, abs=4)


@pytest.mark.parametrize("centre", [20, -40, 95])
def test_touchpad_centre_persists(monkeypatch, centre):
    rig = Rig(monkeypatch)
    rig.hold(0.1)
    rig.turn_to(centre)
    rig.hold(0.5)
    rig.frame(click=True)
    out = rig.hold(3.0)
    assert out == pytest.approx(0, abs=0.03)
    assert rig.gyro.filtered_angle == pytest.approx(0, abs=3)
    rig.turn_to(centre + 30)
    assert rig.hold(0.3) == pytest.approx(0.30, abs=0.04)


def test_centre_crosses_ninety_physical_degrees(monkeypatch):
    rig = Rig(monkeypatch)
    rig.hold(0.1)
    rig.turn_to(50)
    rig.hold(0.5)
    rig.frame(click=True)
    rig.turn_to(120)
    assert rig.hold(3.0) == pytest.approx(0.70, abs=0.05)


def test_second_click_and_reset_move_centre(monkeypatch):
    rig = Rig(monkeypatch)
    rig.hold(0.1)
    rig.turn_to(30)
    rig.hold(0.5, click=True)
    rig.hold(0.1)
    rig.turn_to(0)
    rig.hold(0.5)
    assert rig.gyro.filtered_angle == pytest.approx(-30, abs=3)
    rig.frame(click=True)
    rig.hold(0.5)
    assert rig.gyro.filtered_angle == pytest.approx(0, abs=2)
    rig.turn_to(30)
    rig.gyro.reset()
    rig.hold(0.5)
    assert rig.gyro.filtered_angle == pytest.approx(30, abs=3)


def test_reenabling_drops_stale_state(monkeypatch):
    rig = Rig(monkeypatch)
    rig.hold(0.1)
    rig.turn_to(85)
    rig.gyro.enabled = False
    rig.angle = 0.0
    assert rig.hold(0.1) == 0.0
    rig.gyro.enabled = True
    rig.frame()
    assert rig.gyro.filtered_angle == pytest.approx(0, abs=1)


def test_pitch_axis_uses_pitch_gravity(monkeypatch):
    rig = Rig(monkeypatch, axis="x")
    rig.hold(0.1)
    rig.turn_to(40)
    assert rig.gyro.filtered_angle == pytest.approx(40, abs=3)
    rig.hold(3.0)
    assert rig.gyro.filtered_angle == pytest.approx(40, abs=1)
    rig.turn_to(-40)
    rig.hold(3.0)
    assert rig.gyro.filtered_angle == pytest.approx(-40, abs=1)


def test_pitch_axis_ignores_roll(monkeypatch):
    rig = Rig(monkeypatch, axis="x")
    s = G * math.sin(math.radians(45))
    rig.hold(1.0, accel=(s, s, 0))
    assert rig.gyro.filtered_angle == pytest.approx(0, abs=0.5)


def test_yaw_axis_integrates_then_decays(monkeypatch):
    rig = Rig(monkeypatch, axis="z")
    rig.hold(0.1)
    rig.turn_to(40)
    assert rig.gyro.filtered_angle == pytest.approx(40, abs=4)
    rig.hold(0.5)
    assert rig.gyro.filtered_angle > 30
    rig.hold(30.0)
    assert rig.gyro.filtered_angle == pytest.approx(0, abs=1)


def test_yaw_axis_ignores_accelerometer(monkeypatch):
    rig = Rig(monkeypatch, axis="z")
    s = G * math.sin(math.radians(45))
    rig.hold(1.0, accel=(s, s, 0))
    assert rig.gyro.filtered_angle == 0


@pytest.mark.parametrize("scale", [0, -5.0, float("nan")])
def test_bad_gyro_scale_falls_back(monkeypatch, scale):
    rig = Rig(monkeypatch)
    rig.gyro.gyro_scale = scale
    rig.hold(0.1)
    rig.turn_to(50)
    assert rig.gyro.filtered_angle == pytest.approx(50, abs=4)
