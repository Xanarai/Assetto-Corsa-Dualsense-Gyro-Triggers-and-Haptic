import keyboard
import threading
import logging
from typing import Optional

logger = logging.getLogger("DualSenseACBridge.KeyboardEmulator")

# Browser KeyboardEvent.key values (lowercase) that the `keyboard` library does not know or misreads
KEY_ALIASES = {
    " ": "space",
    "spacebar": "space",
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
    "meta": "windows",
    "os": "windows",
    "altgraph": "alt gr",
    "contextmenu": "menu",
    "scrolllock": "scroll lock",
    "printscreen": "print screen",
    "audiovolumeup": "volume up",
    "audiovolumedown": "volume down",
    "audiovolumemute": "volume mute",
    "mediaplaypause": "play/pause media",
    "mediatracknext": "next track",
    "mediatrackprevious": "previous track",
    "mediastop": "stop media",
}

# Physical (US, scan code set 1) positions of punctuation, which non-US layouts may not expose by name
US_SCAN_CODES = {
    "`": 41, "-": 12, "=": 13, "[": 26, "]": 27, "\\": 43,
    ";": 39, "'": 40, ",": 51, ".": 52, "/": 53,
}


def _scan_code(key: str) -> Optional[int]:
    """Returns the single scan code to send for a canonical key name, or None if there is none."""
    try:
        codes = keyboard.key_to_scan_codes(key)
    except Exception:
        codes = ()
    us_code = US_SCAN_CODES.get(key)
    # The library may list a numpad twin first (e.g. "," as numpad Del): prefer the main block key
    if us_code is not None and (not codes or us_code in codes):
        return us_code
    return codes[0] if codes else None


class KeyboardEmulator:
    def __init__(self):
        self.lock = threading.Lock()
        self.key_binds = {}
        self.enabled = True
        self._scan_codes = {}   # button -> scan code
        self._held = {}         # button -> scan code currently pressed on its behalf

    @staticmethod
    def normalize_key(key) -> Optional[str]:
        """Returns the canonical name of a single pressable key, or None if it cannot be pressed."""
        if not isinstance(key, str) or not key:
            return None
        name = key.lower()
        if name != " ":
            name = name.strip()
        name = KEY_ALIASES.get(name, name)
        try:
            name = keyboard.normalize_name(name)
        except Exception:
            return None
        return name if _scan_code(name) is not None else None

    def update_binds(self, new_binds):
        binds = {}
        scan_codes = {}
        for button, key in (new_binds or {}).items():
            if not key:
                continue
            name = self.normalize_key(key)
            if name is None:
                logger.warning(f"Key {key!r} bound to '{button}' cannot be emulated; bind ignored.")
                continue
            binds[button] = name
            scan_codes[button] = _scan_code(name)
        with self.lock:
            # release all currently pressed keys first to avoid stuck keys
            self._release_all_locked()
            self.key_binds = binds
            self._scan_codes = scan_codes

    def set_enabled(self, enabled: bool):
        """While disabled, all keys are released and button presses are ignored."""
        with self.lock:
            self.enabled = bool(enabled)
            if not self.enabled:
                self._release_all_locked()

    def is_bound(self, button_name: str) -> bool:
        """Check if a button is bound to an active keyboard key."""
        with self.lock:
            return button_name in self.key_binds

    def get_bound_buttons(self) -> set:
        """Return the set of all buttons currently bound to active keyboard keys."""
        with self.lock:
            return set(self.key_binds)

    def press_button(self, button_name):
        with self.lock:
            code = self._scan_codes.get(button_name)
            if code is None or not self.enabled or button_name in self._held:
                return
            if code not in self._held.values():
                try:
                    # Scan codes, unlike names, are never parsed as hotkeys ("num +", "a, b")
                    keyboard.press(code)
                except Exception as e:
                    logger.error(f"Failed to press key {self.key_binds.get(button_name)}: {e}")
                    return
            self._held[button_name] = code

    def release_button(self, button_name):
        with self.lock:
            code = self._held.pop(button_name, None)
            if code is not None and code not in self._held.values():
                self._release_code(code)

    def release_all(self):
        with self.lock:
            self._release_all_locked()

    def _release_all_locked(self):
        codes = set(self._held.values())
        self._held.clear()
        for code in codes:
            self._release_code(code)

    @staticmethod
    def _release_code(code):
        try:
            keyboard.release(code)
        except Exception as e:
            logger.error(f"Failed to release key (scan code {code}): {e}")
