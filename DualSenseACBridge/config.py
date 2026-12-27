"""
Configuration manager for DualSense AC Bridge.
Loads, validates, and persists user settings in config.json.
"""

import copy
import json
import logging
import math
import os
import sys
import tempfile
import threading
import time

logger = logging.getLogger("DualSenseACBridge.Config")

DEFAULT_CONFIG = {
    "language": "en",
    "udp_port": 6969,
    "udp_host": "127.0.0.1",
    "left_trigger_scale": 1.0,
    "right_trigger_scale": 1.0,
    "brake_wall_pos": 7,
    "brake_wall_force": 6,
    "throttle_spring_force": 3,
    "rgb_brightness_scale": 1.0,
    "enable_triggers": True,
    "enable_abs_vibration": True,
    "enable_rgb": True,
    "enable_player_leds": True,
    "enable_audio_haptics": True,
    "haptic_master_gain": 1.0,
    "haptic_kerb_gain": 0.5,
    "haptic_lockup_gain": 1.0,
    "haptic_drift_gain": 1.0,
    "haptic_gearshift_gain": 0.8,
    "haptic_ffb_gain": 1.0,
    "brake_gamma": 2.4,
    "throttle_gamma": 1.4,
    "enable_gyro": True,
    "gyro_max_angle": 90.0,
    "gyro_deadzone": 0.002,
    "gyro_gamma": 1.0,
    "gyro_invert": False,
    "gyro_speed_sensitivity": 0.15,
    "gyro_enable_speed_sensitivity": False,
    "gyro_stick_override": True,
    "gyro_stick_override_threshold": 0.2,
    "gyro_axis": "y",
    "gyro_scale": 16.384,
    "gyro_rate_invert": False,
    "gyro_centering_tau": 0.06,
    "auto_exit_on_game_close": True,
    "controller_mode": "xinput",
    "key_binds": {}
}


ENV_CONFIG_PATH = "DUALSENSE_BRIDGE_CONFIG"

# Inclusive bounds per numeric key. They cover the UI sliders and are wider where the
# consuming code copes, so that hand-tuned values of existing users stay valid.
_NUMBER_RANGES = {
    "udp_port": (1, 65535),
    "left_trigger_scale": (0.0, 2.0),
    "right_trigger_scale": (0.0, 2.0),
    "brake_wall_pos": (0, 9),
    "brake_wall_force": (0, 8),
    "throttle_spring_force": (0, 8),
    "rgb_brightness_scale": (0.0, 1.0),
    "haptic_master_gain": (0.0, 5.0),
    "haptic_kerb_gain": (0.0, 5.0),
    "haptic_lockup_gain": (0.0, 5.0),
    "haptic_drift_gain": (0.0, 5.0),
    "haptic_gearshift_gain": (0.0, 5.0),
    "haptic_ffb_gain": (0.0, 5.0),
    "brake_gamma": (0.1, 5.0),
    "throttle_gamma": (0.1, 5.0),
    "gyro_deadzone": (0.0, 0.3),
    "gyro_gamma": (0.1, 5.0),
    "gyro_speed_sensitivity": (0.0, 1.0),
    "gyro_stick_override_threshold": (0.0, 1.0),
    "gyro_scale": (0.1, 100.0),
}

_CHOICES = {
    "language": ("en",),
    "gyro_axis": ("x", "y", "z"),
    "controller_mode": ("xinput", "directinput"),
}

# Shared by all instances: several Config objects in this process persist the same file.
_FILE_LOCK = threading.RLock()


def _retry_io(action):
    """Runs a file operation, riding out short locks held by antivirus or indexing software."""
    for delay in (0.02, 0.05, 0.1):
        try:
            return action()
        except PermissionError:
            time.sleep(delay)
    return action()


def _normalize(key: str, value):
    """Converts an already validated value to the canonical type of its key."""
    if key in _CHOICES:
        return value.lower()
    if key in ("gyro_centering_tau", "gyro_max_angle"):
        return float(value) if isinstance(value, str) else value
    if key in _NUMBER_RANGES and isinstance(DEFAULT_CONFIG[key], int):
        return int(value)
    if key == "key_binds":
        return dict(value)
    return value


class Config:
    """Manages application settings persistence to disk."""

    def __init__(self, config_path: str = None):
        migrate = config_path is None and not os.environ.get(ENV_CONFIG_PATH)
        self.config_path = config_path or self.default_path()
        self.data = copy.deepcopy(DEFAULT_CONFIG)
        self._save_blocked = ""
        with _FILE_LOCK:
            if migrate and not os.path.lexists(self.config_path):
                self._migrate_legacy()
            self.load()

    @staticmethod
    def default_path() -> str:
        """Returns the config path used when no explicit path is given."""
        override = os.environ.get(ENV_CONFIG_PATH)
        if override:
            return override
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "DualSenseACBridge", "config.json")

    @staticmethod
    def _legacy_paths() -> list[str]:
        """Locations used up to v1.2.0, most recently saved first.

        v1.2.0 shipped a config.json next to the exe but read and saved the one in _internal, so
        the modification time tells which one holds the user's real settings.
        """
        if getattr(sys, "frozen", False):
            folders = [os.path.dirname(os.path.abspath(sys.executable))]
            if hasattr(sys, "_MEIPASS"):
                folders.append(sys._MEIPASS)
        else:
            folders = [os.path.dirname(os.path.dirname(os.path.abspath(__file__)))]
        paths = [os.path.join(folder, "config.json") for folder in folders]
        return sorted(paths, key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0.0, reverse=True)

    def _migrate_legacy(self):
        """Copies settings of an older version to the user config; the old file stays in place."""
        for legacy in self._legacy_paths():
            try:
                saved = self._read_file(legacy)
            except FileNotFoundError:
                continue
            except (OSError, ValueError, RecursionError) as e:
                logger.warning(f"Skipping legacy config {legacy}: {e}")
                continue
            self._apply_saved(saved)
            if self.save():
                logger.info(f"Migrated legacy config {legacy} to {self.config_path}")
            return

    @staticmethod
    def _read_file(path: str) -> dict:
        """Reads a JSON object. Raises OSError if unreadable, ValueError if the content is unusable."""
        def read():
            # utf-8-sig: Windows editors may prepend a BOM
            with open(path, "r", encoding="utf-8-sig") as f:
                return f.read()

        saved = json.loads(_retry_io(read))
        if not isinstance(saved, dict):
            raise ValueError("top-level JSON value is not an object")
        return saved

    def _apply_saved(self, saved: dict):
        """Merges loaded values over the defaults, replacing only the invalid ones."""
        for key, value in saved.items():
            if key not in DEFAULT_CONFIG:
                self.data[key] = value
                continue
            valid, err = self.validate_key(key, value)
            if valid:
                self.data[key] = _normalize(key, value)
            elif key == "key_binds" and isinstance(value, dict):
                logger.warning(f"[CONFIG] {err} Dropping the invalid bindings.")
                self.data[key] = {k: v for k, v in value.items() if v is None or isinstance(v, str)}
            else:
                logger.warning(f"[CONFIG] {err} Using default: {DEFAULT_CONFIG[key]}")
                self.data[key] = copy.deepcopy(DEFAULT_CONFIG[key])

    def load(self):
        """Loads configuration from JSON file or initializes defaults if not found.
        Automatically migrates and persists missing keys from DEFAULT_CONFIG (enterprise schema sync).
        """
        with _FILE_LOCK:
            self._save_blocked = ""
            try:
                saved = self._read_file(self.config_path)
            except FileNotFoundError:
                logger.info(f"Config not found, creating new: {self.config_path}")
                self.save()
                return
            except OSError as e:
                self._save_blocked = f"the existing file could not be read ({e})"
                logger.error(f"Could not read config {self.config_path}: {e}. Using defaults, changes will not be saved.")
                return
            except (ValueError, RecursionError) as e:
                logger.error(f"Config {self.config_path} is corrupt: {e}. Using defaults.")
                if self._set_aside_corrupt():
                    self.save()
                return

            self._apply_saved(saved)
            logger.info(f"Loaded config from {self.config_path}")
            missing_keys = [k for k in DEFAULT_CONFIG if k not in saved]
            if missing_keys:
                logger.info(f"[CONFIG MIGRATION] Synchronizing config with new schema: added {missing_keys}")
                self.save()

    def _set_aside_corrupt(self) -> bool:
        """Renames an unparsable config so its content is not lost to the next save."""
        base = f"{self.config_path}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}"
        target, n = base, 1
        while os.path.exists(target):
            target, n = f"{base}-{n}", n + 1
        try:
            _retry_io(lambda: os.rename(self.config_path, target))
        except OSError as e:
            self._save_blocked = f"the corrupt file could not be set aside ({e})"
            logger.error(f"Could not set aside corrupt config: {e}. Changes will not be saved.")
            return False
        logger.warning(f"Corrupt config kept as {target}")
        return True

    def save(self) -> bool:
        """Atomically persists current in-memory configuration to disk. Returns True on success."""
        with _FILE_LOCK:
            if self._save_blocked:
                logger.error(f"Config not saved: {self._save_blocked}")
                return False
            tmp_path = None
            try:
                folder = os.path.dirname(os.path.abspath(self.config_path))
                os.makedirs(folder, exist_ok=True)
                payload = json.dumps(self.data, indent=4)
                fd, tmp_path = tempfile.mkstemp(prefix="config.", suffix=".tmp", dir=folder)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
                _retry_io(lambda: os.replace(tmp_path, self.config_path))
                logger.info(f"Saved config to {self.config_path}")
                return True
            except Exception as e:
                logger.error(f"Could not save config {self.config_path}: {e}")
                if tmp_path:
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                return False

    @staticmethod
    def validate_key(key: str, value) -> tuple[bool, str]:
        """Validates configuration setting values. Returns (is_valid, error_message)."""
        if key == "gyro_centering_tau":
            try:
                val = math.nan if isinstance(value, bool) else float(value)
                if not (0.01 <= val <= 0.30):
                    return False, f"Invalid 'gyro_centering_tau': {value}. Value must be a number between 0.01 and 0.30 seconds."
            except (ValueError, TypeError, OverflowError):
                return False, f"Invalid 'gyro_centering_tau': '{value}'. Must be a valid numeric value between 0.01 and 0.30 seconds."
            return True, ""
        if key == "gyro_max_angle":
            try:
                val = math.nan if isinstance(value, bool) else float(value)
                if not (10.0 <= val <= 180.0):
                    return False, f"Invalid 'gyro_max_angle': {value}. Value must be a number between 10.0 and 180.0 degrees."
            except (ValueError, TypeError, OverflowError):
                return False, f"Invalid 'gyro_max_angle': '{value}'. Must be a valid numeric value between 10.0 and 180.0 degrees."
            return True, ""

        if key not in DEFAULT_CONFIG:
            return False, f"Unknown setting '{key}'."

        if key in _NUMBER_RANGES:
            low, high = _NUMBER_RANGES[key]
            integral = isinstance(DEFAULT_CONFIG[key], int)
            # The range comparison also rejects NaN and infinities
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not (low <= value <= high)
                or (integral and value != int(value))
            ):
                kind = "a whole number" if integral else "a number"
                return False, f"Invalid '{key}': {value!r:.60}. Must be {kind} between {low} and {high}."
        elif key in _CHOICES:
            if not isinstance(value, str) or value.lower() not in _CHOICES[key]:
                return False, f"Invalid '{key}': {value!r:.60}. Must be one of: {', '.join(_CHOICES[key])}."
        elif key == "key_binds":
            if not isinstance(value, dict) or not all(
                isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in value.items()
            ):
                return False, "Invalid 'key_binds': must map button names to keyboard key names."
        elif key == "udp_host":
            if not isinstance(value, str) or not value.strip() or len(value) > 255:
                return False, f"Invalid 'udp_host': {value!r:.60}. Must be a host name or IP address."
        elif not isinstance(value, bool):
            return False, f"Invalid '{key}': {value!r:.60}. Must be true or false."
        return True, ""

    def get(self, key, default=None):
        """Retrieves a configuration value by key, falling back to the built-in default."""
        if key in self.data:
            return self.data[key]
        return copy.deepcopy(DEFAULT_CONFIG.get(key)) if default is None else default

    def set(self, key, value):
        """Updates a configuration key with validation and immediately persists changes."""
        valid, err = self.validate_key(key, value)
        if not valid:
            logger.error(f"[CONFIG ERROR] {err}")
            raise ValueError(err)
        with _FILE_LOCK:
            self.data[key] = _normalize(key, value)
            self.save()

    def update_many(self, values: dict) -> tuple[bool, str]:
        """Validates all values, then applies and saves them together, or changes nothing."""
        if not isinstance(values, dict):
            return False, "Settings must be a key/value object."
        with _FILE_LOCK:
            updates = {}
            for key, value in values.items():
                if key not in DEFAULT_CONFIG and key in self.data:
                    continue  # unknown key kept from the file and echoed back by the UI
                valid, err = self.validate_key(key, value)
                if not valid:
                    logger.error(f"[CONFIG ERROR] {err}")
                    return False, err
                updates[key] = _normalize(key, value)

            previous = {key: self.data.get(key, DEFAULT_CONFIG[key]) for key in updates}
            self.data.update(updates)
            if not self.save():
                self.data.update(previous)
                return False, f"Settings could not be written to {self.config_path}."
            return True, ""
