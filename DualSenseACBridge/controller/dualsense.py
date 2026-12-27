"""
DualSense controller HID interface and virtual gamepad bridge.
Handles USB and Bluetooth HID I/O, adaptive trigger packet synthesis,
gyroscope steering injection, and ViGEmBus virtual Xbox 360 controller emulation.
"""

import time
import zlib
import threading
import logging
import struct
from typing import Optional, Tuple, Any
import hid

try:
    import vgamepad as vg
    HAS_VGAMEPAD = True
except Exception:
    vg = None
    HAS_VGAMEPAD = False

_vigem_checked = False
_vigem_ok = False
_vigem_error = ""


def check_vigembus_driver(force_refresh: bool = False) -> Tuple[bool, str]:
    """
    Checks if ViGEmBus driver is installed and functional.
    Returns (is_available, error_message).
    """
    global _vigem_checked, _vigem_ok, _vigem_error
    if _vigem_checked and not force_refresh:
        return _vigem_ok, _vigem_error

    if not HAS_VGAMEPAD or vg is None:
        _vigem_checked = True
        _vigem_ok = False
        _vigem_error = "vgamepad module missing or failed to import"
        return False, _vigem_error

    try:
        test_pad = vg.VX360Gamepad()
        del test_pad
        _vigem_checked = True
        _vigem_ok = True
        _vigem_error = ""
        return True, ""
    except Exception as e:
        logger.warning(f"ViGEmBus driver verification failed: {e}")
        _vigem_checked = True
        _vigem_ok = False
        _vigem_error = str(e)
        return False, _vigem_error


def check_directinput_driver(force_refresh: bool = False) -> Tuple[bool, str]:
    """
    Checks if ViGEmBus driver supports Virtual DualShock 4 (DirectInput).
    Returns (is_available, error_message).
    """
    if not HAS_VGAMEPAD or vg is None:
        return False, "vgamepad module missing or failed to import"
    try:
        test_ds4 = vg.VDS4Gamepad()
        del test_ds4
        return True, ""
    except Exception as e:
        logger.warning(f"DirectInput (DS4) driver verification failed: {e}")
        return False, str(e)

from .gyro_processor import GyroProcessor
from .keyboard_emulator import KeyboardEmulator

logger = logging.getLogger("DualSenseACBridge.DualSense")

SONY_VID = 0x054C
DUALSENSE_PID = 0x0CE6
DUALSENSE_EDGE_PID = 0x0DF2
SUPPORTED_PIDS = (DUALSENSE_PID, DUALSENSE_EDGE_PID)

CONN_DISCONNECTED = 0
CONN_USB = 1
CONN_BT = 2

# Seconds between attempts to recreate a failed virtual gamepad
VIGEM_RETRY_INTERVAL = 5.0

BUTTON_NAMES = (
    "dpad_up", "dpad_right", "dpad_down", "dpad_left",
    "square", "cross", "circle", "triangle",
    "l1", "r1", "l2", "r2",
    "share", "options", "l3", "r3",
    "ps", "touchpad", "mute",
)

def _compute_bt_crc(buf: bytes | bytearray | list[int]) -> int:
    """Computes the CRC32 checksum required by Bluetooth HID output report 0x31."""
    return zlib.crc32(b"\xA2" + bytes(buf[:74]))



def build_trigger_bytes(mode: int, start_pos: int, strength: int, freq: int = 0) -> list:
    """
    Constructs the 11-byte trigger effect payload for DualSense HID output reports.

    Modes:
      - 0: Off (0x05)
      - 17: Vibration / pulse effect (0x26) across active zones with frequency
      - 2: Rigid stop / sectional resistance (0x21) starting from start_pos
      - 13 (or 1, 7): Continuous progressive resistance profile (0x21)
      - 16: Bow effect (0x25)
    """
    buf = [0] * 11
    if mode == 0 or strength <= 0:
        buf[0] = 0x05
        return buf

    pos = max(0, min(9, int(start_pos)))
    str_val = max(0, min(8, int(strength)))
    freq_val = max(0, min(255, int(freq)))

    if mode == 17:
        if freq_val <= 0:
            buf[0] = 0x05
            return buf
        strength_val = max(1, min(7, (str_val - 1) & 0x07))
        amp_zones = 0
        active_zones = 0
        for i in range(pos, 10):
            amp_zones |= (strength_val << (3 * i))
            active_zones |= (1 << i)

        buf[0] = 0x26
        buf[1] = active_zones & 0xFF
        buf[2] = (active_zones >> 8) & 0xFF
        buf[3] = amp_zones & 0xFF
        buf[4] = (amp_zones >> 8) & 0xFF
        buf[5] = (amp_zones >> 16) & 0xFF
        buf[6] = (amp_zones >> 24) & 0xFF
        buf[9] = freq_val & 0xFF
        return buf

    elif mode == 2:
        force_val = max(1, min(7, (str_val - 1) & 0x07))
        force_zones = 0
        active_zones = 0
        for i in range(10):
            if i >= pos:
                force_zones |= (force_val << (3 * i))
                active_zones |= (1 << i)
        
        buf[0] = 0x21
        buf[1] = active_zones & 0xFF
        buf[2] = (active_zones >> 8) & 0xFF
        buf[3] = force_zones & 0xFF
        buf[4] = (force_zones >> 8) & 0xFF
        buf[5] = (force_zones >> 16) & 0xFF
        buf[6] = (force_zones >> 24) & 0xFF
        return buf

    elif mode in (13, 1, 7):
        force_val = max(1, min(7, (str_val - 1) & 0x07))
        force_zones = 0
        active_zones = 0

        if pos == 0:
            for i in range(10):
                frac = 0.25 + 0.75 * (i / 9.0)
                zone_f = max(1, min(7, int(round(frac * force_val))))
                force_zones |= (zone_f << (3 * i))
                active_zones |= (1 << i)
        else:
            max_pre_force = min(force_val, 3)
            for i in range(10):
                if i < pos:
                    pre_frac = i / float(pos)
                    zone_f = max(1, min(max_pre_force, int(round(1.0 + pre_frac * (max_pre_force - 1.0)))))
                    force_zones |= (zone_f << (3 * i))
                    active_zones |= (1 << i)
                else:
                    zone_f = force_val
                    force_zones |= (zone_f << (3 * i))
                    active_zones |= (1 << i)

        buf[0] = 0x21
        buf[1] = active_zones & 0xFF
        buf[2] = (active_zones >> 8) & 0xFF
        buf[3] = force_zones & 0xFF
        buf[4] = (force_zones >> 8) & 0xFF
        buf[5] = (force_zones >> 16) & 0xFF
        buf[6] = (force_zones >> 24) & 0xFF
        return buf

    elif mode == 16:
        buf[0] = 0x25
        active_zones = (1 << pos) | (1 << min(9, pos + 2))
        buf[1] = active_zones & 0xFF
        buf[2] = (active_zones >> 8) & 0xFF
        buf[3] = (str_val - 1) & 0x07
        return buf

    buf[0] = 0x05
    return buf


class DualSenseController:
    """HID controller management, force feedback synthesis, and virtual gamepad synchronizer."""

    _bt_output_seq: int = 0

    def __init__(self):
        self.dev: Optional[hid.device] = None
        self.device_path: Optional[bytes] = None
        self.conn_type: int = CONN_DISCONNECTED
        self.product_name: str = "Not Connected"
        self.is_edge: bool = False

        self.left_trigger_data: list = build_trigger_bytes(0, 0, 0)
        self.right_trigger_data: list = build_trigger_bytes(0, 0, 0)
        self.motor_left: int = 0
        self.motor_right: int = 0
        self.enable_rumble: bool = False
        self.led_rgb: Tuple[int, int, int] = (0, 0, 0)
        self.target_rgb: Tuple[float, float, float] = (0.0, 0.0, 0.0)
        self.current_rgb: Tuple[float, float, float] = (0.0, 0.0, 0.0)
        self.player_leds: int = 0
        self.enable_rgb: bool = True
        self.enable_player_leds: bool = True

        self.last_telemetry_time: float = 0
        self.telemetry_active: bool = False
        self.watchdog_timeout: float = 0.25

        self.running: bool = False
        self.lock = threading.Lock()
        # Connection lock: covers HID open/close/read/write, the virtual gamepad and input dispatch.
        # Take it before self.lock, and never invoke on_state_change / on_disconnect while holding it.
        self._write_lock = threading.RLock()
        self.worker_thread: Optional[threading.Thread] = None

        self.packets_sent: int = 0
        self.on_state_change = None
        self.on_disconnect = None

        # Gyroscope & Virtual Xbox 360 controller
        self.gyro: GyroProcessor = GyroProcessor()
        self.virtual_gamepad: Optional[Any] = None
        self.virtual_gamepad_active: bool = False
        self.paused: bool = False
        self._next_pad_attempt: float = 0.0
        self._pad_failure_logged: bool = False
        self._last_bt_poke: float = 0.0
        self.vigem_ok: bool
        self.vigem_error: str
        self.vigem_ok, self.vigem_error = check_vigembus_driver()
        self.speed_kmh: float = 0.0
        self.last_l2: float = 0.0
        self.last_r2: float = 0.0

        # Intercepted in-game rumble normalized to [0.0, 1.0] from ViGEmBus
        self.game_rumble_left: float = 0.0
        self.game_rumble_right: float = 0.0

        # Gamma curves (Load Cell / progressive resistance modeling)
        from ..config import Config
        cfg = Config()
        self.controller_mode: str = str(cfg.get("controller_mode", "xinput")).lower()
        self.directinput_error: str = ""
        self.brake_gamma: float = float(cfg.get("brake_gamma", 2.4))
        self.throttle_gamma: float = float(cfg.get("throttle_gamma", 1.4))
        
        # Real-time state for Diagnostics UI
        self.state_l2: float = 0.0
        self.state_r2: float = 0.0
        self.state_ax: int = 0
        self.state_ay: int = 0
        self.state_az: int = 0
        self.state_gx: int = 0
        self.state_gy: int = 0
        self.state_gz: int = 0
        
        self.keyboard_emulator = KeyboardEmulator()
        self.button_states = dict.fromkeys(BUTTON_NAMES, False)

    def _on_vgamepad_notification(self, client, target, large_motor, small_motor, led_number, user_data):
        """Callback for ViGEmBus XInput / DS4 rumble notifications (large_motor/small_motor: 0..255)."""
        self.game_rumble_left = float(large_motor) / 255.0
        self.game_rumble_right = float(small_motor) / 255.0

    def _create_pad(self, pad_class):
        """Creates a virtual gamepad and registers the rumble hook."""
        pad = pad_class()
        try:
            pad.register_notification(callback_function=self._on_vgamepad_notification)
        except Exception as ex:
            logger.warning(f"Could not register rumble notification callback: {ex}")
        return pad

    def _ensure_virtual_gamepad(self):
        """Initializes virtual gamepad (Xbox 360 for XInput, DualShock 4 for DirectInput) and registers rumble hook."""
        if not HAS_VGAMEPAD or vg is None:
            self.vigem_ok = False
            self.vigem_error = "vgamepad module missing or failed to import"
            return
        with self._write_lock:
            if self.virtual_gamepad is not None or time.monotonic() < self._next_pad_attempt:
                return
            ds4_error = ""
            pad = None
            if self.controller_mode.lower() == "directinput":
                try:
                    pad = self._create_pad(vg.VDS4Gamepad)
                    logger.info("Virtual DualShock 4 (DirectInput) controller initialized.")
                except Exception as e:
                    ds4_error = str(e)
                    if not self._pad_failure_logged:
                        logger.warning(f"Could not initialize Virtual DualShock 4 (DirectInput): {e}. Falling back to VX360Gamepad.")
                self.directinput_error = ds4_error
            if pad is None:
                try:
                    pad = self._create_pad(vg.VX360Gamepad)
                    logger.info("Virtual Xbox 360 controller initialized.")
                except Exception as e:
                    self._drop_virtual_gamepad(e)
                    return
            self.virtual_gamepad = pad
            self.virtual_gamepad_active = True
            self.vigem_ok = True
            self.vigem_error = f"DirectInput (DS4) error: {ds4_error}. Fallback to XInput active." if ds4_error else ""

    def _drop_virtual_gamepad(self, error: Exception):
        """Discards a failed virtual gamepad and schedules a retry; the physical connection is unaffected."""
        self.virtual_gamepad = None
        self.virtual_gamepad_active = False
        self.vigem_ok = False
        self.vigem_error = str(error)
        self.game_rumble_left = 0.0
        self.game_rumble_right = 0.0
        self._next_pad_attempt = time.monotonic() + VIGEM_RETRY_INTERVAL
        if not self._pad_failure_logged:
            self._pad_failure_logged = True
            logger.warning(f"Virtual gamepad unavailable: {error}. Retrying every {VIGEM_RETRY_INTERVAL:.0f} s.")

    def _neutralize_virtual_gamepad(self):
        """Centers all axes and releases all buttons of the virtual gamepad."""
        if self.virtual_gamepad:
            try:
                self.virtual_gamepad.reset()
                self.virtual_gamepad.update()
            except Exception as e:
                self._drop_virtual_gamepad(e)

    def set_paused(self, paused: bool):
        """Pauses or resumes all outputs; HID input keeps being read for diagnostics."""
        paused = bool(paused)
        with self._write_lock:
            if paused == self.paused:
                return
            self.paused = paused
            self.keyboard_emulator.set_enabled(not paused)
            if paused:
                self._neutralize_virtual_gamepad()
        if paused:
            self.reset_effects()

    def _select_steering(self, gyro_steer: float, stick_x: float) -> float:
        """Picks gyro or stick steering, cross-fading above the override threshold."""
        if not self.gyro.enabled:
            return stick_x
        if not self.gyro.stick_override:
            return gyro_steer
        # A full physical deflection reads 127/128 to the right, so the fade must end before that
        end = min(self.gyro.stick_override_threshold + 0.15, 0.99)
        start = min(self.gyro.stick_override_threshold, end - 0.01)
        weight = max(0.0, min(1.0, (abs(stick_x) - start) / (end - start)))
        return gyro_steer + (stick_x - gyro_steer) * weight

    def _sync_gamepad(
        self,
        steer_x: float,
        phys_lx: float,
        phys_ly: float,
        phys_rx: float,
        phys_ry: float,
        l2_norm: float,
        r2_norm: float,
        b0: int,
        b1: int,
        b2: int
    ):
        """Synchronizes controller inputs, stick overrides, and triggers to virtual controller (Xbox 360 or DS4)."""
        if not self.virtual_gamepad:
            return

        final_steer = self._select_steering(steer_x, phys_lx)

        # Check which buttons are bound to keyboard keys so they can be blocked on virtual gamepad
        bound_buttons = self.keyboard_emulator.get_bound_buttons() if self.keyboard_emulator else set()
        v_l2 = 0.0 if "l2" in bound_buttons else l2_norm
        v_r2 = 0.0 if "r2" in bound_buttons else r2_norm

        # 1. DirectInput (Virtual DualShock 4)
        if HAS_VGAMEPAD and vg and isinstance(self.virtual_gamepad, vg.VDS4Gamepad):
            # DS4 reports use 0 for stick up, opposite to XInput
            self.virtual_gamepad.left_joystick_float(x_value_float=final_steer, y_value_float=-phys_ly)
            self.virtual_gamepad.right_joystick_float(x_value_float=phys_rx, y_value_float=-phys_ry)
            self.virtual_gamepad.left_trigger_float(value_float=v_l2)
            self.virtual_gamepad.right_trigger_float(value_float=v_r2)

            dpad = b0 & 0x0F
            eff_up = (dpad in (0, 1, 7)) and ("dpad_up" not in bound_buttons)
            eff_right = (dpad in (1, 2, 3)) and ("dpad_right" not in bound_buttons)
            eff_down = (dpad in (3, 4, 5)) and ("dpad_down" not in bound_buttons)
            eff_left = (dpad in (5, 6, 7)) and ("dpad_left" not in bound_buttons)

            if eff_up and eff_right:
                dpad_dir = vg.DS4_DPAD_DIRECTIONS.DS4_BUTTON_DPAD_NORTHEAST
            elif eff_down and eff_right:
                dpad_dir = vg.DS4_DPAD_DIRECTIONS.DS4_BUTTON_DPAD_SOUTHEAST
            elif eff_down and eff_left:
                dpad_dir = vg.DS4_DPAD_DIRECTIONS.DS4_BUTTON_DPAD_SOUTHWEST
            elif eff_up and eff_left:
                dpad_dir = vg.DS4_DPAD_DIRECTIONS.DS4_BUTTON_DPAD_NORTHWEST
            elif eff_up:
                dpad_dir = vg.DS4_DPAD_DIRECTIONS.DS4_BUTTON_DPAD_NORTH
            elif eff_right:
                dpad_dir = vg.DS4_DPAD_DIRECTIONS.DS4_BUTTON_DPAD_EAST
            elif eff_down:
                dpad_dir = vg.DS4_DPAD_DIRECTIONS.DS4_BUTTON_DPAD_SOUTH
            elif eff_left:
                dpad_dir = vg.DS4_DPAD_DIRECTIONS.DS4_BUTTON_DPAD_WEST
            else:
                dpad_dir = vg.DS4_DPAD_DIRECTIONS.DS4_BUTTON_DPAD_NONE

            self.virtual_gamepad.directional_pad(direction=dpad_dir)

            ds4_btn_map = [
                (bool(b0 & 0x10) and "square" not in bound_buttons, vg.DS4_BUTTONS.DS4_BUTTON_SQUARE),
                (bool(b0 & 0x20) and "cross" not in bound_buttons, vg.DS4_BUTTONS.DS4_BUTTON_CROSS),
                (bool(b0 & 0x40) and "circle" not in bound_buttons, vg.DS4_BUTTONS.DS4_BUTTON_CIRCLE),
                (bool(b0 & 0x80) and "triangle" not in bound_buttons, vg.DS4_BUTTONS.DS4_BUTTON_TRIANGLE),
                (bool(b1 & 0x01) and "l1" not in bound_buttons, vg.DS4_BUTTONS.DS4_BUTTON_SHOULDER_LEFT),
                (bool(b1 & 0x02) and "r1" not in bound_buttons, vg.DS4_BUTTONS.DS4_BUTTON_SHOULDER_RIGHT),
                (bool(b1 & 0x10) and "share" not in bound_buttons, vg.DS4_BUTTONS.DS4_BUTTON_SHARE),
                (bool(b1 & 0x20) and "options" not in bound_buttons, vg.DS4_BUTTONS.DS4_BUTTON_OPTIONS),
                (bool(b1 & 0x40) and "l3" not in bound_buttons, vg.DS4_BUTTONS.DS4_BUTTON_THUMB_LEFT),
                (bool(b1 & 0x80) and "r3" not in bound_buttons, vg.DS4_BUTTONS.DS4_BUTTON_THUMB_RIGHT),
            ]
            for is_pressed, btn in ds4_btn_map:
                if is_pressed:
                    self.virtual_gamepad.press_button(button=btn)
                else:
                    self.virtual_gamepad.release_button(button=btn)

            if bool(b2 & 0x01) and "ps" not in bound_buttons:
                self.virtual_gamepad.press_special_button(special_button=vg.DS4_SPECIAL_BUTTONS.DS4_SPECIAL_BUTTON_PS)
            else:
                self.virtual_gamepad.release_special_button(special_button=vg.DS4_SPECIAL_BUTTONS.DS4_SPECIAL_BUTTON_PS)

            if bool(b2 & 0x02) and "touchpad" not in bound_buttons:
                self.virtual_gamepad.press_special_button(special_button=vg.DS4_SPECIAL_BUTTONS.DS4_SPECIAL_BUTTON_TOUCHPAD)
            else:
                self.virtual_gamepad.release_special_button(special_button=vg.DS4_SPECIAL_BUTTONS.DS4_SPECIAL_BUTTON_TOUCHPAD)

            self.virtual_gamepad.update()
            return

        # 2. XInput (Virtual Xbox 360 Gamepad)
        self.virtual_gamepad.left_joystick_float(x_value_float=final_steer, y_value_float=phys_ly)
        self.virtual_gamepad.right_joystick_float(x_value_float=phys_rx, y_value_float=phys_ry)
        self.virtual_gamepad.left_trigger_float(value_float=v_l2)
        self.virtual_gamepad.right_trigger_float(value_float=v_r2)

        dpad = b0 & 0x0F
        btn_map = [
            ((dpad in (0, 1, 7)) and "dpad_up" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP),
            ((dpad in (3, 4, 5)) and "dpad_down" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN),
            ((dpad in (5, 6, 7)) and "dpad_left" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT),
            ((dpad in (1, 2, 3)) and "dpad_right" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT),
            (bool(b0 & 0x20) and "cross" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_A),
            (bool(b0 & 0x40) and "circle" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_B),
            (bool(b0 & 0x10) and "square" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_X),
            (bool(b0 & 0x80) and "triangle" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_Y),
            (bool(b1 & 0x01) and "l1" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER),
            (bool(b1 & 0x02) and "r1" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER),
            (bool(b1 & 0x10) and "share" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK),
            (bool(b1 & 0x20) and "options" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_START),
            (bool(b1 & 0x40) and "l3" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB),
            (bool(b1 & 0x80) and "r3" not in bound_buttons, vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_THUMB),
        ]

        for is_pressed, btn in btn_map:
            if is_pressed:
                self.virtual_gamepad.press_button(button=btn)
            else:
                self.virtual_gamepad.release_button(button=btn)

        self.virtual_gamepad.update()

    def find_devices(self) -> list:
        """Enumerates and ranks connected DualSense / DualSense Edge controllers by connection quality."""
        devices = hid.enumerate(SONY_VID, 0)
        candidates = []
        for d in devices:
            pid = d.get('product_id', 0)
            if pid not in SUPPORTED_PIDS:
                continue
            path = d.get('path', b'')
            name = d.get('product_string', 'DualSense Wireless Controller')
            is_edge = (pid == DUALSENSE_EDGE_PID)
            usage_page = d.get('usage_page', 0)
            usage = d.get('usage', 0)
            interface_num = d.get('interface_number', -1)

            path_str = path.decode('latin-1', errors='ignore').lower()
            is_bt = ('bth' in path_str) or ('bluetooth' in path_str) or (interface_num == -1)
            conn_type = CONN_BT if is_bt else CONN_USB

            score = 0
            if not is_bt:
                if (usage_page == 1 and usage == 5) or interface_num == 3 or ('mi_03' in path_str):
                    score = 10
                elif interface_num >= 0:
                    score = 3
                else:
                    score = 1
            else:
                if usage_page == 1 and usage == 5:
                    score = 10
                elif usage_page == 0:
                    score = 8
                else:
                    score = 4

            candidates.append((score, path, conn_type, name, is_edge))

        candidates.sort(key=lambda c: c[0], reverse=True)
        return [(path, conn_type, name, is_edge) for _, path, conn_type, name, is_edge in candidates]

    @staticmethod
    def _notify(callback, name: str):
        """Runs a user callback; must be called without the connection lock."""
        if callback:
            try:
                callback()
            except Exception as ex:
                logger.debug(f"Error in {name} hook: {ex}")

    def connect(self) -> bool:
        """Opens HID connection to the highest-priority DualSense device candidate (no-op if connected)."""
        with self._write_lock:
            if self.dev:
                return True
            was_connected = self.conn_type != CONN_DISCONNECTED
            connected = any(self._open_candidate(*candidate) for candidate in self.find_devices())
            if not connected:
                self.conn_type = CONN_DISCONNECTED
                self.product_name = "Not Connected"
        if connected or was_connected:
            self._notify(self.on_state_change, "on_state_change")
        return connected

    def _open_candidate(self, path: bytes, conn_type: int, name: str, is_edge: bool) -> bool:
        """Opens one HID device and prepares it for use. Requires the connection lock."""
        dev = None
        try:
            dev = hid.device()
            dev.open_path(path)
            # Reads happen under the connection lock, so they must never block
            dev.set_nonblocking(True)

            # If Bluetooth, request feature report 0x05 to switch firmware into full 0x31 report mode with live IMU/triggers
            if conn_type == CONN_BT:
                try:
                    dev.get_feature_report(0x05, 64)
                    logger.info("Activated full 0x31 report mode over Bluetooth via feature report 0x05.")
                except Exception as ex:
                    logger.debug(f"Could not request BT feature report 0x05: {ex}")

            self.dev = dev
            self.device_path = path
            self.conn_type = conn_type
            self.product_name = name
            self.is_edge = is_edge
            self._clear_effect_state()
            if not self._transmit_report():
                raise OSError("initial output report failed")
        except Exception as e:
            logger.debug(f"Could not open device candidate {path}: {e}")
            self.dev = None
            self.device_path = None
            if dev is not None:
                try:
                    dev.close()
                except Exception:
                    pass
            return False

        self.gyro.reset()
        self._ensure_virtual_gamepad()
        logger.info(f"Connected to {name} via {'Bluetooth' if conn_type == CONN_BT else 'USB'}")
        return True

    def disconnect(self, reset: bool = True):
        """Resets controller state and closes HID handle."""
        self._disconnect(reset)

    def _disconnect(self, reset: bool, only_dev=None):
        """Closes the connection; with only_dev, does nothing if another handle has replaced it."""
        with self._write_lock:
            if only_dev is not None and self.dev is not only_dev:
                return
            if self.dev:
                if reset:
                    self._clear_effect_state()
                    self._transmit_report()
                try:
                    self.dev.close()
                except Exception:
                    pass
                self.dev = None
            with self.lock:
                self.motor_left = 0
                self.motor_right = 0
            self._neutralize_virtual_gamepad()
            self.device_path = None
            self.conn_type = CONN_DISCONNECTED
            self.product_name = "Not Connected"
            self.keyboard_emulator.release_all()
            self.button_states = dict.fromkeys(BUTTON_NAMES, False)
            self.game_rumble_left = 0.0
            self.game_rumble_right = 0.0
        self._notify(self.on_state_change, "on_state_change")
        self._notify(self.on_disconnect, "on_disconnect")

    def set_left_trigger(self, mode: int, start_pos: int, strength: int, freq: int = 0):
        """Updates left adaptive trigger profile."""
        with self.lock:
            self.left_trigger_data = build_trigger_bytes(mode, start_pos, strength, freq)
            if mode > 0 or strength > 0:
                self.last_telemetry_time = time.time()
                self.telemetry_active = True

    def set_right_trigger(self, mode: int, start_pos: int, strength: int, freq: int = 0):
        """Updates right adaptive trigger profile."""
        with self.lock:
            self.right_trigger_data = build_trigger_bytes(mode, start_pos, strength, freq)
            if mode > 0 or strength > 0:
                self.last_telemetry_time = time.time()
                self.telemetry_active = True

    def set_led(self, r: int, g: int, b: int):
        """Sets target RGB color for touchpad lightbar."""
        with self.lock:
            self.target_rgb = (float(max(0, min(255, int(r)))),
                               float(max(0, min(255, int(g)))),
                               float(max(0, min(255, int(b)))))

    def set_player_leds(self, mask: int):
        """Sets player indicator LEDs bitmask (5 LEDs below touchpad)."""
        with self.lock:
            self.player_leds = int(mask) & 0x1F

    def set_rumble(self, left: int, right: int):
        """ERM rumble stub (disabled in favor of audio voice coil haptics)."""
        with self.lock:
            # Standard ERM rumble disabled in favor of audio-based HD haptics
            self.motor_left = 0
            self.motor_right = 0
            if left > 0 or right > 0:
                self.last_telemetry_time = time.time()
                self.telemetry_active = True

    def touch_telemetry(self):
        """Signals active telemetry flow to reset watchdog."""
        self.last_telemetry_time = time.time()
        self.telemetry_active = True

    def _clear_effect_state(self):
        """Zeroes trigger, rumble and LED state without sending it."""
        with self.lock:
            self.left_trigger_data = build_trigger_bytes(0, 0, 0)
            self.right_trigger_data = build_trigger_bytes(0, 0, 0)
            self.motor_left = 0
            self.motor_right = 0
            self.target_rgb = (0.0, 0.0, 0.0)
            self.current_rgb = (0.0, 0.0, 0.0)
            self.led_rgb = (0, 0, 0)
            self.player_leds = 0

    def reset_effects(self):
        """Clears all trigger resistance and LED effects."""
        self._clear_effect_state()
        self._write_report()

    def _write_report(self) -> bool:
        """
        Sends HID output report to controller.
        A failed write closes the connection.
        """
        with self._write_lock:
            dev = self.dev
            if not dev:
                return False
            ok = self._transmit_report()
        if not ok:
            self._disconnect(reset=False, only_dev=dev)
        return ok

    def _transmit_report(self) -> bool:
        """
        Builds and writes the output report. Requires the connection lock and an open device.
        Uses report ID 0x02 (48 bytes) on USB, or report ID 0x31 (78 bytes + CRC32) on Bluetooth.
        """
        with self.lock:
            lt = list(self.left_trigger_data)
            rt = list(self.right_trigger_data)
            ml = self.motor_left if self.enable_rumble else 0
            mr = self.motor_right if self.enable_rumble else 0
            rgb = self.led_rgb if self.enable_rgb else (0, 0, 0)
            pled = self.player_leds if self.enable_player_leds else 0

        try:
            valid_flag0 = 0x04 | 0x08
            if self.enable_rumble:
                valid_flag0 |= 0x01 | 0x02
            valid_flag1 = 0x04 | 0x10  # Lightbar and player LEDs only: 0x01/0x02 would take over the mic mute

            if self.conn_type == CONN_USB:
                report = [0] * 48
                report[0] = 0x02
                report[1] = valid_flag0
                report[2] = valid_flag1
                report[3] = mr
                report[4] = ml
                report[11:22] = rt
                report[22:33] = lt
                report[44] = pled
                report[45] = rgb[0]
                report[46] = rgb[1]
                report[47] = rgb[2]

            elif self.conn_type == CONN_BT:
                report = [0] * 78
                report[0] = 0x31
                report[1] = self._bt_output_seq << 4
                report[2] = 0x10
                self._bt_output_seq = (self._bt_output_seq + 1) & 0x0F
                report[3] = valid_flag0
                report[4] = valid_flag1
                report[5] = mr
                report[6] = ml
                report[13:24] = rt
                report[24:35] = lt
                report[46] = pled
                report[47] = rgb[0]
                report[48] = rgb[1]
                report[49] = rgb[2]

                crc = _compute_bt_crc(report)
                report[74] = crc & 0xFF
                report[75] = (crc >> 8) & 0xFF
                report[76] = (crc >> 16) & 0xFF
                report[77] = (crc >> 24) & 0xFF

            else:
                return False

            if self.dev.write(bytes(report)) <= 0:
                logger.warning("HID write returned error; disconnecting device")
                return False
            self.packets_sent += 1
            return True

        except Exception as e:
            logger.warning(f"HID write failed: {e}")
            return False

    send_output_report = _write_report

    def start(self):
        """Starts background HID I/O polling thread."""
        if self.running:
            return
        self.running = True
        self.worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self.worker_thread.start()

    def stop(self):
        """Stops I/O polling, releases HID devices, and destroys virtual gamepad."""
        self.running = False
        with self.lock:
            self.motor_left = 0
            self.motor_right = 0
        if self.worker_thread:
            self.worker_thread.join(timeout=1.0)
        self.disconnect(reset=True)
        with self._write_lock:
            self.virtual_gamepad = None
            self.virtual_gamepad_active = False

    def _handle_input_report(self, data):
        """Decodes one HID input report and dispatches it. Requires the connection lock."""
        report_id = data[0]
        if self.conn_type == CONN_BT:
            if report_id != 0x31:
                # Basic 0x01 reports have another layout and no IMU: ask for full 0x31 reports instead
                now = time.monotonic()
                if now - self._last_bt_poke > 1.0:
                    self._last_bt_poke = now
                    try:
                        self.dev.get_feature_report(0x05, 64)
                    except Exception:
                        pass
                return
            offset = 2
        elif report_id == 0x01:
            offset = 1
        else:
            return

        motion_offset = offset + 15
        if len(data) < motion_offset + 12:
            return

        raw_bytes = bytes(data)
        gx, gy, gz, ax, ay, az = struct.unpack_from('<hhhhhh', raw_bytes, motion_offset)

        phys_lx = (data[offset] - 128) / 128.0
        phys_ly = -((data[offset + 1] - 128) / 128.0)
        phys_rx = (data[offset + 2] - 128) / 128.0
        phys_ry = -((data[offset + 3] - 128) / 128.0)
        raw_l2 = data[offset + 4] / 255.0
        raw_r2 = data[offset + 5] / 255.0

        # Non-linear gamma curve modeling progressive pedal resistance
        l2_norm = raw_l2 ** self.brake_gamma
        r2_norm = raw_r2 ** self.throttle_gamma
        self.last_l2 = l2_norm
        self.last_r2 = r2_norm

        # Save raw states for Diagnostics
        self.state_l2 = raw_l2
        self.state_r2 = raw_r2
        self.state_ax = ax
        self.state_ay = ay
        self.state_az = az
        self.state_gx = gx
        self.state_gy = gy
        self.state_gz = gz

        b0 = data[offset + 7]
        b1 = data[offset + 8]
        b2 = data[offset + 9]
        touchpad_click = bool(b2 & 0x02) and not self.keyboard_emulator.is_bound("touchpad")

        steer_x = self.gyro.process_imu(
            ax_raw=ax, ay_raw=ay, az_raw=az,
            gx_raw=gx, gy_raw=gy, gz_raw=gz,
            speed_kmh=self.speed_kmh,
            touchpad_clicked=touchpad_click
        )

        if not self.paused:
            if self.virtual_gamepad is None:
                self._ensure_virtual_gamepad()
            if self.virtual_gamepad:
                try:
                    self._sync_gamepad(
                        steer_x, phys_lx, phys_ly, phys_rx, phys_ry,
                        l2_norm, r2_norm, b0, b1, b2
                    )
                    self._pad_failure_logged = False
                except Exception as e:
                    self._drop_virtual_gamepad(e)

        # Process keyboard bindings
        dpad = b0 & 0x0F
        new_states = {
            "dpad_up": dpad in (0, 1, 7),
            "dpad_right": dpad in (1, 2, 3),
            "dpad_down": dpad in (3, 4, 5),
            "dpad_left": dpad in (5, 6, 7),
            "square": bool(b0 & 0x10),
            "cross": bool(b0 & 0x20),
            "circle": bool(b0 & 0x40),
            "triangle": bool(b0 & 0x80),
            "l1": bool(b1 & 0x01),
            "r1": bool(b1 & 0x02),
            "l2": bool(b1 & 0x04),
            "r2": bool(b1 & 0x08),
            "share": bool(b1 & 0x10),
            "options": bool(b1 & 0x20),
            "l3": bool(b1 & 0x40),
            "r3": bool(b1 & 0x80),
            "ps": bool(b2 & 0x01),
            "touchpad": bool(b2 & 0x02),
            "mute": bool(b2 & 0x04)
        }

        for btn, is_pressed in new_states.items():
            if is_pressed and not self.button_states.get(btn, False):
                self.keyboard_emulator.press_button(btn)
            elif not is_pressed and self.button_states.get(btn, False):
                self.keyboard_emulator.release_button(btn)
        self.button_states = new_states

    def _worker_loop(self):
        """High-frequency (up to 250 Hz) HID read/write and virtual gamepad synchronization loop."""
        last_write_time = 0.0
        while self.running:
            try:
                now = time.time()
                if not self.dev and not self.connect():
                    time.sleep(0.5)
                    continue

                has_input = False
                with self._write_lock:
                    data = None
                    if self.dev:
                        try:
                            data = self.dev.read(128)
                        except Exception:
                            pass
                    if data:
                        has_input = True
                        self._handle_input_report(data)

                # Telemetry watchdog: clear active effects if no updates received within timeout
                if self.telemetry_active and (now - self.last_telemetry_time > self.watchdog_timeout):
                    self.telemetry_active = False
                    with self.lock:
                        self.left_trigger_data = build_trigger_bytes(0, 0, 0)
                        self.right_trigger_data = build_trigger_bytes(0, 0, 0)
                        self.motor_left = 0
                        self.motor_right = 0
                        self.target_rgb = (0.0, 0.0, 0.0)
                        self.player_leds = 0

                # Rate-limit HID output reports to ~60 Hz with EMA color smoothing
                if now - last_write_time >= 0.016:
                    with self.lock:
                        cr, cg, cb = self.current_rgb
                        tr, tg, tb = self.target_rgb
                        nr = cr + (tr - cr) * 0.25
                        ng = cg + (tg - cg) * 0.25
                        nb = cb + (tb - cb) * 0.25
                        self.current_rgb = (nr, ng, nb)
                        self.led_rgb = (int(round(nr)), int(round(ng)), int(round(nb)))

                    self._write_report()
                    last_write_time = now

                if not has_input:
                    time.sleep(0.001)

            except Exception as e:
                logger.error(f"Error in controller worker loop: {e}")
                self.disconnect(reset=False)
                time.sleep(0.5)
