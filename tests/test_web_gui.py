"""Behaviour of the web GUI backend: START/STOP, live settings, diagnostics and shutdown."""

import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from DualSenseACBridge.config import Config
from DualSenseACBridge.controller.dualsense import CONN_DISCONNECTED, CONN_USB
from DualSenseACBridge.ui import web_gui
from DualSenseACBridge.ui.web_gui import WebBridgeApp


class FakeEngine:
    def __init__(self):
        self.is_active = True
        self.updates = 0
        self.stops = 0

    def ensure_started(self, force_retry=False):
        return self.is_active

    def update_haptics(self, *args):
        self.updates += 1

    def stop_all(self):
        self.stops += 1


class FakeKeyboard:
    def __init__(self):
        self.updates = []

    def update_binds(self, binds):
        self.updates.append(binds)


class FakeController:
    def __init__(self, log):
        self.log = log
        self.conn_type = CONN_USB
        self.paused = False
        self.vigem_ok = True
        self.gyro = SimpleNamespace(enabled=True, set_centering_tau=lambda v: None)
        self.keyboard_emulator = FakeKeyboard()
        self.effects = False
        self.connects = 0

    def set_paused(self, value):
        self.paused = value

    def connect(self):
        self.connects += 1
        return True

    def touch_telemetry(self):
        pass

    def set_led(self, *args):
        self.effects = True

    set_left_trigger = set_right_trigger = set_led

    def set_rumble(self, *args):
        pass

    def reset_effects(self):
        self.effects = False

    def stop(self):
        self.log.append("controller")


class FakeReceiver:
    def __init__(self, log):
        self.log = log
        self.paused = False
        self.on_game_closed = None
        self.audio_engine = FakeEngine()
        self.haptic_processor = SimpleNamespace()
        self.enable_triggers = True
        self.enable_audio_haptics = True

    def stop(self):
        self.log.append("receiver")


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setattr(WebBridgeApp, "_setup_tray", lambda self: None)
    log = []
    config = Config(str(tmp_path / "gui_config.json"))
    bridge = WebBridgeApp(FakeController(log), FakeReceiver(log), config)
    bridge.log = log
    yield bridge
    bridge.stop_diagnostics()


def wait_until(condition, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.005)
    return condition()


def diagnostics_threads():
    return [th for th in threading.enumerate() if "_diagnostics_loop" in th.name]


# START / STOP

def test_saving_while_stopped_keeps_service_stopped(app):
    app.toggle_service()
    assert app.receiver.paused and app.controller.paused

    assert app.api.save_single_key("haptic_kerb_gain", 0.7) == {"success": True}

    assert app.is_active is False
    assert app.receiver.paused and app.controller.paused


def test_stop_and_start_leave_enable_flags_alone(app):
    app.api.save_single_key("enable_triggers", False)
    app.toggle_service()
    assert app.receiver.enable_audio_haptics is True
    app.toggle_service()
    assert app.receiver.enable_triggers is False
    assert not app.receiver.paused and not app.controller.paused


def test_status_check_does_not_start_audio_while_stopped(app):
    app.receiver.audio_engine.is_active = False
    app.receiver.audio_engine.ensure_started = mock.Mock(return_value=True)
    app.toggle_service()
    app.api.check_haptic_status()
    app.receiver.audio_engine.ensure_started.assert_not_called()


# Settings

def test_settings_are_applied_live(app):
    values = {
        "brake_wall_pos": 6, "brake_wall_force": 4, "throttle_spring_force": 5,
        "brake_gamma": 3.0, "throttle_gamma": 2.0, "gyro_scale": 20.0,
        "enable_player_leds": False,
    }
    assert app.api.save_config(values)["success"]
    r, c = app.receiver, app.controller
    assert (r.brake_wall_pos, r.brake_wall_force, r.throttle_spring_force) == (6, 4, 5)
    assert (c.brake_gamma, c.throttle_gamma, c.gyro.gyro_scale) == (3.0, 2.0, 20.0)
    assert r.enable_player_leds is False and c.enable_player_leds is False


def test_one_bad_value_does_not_block_the_rest(app):
    app.config.data["left_trigger_scale"] = "broken"
    app.config.data["haptic_ffb_gain"] = 0.3
    app.config.data["gyro_axis"] = "z"
    app.apply_live_config()
    assert app.receiver.haptic_processor.ffb_gain == 0.3
    assert app.controller.gyro.gyro_axis == "z"


def test_missing_gain_uses_shipped_default(app):
    del app.config.data["haptic_kerb_gain"]
    app.apply_live_config()
    assert app.receiver.haptic_processor.kerb_gain == 0.5


def test_invalid_config_is_rejected_as_a_whole(app):
    res = app.api.save_config({"haptic_kerb_gain": 0.9, "gyro_centering_tau": 99})
    assert res["success"] is False and res["error"]
    assert app.config.get("haptic_kerb_gain") == 0.5


def test_unknown_legacy_keys_are_ignored_on_save(app):
    res = app.api.save_config({"old_setting": 1, "haptic_kerb_gain": 0.9})
    assert res == {"success": True}
    assert app.config.get("haptic_kerb_gain") == 0.9
    assert "old_setting" not in app.config.data


def test_binds_are_reapplied_only_when_changed(app):
    updates = app.controller.keyboard_emulator.updates
    app.api.save_single_key("haptic_kerb_gain", 0.6)
    assert updates == []
    assert app.api.save_single_key("key_binds", {"cross": "q"})["success"]
    app.api.save_single_key("haptic_kerb_gain", 0.7)
    assert updates == [{"cross": "q"}]


def test_unusable_key_is_rejected_and_old_bind_kept(app):
    app.api.save_single_key("key_binds", {"cross": "q"})
    res = app.api.save_single_key("key_binds", {"cross": "no such key"})
    assert res["success"] is False and "no such key" in res["error"]
    assert app.config.get("key_binds") == {"cross": "q"}


def test_old_unusable_bind_does_not_block_other_changes(app):
    app.config.data["key_binds"] = {"circle": "no such key"}
    res = app.api.save_single_key("key_binds", {"circle": "no such key", "cross": "q"})
    assert res["success"] is True


# Diagnostics

def test_restarting_diagnostics_leaves_one_loop(app):
    before = len(diagnostics_threads())
    for _ in range(3):
        assert app.api.start_diagnostics("triggers")["status"] == "ok"
    assert len(diagnostics_threads()) - before == 1
    assert app.controller.effects
    app.api.stop_diagnostics()
    assert len(diagnostics_threads()) == before
    assert not app.controller.effects


def test_stopping_the_service_ends_diagnostics(app):
    app.api.start_diagnostics("triggers")
    app.toggle_service()
    updates = app.receiver.audio_engine.updates
    time.sleep(0.05)
    assert app.receiver.audio_engine.updates == updates
    assert app.api.get_diagnostics_data()["mode"] is None
    assert app.api.start_diagnostics("triggers")["status"] == "error"


def test_connect_only_when_disconnected(app):
    app.api.check_haptic_status()
    app.api.start_diagnostics("triggers")
    assert app.controller.connects == 0
    app.controller.conn_type = CONN_DISCONNECTED
    app.api.check_haptic_status()
    assert app.controller.connects == 1


# Shutdown

def test_quit_runs_once_and_stops_receiver_first(app, monkeypatch):
    exits = []
    monkeypatch.setattr(web_gui.os, "_exit", exits.append)
    app.api.start_diagnostics("triggers")
    callers = [threading.Thread(target=app.quit_app) for _ in range(4)]
    for th in callers:
        th.start()
    for th in callers:
        th.join(3)
    assert exits == [0]
    assert app.log == ["receiver", "controller"]
    assert app.diagnostics_mode is None


def test_failing_receiver_does_not_prevent_exit(app, monkeypatch):
    exits = []
    monkeypatch.setattr(web_gui.os, "_exit", exits.append)
    app.receiver.stop = mock.Mock(side_effect=RuntimeError("boom"))
    app.quit_app()
    assert exits == [0] and app.log == ["controller"]


def test_game_close_quits_from_another_thread(app, monkeypatch):
    callers = []
    monkeypatch.setattr(app, "quit_app", lambda: callers.append(threading.current_thread()))
    app.config.data["auto_exit_on_game_close"] = False
    app.receiver.on_game_closed()
    time.sleep(0.02)
    assert callers == []
    app.config.data["auto_exit_on_game_close"] = True
    app.receiver.on_game_closed()
    assert wait_until(lambda: callers)
    assert callers[0] is not threading.current_thread()


def test_vigembus_link_is_the_project_page(app, monkeypatch):
    import webbrowser

    opened = []
    monkeypatch.setattr(webbrowser, "open", opened.append)
    app.api.open_vigembus_download()
    assert opened == ["https://github.com/nefarius/ViGEmBus/releases/latest"]


# Haptic setup wizard

def run_wizard(app, monkeypatch, statuses, damaged=False):
    """Run the wizard against a mocked audio_setup; the last status repeats."""
    from DualSenseACBridge.haptics import audio_setup

    calls = []

    def fake(name, result):
        def call(*args):
            calls.append(name)
            return result
        monkeypatch.setattr(audio_setup, name, call)

    remaining = list(statuses)

    def status():
        channels = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return {"device_found": True, "device_disabled": False, "is_4ch": channels == 4}

    fake("enable_dualsense_endpoint_com", True)
    fake("set_dualsense_format_com", True)
    fake("dualsense_endpoint_damaged", damaged)
    fake("_set_volume_pycaw", (True, "DualSense"))
    fake("run_elevated_setup", {"format_ok": True, "device_enabled": True, "volume_ok": True, "error": None})
    monkeypatch.setattr(audio_setup, "check_dualsense_audio_status", status)
    return app.api.run_haptic_wizard(), calls


def test_wizard_avoids_uac_when_com_format_change_works(app, monkeypatch):
    res, calls = run_wizard(app, monkeypatch, [2, 4])
    assert res["format_ok"] and res["volume_ok"]
    assert "set_dualsense_format_com" in calls
    assert "run_elevated_setup" not in calls


def test_wizard_elevates_after_com_format_change_failed(app, monkeypatch):
    res, calls = run_wizard(app, monkeypatch, [2, 2])
    assert res["format_ok"]
    assert calls.index("set_dualsense_format_com") < calls.index("run_elevated_setup")


def test_wizard_elevates_to_repair_damaged_endpoint(app, monkeypatch):
    _, calls = run_wizard(app, monkeypatch, [4], damaged=True)
    assert "run_elevated_setup" in calls


def test_wizard_leaves_working_device_alone(app, monkeypatch):
    res, calls = run_wizard(app, monkeypatch, [4])
    assert res["format_ok"]
    assert "set_dualsense_format_com" not in calls
    assert "run_elevated_setup" not in calls
