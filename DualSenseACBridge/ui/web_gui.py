"""
PyWebView frontend host for DualSense AC Bridge.
Uses WebView2 (Edge Chromium) with BridgeAPI exposed via pywebview js_api.
"""

import os
import sys
import time
import threading
import logging
import webview
from PIL import Image
import pystray
from pystray import MenuItem as item

from ..controller.dualsense import DualSenseController, CONN_USB, CONN_BT, CONN_DISCONNECTED
from ..controller.keyboard_emulator import KeyboardEmulator
from ..ac_integration.receiver import TelemetryReceiver
from ..config import Config, DEFAULT_CONFIG
from .i18n import (
    LANG_EN, DEFAULT_LANG, t, CONFIG_SECTIONS, CONFIG_ITEMS
)

logger = logging.getLogger("DualSenseACBridge.WebGUI")

VIGEMBUS_URL = "https://github.com/nefarius/ViGEmBus/releases/latest"


def get_asset_path(filename: str) -> str:
    """Resolve asset path across development directory, web folder, and PyInstaller bundle."""
    candidates = []
    if hasattr(sys, '_MEIPASS'):
        candidates.append(os.path.join(sys._MEIPASS, "assets", filename))
        candidates.append(os.path.join(sys._MEIPASS, "ui", "web", filename))
        candidates.append(os.path.join(sys._MEIPASS, filename))

    cur_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(cur_dir, "web", filename))
    candidates.append(os.path.join(cur_dir, "..", "assets", filename))
    candidates.append(os.path.join(cur_dir, "..", "..", "assets", filename))
    candidates.append(os.path.join(os.getcwd(), "assets", filename))

    for c in candidates:
        if os.path.exists(c):
            return os.path.abspath(c)
    return os.path.abspath(candidates[0])


_last_ds4_check = 0.0
_ds4_running = False


def check_ds4windows_process() -> bool:
    """Checks if DS4Windows process is currently active with 3-second cache."""
    global _last_ds4_check, _ds4_running
    now = time.time()
    if now - _last_ds4_check < 3.0:
        return _ds4_running
    _last_ds4_check = now
    try:
        import psutil
        _ds4_running = any(
            p.info.get('name') and p.info['name'].lower() == 'ds4windows.exe'
            for p in psutil.process_iter(['name'])
        )
    except Exception:
        _ds4_running = False
    return _ds4_running


class BridgeAPI:
    """JS-accessible API exposing configuration and status telemetry."""
    def __init__(self, app):
        self._app = app

    def log_info(self, msg: str):
        """Allows frontend to log diagnostics directly to python console."""
        logger.info(f"[UI] {msg}")
        return True

    def get_initial_data(self):
        """Return configuration, localized strings, haptic status, and status for frontend boot."""
        haptic_status = self._app.get_haptic_status()
        vigem_ok = getattr(self._app.controller, "vigem_ok", True)
        from ..controller.dualsense import check_directinput_driver
        directinput_ok, directinput_err = check_directinput_driver()
        return {
            "config": self._app.config.data,
            "lang": self._app.current_lang,
            "sections": CONFIG_SECTIONS,
            "items": CONFIG_ITEMS,
            "texts": {
                LANG_EN: self._app.get_translations(LANG_EN)
            },
            "is_active": self._app.is_active,
            "haptic_status": haptic_status,
            "vigem_ok": vigem_ok,
            "directinput_ok": directinput_ok,
            "directinput_error": directinput_err,
            "ds4_running": check_ds4windows_process(),
        }

    def set_language(self, lang: str):
        """Update active language and persist to config."""
        self._app.set_language(lang)

    def save_config(self, config_dict: dict):
        """Save configuration dictionary and apply immediately to active devices."""
        if not isinstance(config_dict, dict):
            return self._reject("Invalid settings data.")
        # The UI echoes the whole config file, which may still hold keys of older versions.
        return self._save({k: v for k, v in config_dict.items() if k in DEFAULT_CONFIG})

    def save_single_key(self, key: str, value):
        """Save a single configuration key and apply live."""
        return self._save({key: value})

    def _save(self, values: dict):
        """Validate and persist settings all-or-nothing, then apply them live."""
        if "key_binds" in values:
            err = self._check_key_binds(values["key_binds"])
            if err:
                return self._reject(err)
        ok, err = self._app.config.update_many(values)
        if not ok:
            return self._reject(err)
        self._app.apply_live_config()
        return {"success": True}

    def _check_key_binds(self, binds) -> str:
        """Return an error for a new bind that cannot be pressed, or an empty string."""
        if not isinstance(binds, dict):
            return ""  # Config validation reports the type error
        stored = self._app.config.get("key_binds") or {}
        for button, key in binds.items():
            # An unusable bind saved by an older version must not block saving everything else.
            if not key or stored.get(button) == key:
                continue
            if not KeyboardEmulator.normalize_key(key):
                return f"Key '{key}' cannot be used for a keyboard bind."
        return ""

    @staticmethod
    def _reject(err: str) -> dict:
        logger.error(f"[UI CONFIG REJECTED] {err}")
        return {"success": False, "error": err or "Settings could not be saved."}

    def toggle_service(self):
        """Toggle bridge processing state between active and paused."""
        is_active = self._app.toggle_service()
        return {"is_active": is_active}

    def get_status(self):
        """Return controller connection, UDP/shared memory heartbeat, and packet rate."""
        conn_str = "disconnected"
        if self._app.controller.conn_type == CONN_USB:
            conn_str = "usb"
        elif self._app.controller.conn_type == CONN_BT:
            conn_str = "bt"

        now = time.time()
        udp_active = (now - self._app.receiver.last_udp_packet_time < 1.0) and (self._app.receiver.packet_count > 0)
        sm_active = self._app.receiver.is_game_active
        engine = getattr(self._app.receiver, "audio_engine", None)
        audio_active = engine is not None and engine.is_active
        vigem_ok = getattr(self._app.controller, "vigem_ok", True)

        return {
            "ctrl_conn": conn_str,
            "udp_active": udp_active,
            "sm_active": sm_active,
            "packet_rate": self._app.receiver.packets_per_second,
            "is_active": self._app.is_active,
            "audio_active": audio_active,
            "vigem_ok": vigem_ok,
            "ds4_running": check_ds4windows_process(),
        }

    def open_vigembus_download(self):
        """Open official ViGEmBus download page in default browser."""
        import webbrowser
        url = VIGEMBUS_URL
        logger.info(f"[UI] Opening ViGEmBus download link: {url}")
        try:
            webbrowser.open(url)
            return {"ok": True}
        except Exception as e:
            logger.warning(f"Failed to open browser for ViGEmBus: {e}")
            return {"ok": False, "error": str(e)}

    def check_vigembus_status(self):
        """Re-test ViGEmBus driver availability."""
        from ..controller.dualsense import check_vigembus_driver, check_directinput_driver
        ok, err = check_vigembus_driver(force_refresh=True)
        ds4_ok, ds4_err = check_directinput_driver(force_refresh=True)
        self._app.controller.vigem_ok = ok
        self._app.controller.vigem_error = err
        logger.info(f"[UI] check_vigembus_status: ok={ok}, err={err}, directinput_ok={ds4_ok}")
        return {"vigem_ok": ok, "error": err, "directinput_ok": ds4_ok, "directinput_error": ds4_err}

    def check_haptic_status(self):
        """Read-only diagnostic check of DualSense audio device configuration."""
        if self._app.controller.conn_type == CONN_BT:
            return self._app.get_haptic_status()

        if self._app.controller.conn_type == CONN_DISCONNECTED:
            try:
                self._app.controller.connect()
            except Exception:
                pass

        engine = getattr(self._app.receiver, "audio_engine", None)
        if self._app.is_active and engine and not engine.is_active and self._app.controller.conn_type != CONN_DISCONNECTED:
            try:
                engine.ensure_started(force_retry=True)
            except Exception:
                pass

        st = self._app.get_haptic_status()
        logger.info(f"[UI] check_haptic_status: {st}")
        return st

    def open_sound_settings(self):
        """Open Windows Sound Settings page (ms-settings:sound or mmsys.cpl)."""
        try:
            from ..haptics.audio_setup import open_sound_settings
            return {"ok": open_sound_settings()}
        except Exception as e:
            logger.debug(f"open_sound_settings error: {e}")
            return {"ok": False, "error": str(e)}

    def open_mmsys_cpl(self):
        """Directly open classic Windows Sound Control Panel (mmsys.cpl)."""
        try:
            from ..haptics.audio_setup import open_mmsys_cpl
            logger.info("[UI] Opening classic Sound Control Panel (mmsys.cpl)")
            return {"ok": open_mmsys_cpl()}
        except Exception as e:
            logger.warning(f"open_mmsys_cpl error: {e}")
            return {"ok": False, "error": str(e)}

    def run_haptic_wizard(self):
        """Attempt to enable DualSense device and apply 4-channel format."""
        if self._app.controller.conn_type == CONN_BT:
            return {
                "format_ok": False,
                "volume_ok": False,
                "device_enabled": False,
                "error": "Audio haptics are not supported over Bluetooth. Connect via USB cable.",
            }
        logger.info("[UI] run_haptic_wizard requested")
        try:
            from ..haptics.audio_setup import (
                enable_dualsense_endpoint_com,
                set_dualsense_format_com,
                dualsense_endpoint_damaged,
                check_dualsense_audio_status,
                run_elevated_setup,
                _set_volume_pycaw,
            )

            def is_ready(st):
                return st.get("device_found") and not st.get("device_disabled") and st.get("is_4ch")

            # 1. First try the non-elevated COM route (no UAC dialog needed)
            com_ok = enable_dualsense_endpoint_com()
            # Properties damaged by earlier app versions can only be repaired by the elevated worker
            damaged = dualsense_endpoint_damaged()
            st = check_dualsense_audio_status()
            if not damaged and not is_ready(st):
                format_ok = set_dualsense_format_com()
                st = check_dualsense_audio_status()
                logger.info(f"[UI] COM format change: {format_ok}")
            logger.info(f"[UI] COM enable: {com_ok}, damaged: {damaged}, status: {st}")

            # If device is now active and 4-channel, ensure volume is 100% and start engine
            if not damaged and is_ready(st):
                vol_ok, name = _set_volume_pycaw(1.0)
                engine = getattr(self._app.receiver, "audio_engine", None)
                if self._app.is_active and engine and not engine.is_active:
                    try:
                        engine.ensure_started(force_retry=True)
                    except Exception:
                        pass
                logger.info(f"[UI] Device already 4-ch, volume set: {vol_ok} ({name})")
                return {
                    "format_ok": True,
                    "device_enabled": True,
                    "volume_ok": vol_ok,
                    "device_name": name,
                    "error": None,
                }

            # 2. Otherwise run elevated setup for registry repair and 4-channel format
            logger.info("[UI] Invoking run_elevated_setup...")
            res = run_elevated_setup()
            logger.info(f"[UI] run_elevated_setup completed: {res}")
            if res.get("format_ok") or res.get("device_enabled"):
                engine = getattr(self._app.receiver, "audio_engine", None)
                if self._app.is_active and engine:
                    try:
                        engine.ensure_started(force_retry=True)
                    except Exception:
                        pass
            return res
        except Exception as e:
            logger.error(f"[UI] run_haptic_wizard exception: {e}", exc_info=True)
            return {
                "format_ok": False,
                "volume_ok": False,
                "device_enabled": False,
                "error": str(e),
            }

    def set_haptic_volume(self):
        """Set DualSense volume to 100% (no admin needed)."""
        if self._app.controller.conn_type == CONN_BT:
            return {"volume_ok": False, "error": "Not applicable over Bluetooth."}
        try:
            from ..haptics.audio_setup import _set_volume_pycaw
            ok, name = _set_volume_pycaw(1.0)
            return {"volume_ok": ok, "device_name": name}
        except Exception as e:
            return {"volume_ok": False, "error": str(e)}

    def test_feedback(self):
        """Legacy compatibility hook: launches triggers test."""
        logger.info("BridgeAPI.test_feedback called (legacy redirect -> start_diagnostics('triggers'))")
        return self.start_diagnostics('triggers')

    def start_diagnostics(self, mode: str):
        """mode: 'triggers' or 'gyro'"""
        logger.info(f"BridgeAPI.start_diagnostics called: mode={mode}")
        return self._app.start_diagnostics(mode)

    def stop_diagnostics(self):
        logger.info("BridgeAPI.stop_diagnostics called")
        self._app.stop_diagnostics()
        return {"status": "stopped"}

    def get_diagnostics_data(self):
        ctrl = self._app.controller
        steer_angle = float(getattr(ctrl.gyro, 'filtered_angle', 0.0))
        steer_out = float(getattr(ctrl.gyro, 'final_output', 0.0))
        max_angle = float(getattr(ctrl.gyro, 'max_steer_angle', 65.0))
        return {
            "mode": self._app.diagnostics_mode,
            "l2": getattr(ctrl, 'state_l2', 0.0),
            "r2": getattr(ctrl, 'state_r2', 0.0),
            "steer_angle": round(steer_angle, 1),
            "steer_output": round(steer_out * 100.0, 1),
            "max_angle": round(max_angle, 1),
            "ax": getattr(ctrl, 'state_ax', 0),
            "ay": getattr(ctrl, 'state_ay', 0),
            "az": getattr(ctrl, 'state_az', 0),
            "gx": getattr(ctrl, 'state_gx', 0),
            "gy": getattr(ctrl, 'state_gy', 0),
            "gz": getattr(ctrl, 'state_gz', 0),
        }


class WebBridgeApp:
    def __init__(self, controller: DualSenseController, receiver: TelemetryReceiver, config: Config):
        self.controller = controller
        self.receiver = receiver
        self.config = config

        self.current_lang = LANG_EN

        self.is_active = True
        self._closing = False
        self.diagnostics_mode = None
        self._diag_lock = threading.Lock()
        self._diag_stop = None
        self._diag_thread = None
        self._service_lock = threading.Lock()
        self._quit_lock = threading.Lock()
        # Binds are already loaded into the emulator at startup; re-applying releases held keys.
        self._applied_binds = dict(self.config.get("key_binds") or {})
        self.tray_icon = None
        self.window = None

        self.receiver.on_game_closed = self._on_game_closed

        self.api = BridgeAPI(self)
        self._setup_tray()

    def get_haptic_status(self) -> dict:
        """
        Returns runtime haptic status based on actual controller and audio engine state.

        Logic:
          - Controller not connected → no status shown (needs_setup=False, device_found=False)
          - Controller connected + audio engine active → all OK
          - Controller connected + audio engine NOT active → needs setup
        """
        ctrl_connected = self.controller.conn_type != CONN_DISCONNECTED

        if not ctrl_connected:
            # No controller → nothing to show, no setup needed banner
            return {
                "device_found": False,
                "device_disabled": False,
                "device_name": "",
                "channels": 0,
                "is_4ch": False,
                "volume_ok": True,
                "volume_level": 1.0,
                "needs_setup": False,
                "ctrl_connected": False,
            }

        # Bluetooth connection: Windows does not expose 4-channel audio haptics over standard BT.
        # Mark needs_setup as False so NO setup banners or popups are ever triggered!
        if self.controller.conn_type == CONN_BT:
            return {
                "device_found": False,
                "device_disabled": False,
                "device_name": "Bluetooth (Haptics via USB only)",
                "channels": 0,
                "is_4ch": False,
                "volume_ok": True,
                "volume_level": 1.0,
                "needs_setup": False,
                "ctrl_connected": True,
                "is_bt": True,
            }

        # Controller is connected — check audio engine runtime state
        engine = getattr(self.receiver, "audio_engine", None)
        engine_active = engine is not None and engine.is_active

        if engine_active:
            # Audio engine running with 4ch stream — everything is fine
            return {
                "device_found": True,
                "device_disabled": False,
                "device_name": getattr(engine, "device_name", "DualSense"),
                "channels": 4,
                "is_4ch": True,
                "volume_ok": True,
                "volume_level": 1.0,
                "needs_setup": False,
                "ctrl_connected": True,
            }

        # Engine not active — run diagnostic to find out why
        try:
            from ..haptics.audio_setup import check_dualsense_audio_status
            result = check_dualsense_audio_status()
            result["ctrl_connected"] = True

            # If device is already active, 4-channel and enabled, auto-start audio engine right now!
            if result.get("device_found") and not result.get("device_disabled") and result.get("is_4ch"):
                if self.is_active and engine and not engine.is_active:
                    try:
                        started = engine.ensure_started(force_retry=True)
                        if started:
                            result["needs_setup"] = False
                    except Exception as e_start:
                        logger.debug(f"Auto-starting audio engine in get_haptic_status: {e_start}")

            return result
        except Exception as e:
            logger.debug(f"Haptic status check failed: {e}")
            return {
                "device_found": False, "device_disabled": False, "device_name": "",
                "channels": 0, "is_4ch": False,
                "volume_ok": False, "volume_level": 0.0,
                "needs_setup": True, "ctrl_connected": True,
            }

    def get_translations(self, lang: str):
        """Return translation dictionary for the requested language."""
        from .i18n import TEXTS
        return TEXTS.get(lang, TEXTS[DEFAULT_LANG])

    def set_language(self, lang: str):
        """Update language preference (English only) and rebuild tray menu."""
        self.current_lang = LANG_EN
        self.config.set("language", LANG_EN)
        self._rebuild_tray_menu()

    def toggle_service(self) -> bool:
        """Toggle the whole bridge: effects, virtual gamepad and keyboard binds."""
        with self._service_lock:
            self.is_active = not self.is_active
            if self.is_active:
                self.receiver.paused = False
                self.controller.set_paused(False)
                logger.info("Bridge service resumed by user.")
            else:
                self.receiver.paused = True
                self.stop_diagnostics()
                self.controller.set_paused(True)
                engine = getattr(self.receiver, "audio_engine", None)
                if engine and engine.is_active:
                    engine.stop_all()
                logger.info("Bridge service paused by user.")
            return self.is_active

    def start_diagnostics(self, mode: str) -> dict:
        """Run the 'triggers' or 'gyro' test, replacing any test already running."""
        if mode not in ("triggers", "gyro"):
            return {"status": "error", "mode": mode, "error": f"Unknown test: {mode}"}

        with self._diag_lock:
            self._stop_diagnostics_locked()
            if self._closing:
                return {"status": "error", "mode": mode, "error": "Application is closing."}
            if mode == "triggers" and not self.is_active:
                return {"status": "error", "mode": mode, "error": t("diag_status_stopped", self.current_lang)}

            result = {"status": "ok", "mode": mode}
            engine = getattr(self.receiver, "audio_engine", None)
            if mode == "triggers":
                if self.controller.conn_type == CONN_DISCONNECTED:
                    logger.info("Diagnostics: Controller not connected, reconnecting...")
                    self.controller.connect()

                audio_started = False
                if engine:
                    try:
                        audio_started = engine.ensure_started(force_retry=True)
                    except Exception as e:
                        logger.warning(f"Could not start audio engine: {e}")
                result["haptic_status"] = self.get_haptic_status()
                result["audio_ok"] = bool(audio_started or (engine and engine.is_active))

                # Set after the slow audio start, or the telemetry watchdog clears the effects.
                self.controller.set_led(0, 150, 255)
                # Continuous progressive force feedback (mode 1, start 0, strength 8)
                self.controller.set_left_trigger(1, 0, 8)
                self.controller.set_right_trigger(1, 0, 8)
                self.controller.touch_telemetry()
            else:
                self.controller.set_led(160, 32, 240)  # Violet/Purple for gyro

            self._diag_stop = threading.Event()
            self._diag_thread = threading.Thread(
                target=self._diagnostics_loop, args=(mode, self._diag_stop, engine), daemon=True
            )
            self.diagnostics_mode = mode
            self._diag_thread.start()
            return result

    def _diagnostics_loop(self, mode: str, stop: threading.Event, engine):
        """Keep the effects of one test alive until its own stop event is set."""
        logger.info(f"Started {mode} diagnostics loop.")
        interval = 0.016 if mode == "triggers" else 0.05
        try:
            while not stop.is_set():
                self.controller.touch_telemetry()  # Prevent watchdog timeout!
                if mode == "triggers":
                    l2 = getattr(self.controller, "state_l2", 0.0)
                    r2 = getattr(self.controller, "state_r2", 0.0)
                    if engine and engine.is_active:
                        engine.update_haptics(l2, r2, 120.0, 120.0)
                    else:
                        self.controller.set_rumble(int(l2 * 255), int(r2 * 255))
                stop.wait(interval)
        except Exception as e:
            logger.warning(f"Diagnostics loop failed: {e}")
        finally:
            if mode == "triggers":
                if engine and engine.is_active:
                    engine.stop_all()
                self.controller.set_rumble(0, 0)
            self.controller.reset_effects()
            logger.info(f"{mode} diagnostics loop finished.")

    def stop_diagnostics(self):
        """Stop the running test, if any, and wait until its effects are cleared."""
        with self._diag_lock:
            self._stop_diagnostics_locked()

    def _stop_diagnostics_locked(self):
        self.diagnostics_mode = None
        if self._diag_thread is None:
            return
        self._diag_stop.set()
        self._diag_thread.join(timeout=1.0)
        self._diag_thread = None

    def apply_live_config(self):
        """Synchronize in-memory config values with active controller and receiver modules."""
        receiver, controller = self.receiver, self.controller
        gyro, haptics = controller.gyro, receiver.haptic_processor

        def lower(value):
            return str(value).lower()

        settings = [
            ("enable_triggers", receiver, "enable_triggers", bool),
            ("enable_abs_vibration", receiver, "enable_abs_vibration", bool),
            ("enable_audio_haptics", receiver, "enable_audio_haptics", bool),
            ("enable_rgb", receiver, "enable_rgb", bool),
            ("enable_rgb", controller, "enable_rgb", bool),
            ("enable_player_leds", receiver, "enable_player_leds", bool),
            ("enable_player_leds", controller, "enable_player_leds", bool),
            ("left_trigger_scale", receiver, "left_trigger_scale", float),
            ("right_trigger_scale", receiver, "right_trigger_scale", float),
            ("rgb_brightness_scale", receiver, "rgb_brightness_scale", float),
            ("brake_wall_pos", receiver, "brake_wall_pos", int),
            ("brake_wall_force", receiver, "brake_wall_force", int),
            ("throttle_spring_force", receiver, "throttle_spring_force", int),
            ("auto_exit_on_game_close", receiver, "auto_exit_on_game_close", bool),
            ("haptic_master_gain", haptics, "master_gain", float),
            ("haptic_kerb_gain", haptics, "kerb_gain", float),
            ("haptic_lockup_gain", haptics, "lockup_gain", float),
            ("haptic_drift_gain", haptics, "drift_gain", float),
            ("haptic_gearshift_gain", haptics, "gearshift_gain", float),
            ("haptic_ffb_gain", haptics, "ffb_gain", float),
            ("brake_gamma", controller, "brake_gamma", float),
            ("throttle_gamma", controller, "throttle_gamma", float),
            ("controller_mode", controller, "controller_mode", lower),
            ("enable_gyro", gyro, "enabled", bool),
            ("gyro_max_angle", gyro, "max_steer_angle", lambda v: max(10.0, min(180.0, float(v)))),
            ("gyro_deadzone", gyro, "deadzone", float),
            ("gyro_gamma", gyro, "gamma", float),
            ("gyro_scale", gyro, "gyro_scale", float),
            ("gyro_invert", gyro, "invert_steer", bool),
            ("gyro_stick_override", gyro, "stick_override", bool),
            ("gyro_stick_override_threshold", gyro, "stick_override_threshold", float),
            ("gyro_speed_sensitivity", gyro, "speed_sensitivity", float),
            ("gyro_enable_speed_sensitivity", gyro, "enable_speed_sensitivity", bool),
            ("gyro_axis", gyro, "gyro_axis", lower),
            ("gyro_rate_invert", gyro, "gyro_rate_invert", bool),
        ]
        for key, target, attr, convert in settings:
            try:
                setattr(target, attr, convert(self.config.get(key, DEFAULT_CONFIG[key])))
            except Exception as e:
                logger.error(f"[LIVE CONFIG ERROR] Could not apply {key}: {e}")

        try:
            gyro.set_centering_tau(self.config.get("gyro_centering_tau", DEFAULT_CONFIG["gyro_centering_tau"]))
        except Exception as e:
            logger.error(f"[LIVE CONFIG ERROR] Could not apply gyro_centering_tau: {e}")

        try:
            binds = dict(self.config.get("key_binds") or {})
            if binds != self._applied_binds:
                controller.keyboard_emulator.update_binds(dict(binds))
                self._applied_binds = binds
        except Exception as e:
            logger.error(f"[LIVE CONFIG ERROR] Could not apply key_binds: {e}")

    def _setup_tray(self):
        """Initialize system tray icon with context menu."""
        icon_path = get_asset_path("icon_64.png")
        if not os.path.exists(icon_path):
            icon_path = get_asset_path("icon.png")

        try:
            tray_img = Image.open(icon_path)
        except Exception:
            tray_img = Image.new('RGB', (64, 64), color=(30, 30, 30))

        self.tray_icon = pystray.Icon("DualSenseACBridge", tray_img, "DualSense AC Bridge", self._create_tray_menu())
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def _create_tray_menu(self):
        return pystray.Menu(
            item(t("tray_show", self.current_lang), self._tray_show_window, default=True),
            item(t("tray_toggle", self.current_lang), self._tray_toggle),
            pystray.Menu.SEPARATOR,
            item(t("tray_quit", self.current_lang), self._tray_quit)
        )

    def _rebuild_tray_menu(self):
        if self.tray_icon:
            try:
                self.tray_icon.menu = self._create_tray_menu()
            except Exception as e:
                logger.debug(f"Could not update tray menu: {e}")

    def _tray_show_window(self, icon, item_obj):
        if self.window:
            self.window.show()
            self.window.restore()

    def _tray_toggle(self, icon, item_obj):
        self.toggle_service()

    def _tray_quit(self, icon, item_obj):
        self.quit_app()

    def on_window_closing(self):
        """Minimize to system tray on window close instead of terminating."""
        if self._closing:
            return True
        if self.window:
            self.window.hide()
            return False
        return True

    def run(self):
        """Launch pywebview Edge/Chromium window and enter UI event loop."""
        html_path = os.path.join(os.path.dirname(__file__), "web", "index.html")
        if not os.path.exists(html_path):
            html_path = get_asset_path("index.html")

        self.window = webview.create_window(
            title="DualSense AC Bridge",
            url=html_path,
            js_api=self.api,
            width=720,
            height=720,
            min_size=(720, 720),
            resizable=False,
            text_select=False,
            background_color='#09090b'
        )

        self.window.events.closing += self.on_window_closing
        webview.start(debug=False, private_mode=False)

    def _on_game_closed(self):
        """Called from the receiver thread, which quit_app has to wait for."""
        if self.config.get("auto_exit_on_game_close"):
            threading.Thread(target=self.quit_app, daemon=True).start()

    def quit_app(self):
        """Stop telemetry receiver, controller, tray icon, and terminate process."""
        with self._quit_lock:
            if self._closing:
                return
            self._closing = True
        logger.info("Exiting DualSense AC Bridge...")

        # The receiver stops before the controller so that it cannot set new effects after the reset.
        steps = [self.stop_diagnostics, self.receiver.stop, self.controller.reset_effects, self.controller.stop]
        if self.tray_icon:
            steps.append(self.tray_icon.stop)
        if self.window:
            steps.append(self.window.destroy)
        for step in steps:
            try:
                step()
            except Exception as e:
                logger.warning(f"Error during shutdown: {e}")

        os._exit(0)
