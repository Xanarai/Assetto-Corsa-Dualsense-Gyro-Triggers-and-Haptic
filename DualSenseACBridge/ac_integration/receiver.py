"""
Telemetry receiver and adaptive trigger/haptic coordinator.
Listens for DualSenseXLink UDP instructions and polls Assetto Corsa shared memory
when running without an external telemetry relay.
"""

import errno
import ipaddress
import socket
import json
import sys
import time
import math
import colorsys
import threading
import logging
from typing import Optional, Callable
from ..controller.dualsense import DualSenseController, CONN_BT, CONN_DISCONNECTED
from .ac_shared_memory import ACSharedMemoryReader
from ..config import Config

logger = logging.getLogger("DualSenseACBridge.Receiver")

TICK_INTERVAL = 0.016
IDLE_INTERVAL = 0.25
PROCESS_SCAN_INTERVAL = 1.0
GAME_CLOSE_DELAY = 2.0
AUDIO_START_INTERVAL = 0.5
LOG_INTERVAL = 10.0
EFFECT_HOLD = 0.08
FAST_FLASH_INTERVAL = 0.0625
PIT_FLASH_INTERVAL = 0.5
# Longer gaps are a discontinuity: suspension/FFB derivatives across them would read as kerb hits.
MAX_FRAME_GAP = 0.1

MAX_PACKET_NUMBER = 1_000_000

# While a launcher is open the player is between sessions, not done with the game.
LAUNCHER_PROCESSES = ('assettocorsa.exe', 'content manager.exe', 'content manager safe.exe')

SLIP_LIMIT = 0.15
GEAR_REVERSE_LEDS = 0b00100

_PORT_IN_USE_ERRNOS = (10048, 10013, errno.EADDRINUSE, errno.EACCES)
_BAD_ADDRESS_ERRNOS = (10049, errno.EADDRNOTAVAIL)


def _number(value, low: float, high: float):
    """Validates a JSON number and clamps it to [low, high]. Raises ValueError if it is not a sane number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"expected a number, got {type(value).__name__}")
    # The comparison is also False for NaN
    if not -MAX_PACKET_NUMBER <= value <= MAX_PACKET_NUMBER:
        raise ValueError("number is not finite or absurdly large")
    return max(low, min(high, value))


def _gear_led_mask(gear: int) -> int:
    """Maps the AC gear (0=R, 1=N, 2=1st, ...) to the 5-bit player LED mask (bit 0 = leftmost)."""
    if gear == 0:
        return GEAR_REVERSE_LEDS
    return (1 << max(0, min(5, gear - 1))) - 1


class TelemetryReceiver:
    """Coordinates telemetry reception, adaptive trigger effects, and audio haptics dispatch."""

    def __init__(self, controller: DualSenseController, host: str = "127.0.0.1", port: int = 6969):
        self.controller = controller
        self.host = host
        self.port = port
        self.sock: Optional[socket.socket] = None
        self.running = False
        self.thread: Optional[threading.Thread] = None

        self.sm = ACSharedMemoryReader()
        self.sm_thread: Optional[threading.Thread] = None
        self.flash_timer: float = 0.0
        self.flash_level: bool = True

        cfg = Config()

        self.left_trigger_scale: float = float(cfg.get("left_trigger_scale", 1.0))
        self.right_trigger_scale: float = float(cfg.get("right_trigger_scale", 1.0))
        self.brake_wall_pos: int = int(cfg.get("brake_wall_pos", 7))
        self.brake_wall_force: int = int(cfg.get("brake_wall_force", 6))
        self.throttle_spring_force: int = int(cfg.get("throttle_spring_force", 3))
        self.rgb_brightness_scale: float = float(cfg.get("rgb_brightness_scale", 1.0))
        self.enable_triggers: bool = bool(cfg.get("enable_triggers", True))
        self.enable_abs_vibration: bool = bool(cfg.get("enable_abs_vibration", True))
        self.enable_rgb: bool = bool(cfg.get("enable_rgb", True))
        self.enable_player_leds: bool = bool(cfg.get("enable_player_leds", True))
        self.enable_audio_haptics: bool = bool(cfg.get("enable_audio_haptics", True))

        from ..haptics import HapticTelemetryProcessor, HapticAudioEngine
        self.haptic_processor = HapticTelemetryProcessor()
        self.audio_engine = HapticAudioEngine()

        if hasattr(self.controller, "on_disconnect"):
            self.controller.on_disconnect = self._on_controller_disconnected

        self.haptic_processor.master_gain = float(cfg.get("haptic_master_gain", 1.0))
        self.haptic_processor.kerb_gain = float(cfg.get("haptic_kerb_gain", 1.0))
        self.haptic_processor.lockup_gain = float(cfg.get("haptic_lockup_gain", 1.0))
        self.haptic_processor.drift_gain = float(cfg.get("haptic_drift_gain", 0.85))
        self.haptic_processor.gearshift_gain = float(cfg.get("haptic_gearshift_gain", 0.8))
        self.haptic_processor.ffb_gain = float(cfg.get("haptic_ffb_gain", 1.0))

        self.packet_count: int = 0
        self.packets_per_second: float = 0.0
        self.last_packet_time: float = 0.0
        self.last_udp_packet_time: float = 0.0
        self.is_game_active: bool = False
        self.last_lt_info = {"mode": 0, "strength": 0, "freq": 0}
        self.last_rt_info = {"mode": 0, "strength": 0, "freq": 0}
        self.last_rgb = (0, 0, 0)
        self.last_player_leds = 0

        self.is_testing = False
        self._fps_count = 0
        self._fps_timer = time.time()
        self.on_telemetry_updated: Optional[Callable] = None

        self.auto_exit_on_game_close: bool = bool(cfg.get("auto_exit_on_game_close", True))
        self.on_game_closed: Optional[Callable] = None
        self._last_process_check_time: float = 0.0
        self._last_process_alive: bool = False
        self._last_sim_alive: bool = False
        self._last_scan_ok: bool = True

        # Debounced process state, written by the process monitor and read by the telemetry loop
        self.process_thread: Optional[threading.Thread] = None
        self._sim_running: bool = False
        self._ac_running: bool = False
        self._sim_misses: int = 0
        self._ac_misses: int = 0
        self._ac_closed_since: Optional[float] = None
        self._game_seen: bool = False

        self.start_error: str = ""
        self.start_error_kind: str = ""

        self._stop_event = threading.Event()
        # Serializes effect output between the UDP thread, the telemetry thread and pausing
        self._dispatch_lock = threading.RLock()
        self._paused: bool = False
        self._log_state: dict = {}

        self._audio_lock = threading.Lock()
        self._audio_starting: bool = False
        self._audio_stop_pending: bool = False
        self._audio_shut_down: bool = False
        self._last_audio_request: float = -math.inf

        self._effects_live: bool = False
        self._last_tick: Optional[float] = None
        self._brake_hold: float = 0.0
        self._traction_hold: float = 0.0
        self._last_physics_packet: Optional[int] = None
        self._last_haptic_state = None
        self._physics_dt: float = 0.0

    @property
    def paused(self) -> bool:
        """While True, packets are ignored, no effects are produced and audio is not started."""
        return self._paused

    @paused.setter
    def paused(self, value: bool):
        with self._dispatch_lock:
            value = bool(value)
            if value and not self._paused:
                self._clear_effects()
            self._paused = value

    def _log_limited(self, key: str, message: str):
        """Logs a warning at most once per LOG_INTERVAL for each key."""
        now = time.perf_counter()
        last, suppressed = self._log_state.get(key, (-math.inf, 0))
        if now - last < LOG_INTERVAL:
            self._log_state[key] = (last, suppressed + 1)
            return
        self._log_state[key] = (now, 0)
        logger.warning(message + (f" ({suppressed} similar suppressed)" if suppressed else ""))

    def _check_ac_processes(self) -> tuple[bool, bool]:
        """
        Checks whether Assetto Corsa simulation (acs.exe / acs_x86.exe)
        and/or a launcher (assettocorsa.exe, Content Manager) are running (cached for 0.5s).
        Returns (sim_alive, any_ac_alive). A failed scan keeps the previous result.
        """
        now = time.monotonic()
        if (now - self._last_process_check_time) < 0.5:
            return getattr(self, "_last_sim_alive", False), self._last_process_alive
        self._last_process_check_time = now

        sim_alive = False
        any_ac_alive = False
        try:
            import psutil
            for p in psutil.process_iter(['name']):
                try:
                    name = p.info['name']
                    if name:
                        nl = name.lower()
                        if nl in ('acs.exe', 'acs_x86.exe'):
                            sim_alive = True
                            any_ac_alive = True
                        elif nl in LAUNCHER_PROCESSES:
                            any_ac_alive = True
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except Exception as e:
            self._last_scan_ok = False
            logger.debug(f"Process scan failed: {e}")
            return self._last_sim_alive, self._last_process_alive

        self._last_scan_ok = True
        self._last_sim_alive = sim_alive
        self._last_process_alive = any_ac_alive
        return sim_alive, any_ac_alive

    def _is_ac_process_alive(self) -> bool:
        """Checks whether any Assetto Corsa process instance is running."""
        _, any_alive = self._check_ac_processes()
        return any_alive

    def _is_ac_sim_alive(self) -> bool:
        """Checks whether an Assetto Corsa physics/simulation engine instance is running."""
        sim_alive, _ = self._check_ac_processes()
        return sim_alive

    def _poll_processes(self):
        """Scans processes once; the game counts as closed only after two consecutive negative scans."""
        sim_alive, ac_alive = self._check_ac_processes()
        if not self._last_scan_ok:
            return

        if sim_alive:
            self._sim_misses = 0
            self._sim_running = True
            self._game_seen = True
        else:
            self._sim_misses += 1
            if self._sim_misses >= 2:
                self._sim_running = False

        if ac_alive:
            self._ac_misses = 0
            self._ac_closed_since = None
            self._ac_running = True
        else:
            if self._ac_closed_since is None:
                self._ac_closed_since = time.perf_counter()
            self._ac_misses += 1
            if self._ac_misses >= 2:
                self._ac_running = False

    def _process_loop(self, stop: threading.Event):
        """Slow background process monitor (a full scan is too expensive for the telemetry loop)."""
        while self.running and not stop.is_set():
            try:
                self._poll_processes()
            except Exception as e:
                logger.debug(f"Process monitor error: {e}")
            stop.wait(PROCESS_SCAN_INTERVAL)

    def _start_failed(self, kind: str, message: str) -> bool:
        self.start_error_kind = kind
        self.start_error = message
        self.running = False
        self._stop_event.set()
        if self.sock:
            self.sock.close()
            self.sock = None
        logger.warning(message)
        return False

    def start(self) -> bool:
        """Starts UDP socket listener and shared memory background polling threads."""
        if self.running:
            return True
        self.start_error = ""
        self.start_error_kind = ""
        if any(t and t.is_alive() for t in (self.thread, self.sm_thread)):
            return self._start_failed("other", "Previous telemetry threads are still stopping.")

        address = f"{self.host}:{self.port}"
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            if sys.platform == "win32":
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            self.sock.settimeout(0.5)
            self.sock.bind((self.host, self.port))
            bound_host = self.sock.getsockname()[0]
        except (socket.gaierror, TypeError, ValueError, OverflowError) as e:
            return self._start_failed("bad_address", f"Invalid UDP address {address}: {e}")
        except OSError as e:
            if e.errno in _PORT_IN_USE_ERRNOS:
                return self._start_failed("port_in_use", f"UDP port {self.port} is already in use: {e}")
            if e.errno in _BAD_ADDRESS_ERRNOS:
                return self._start_failed("bad_address", f"UDP address {address} is not available on this computer: {e}")
            return self._start_failed("other", f"Could not open UDP socket {address}: {e}")

        if not ipaddress.ip_address(bound_host).is_loopback:
            logger.warning(
                f"UDP receiver is bound to non-loopback address {bound_host}: the telemetry feed is "
                "unauthenticated, so any device on the network can control the controller effects."
            )

        if self._audio_shut_down:
            from ..haptics import HapticAudioEngine
            self.audio_engine = HapticAudioEngine()
            self._audio_shut_down = False

        self._sim_running = self._ac_running = self._game_seen = False
        self._sim_misses = self._ac_misses = 0
        self._ac_closed_since = None

        self._stop_event = threading.Event()
        self.running = True
        try:
            self.thread = threading.Thread(target=self._listen_loop, daemon=True)
            self.sm_thread = threading.Thread(target=self._sm_loop, daemon=True)
            self.thread.start()
            self.sm_thread.start()
        except RuntimeError as e:
            self._start_failed("other", f"Could not start telemetry threads: {e}")
            self.stop()
            return False
        logger.info(f"UDP Receiver listening on {address}")
        self._request_audio_start()
        return True

    def stop(self):
        """Stops worker threads, then releases memory mappings and audio. Safe to call from those threads."""
        self._stop_event.set()
        self.running = False

        sock, self.sock = self.sock, None
        if sock:
            try:
                sock.close()
            except Exception:
                pass

        # The telemetry thread starts the process monitor, so it has to be joined first.
        for name in ("thread", "sm_thread", "process_thread"):
            worker = getattr(self, name)
            if worker is None or worker is threading.current_thread():
                continue
            if worker.ident is not None:
                worker.join(timeout=1.0)
            if not worker.is_alive():
                setattr(self, name, None)

        # A telemetry thread that is still busy may be reading the mapping; it closes it on exit instead.
        if self.sm_thread is None or self.sm_thread is threading.current_thread():
            self.sm.close()
            self._clear_effects()

        self._audio_shut_down = True
        self.audio_engine.shutdown()

    def _clear_effects(self):
        """Resets controller effects, audio layers and all state derived from telemetry."""
        self._effects_live = False
        self.is_game_active = False
        self.controller.reset_effects()
        self.controller.set_rumble(0, 0)
        self.controller.speed_kmh = 0.0
        self.last_lt_info = {"mode": 0, "strength": 0, "freq": 0}
        self.last_rt_info = {"mode": 0, "strength": 0, "freq": 0}
        self.last_rgb = (0, 0, 0)
        self.last_player_leds = 0
        self.packets_per_second = 0.0
        self.flash_timer = 0.0
        self.flash_level = True
        self._brake_hold = 0.0
        self._traction_hold = 0.0
        self._reset_haptics()
        self.audio_engine.stop_all()

    def _reset_haptics(self):
        """Drops telemetry history so the first frame after a gap has no derivative spikes."""
        self.haptic_processor.reset()
        self._last_physics_packet = None
        self._last_haptic_state = None
        self._physics_dt = 0.0

    def _request_audio_start(self):
        """Starts or recovers the audio stream in the background: opening it can block for about a second."""
        if not self.enable_audio_haptics or self._paused or self._stop_event.is_set():
            return
        # The haptic audio endpoint exists only over USB
        if self.controller.conn_type in (CONN_BT, CONN_DISCONNECTED):
            return
        with self._audio_lock:
            now = time.perf_counter()
            if self._audio_starting or now - self._last_audio_request < AUDIO_START_INTERVAL:
                return
            self._last_audio_request = now
            self._audio_starting = True
        try:
            threading.Thread(target=self._audio_start_worker, daemon=True).start()
        except RuntimeError as e:
            self._audio_starting = False
            self._log_limited("audio", f"Could not start audio worker: {e}")

    def _audio_start_worker(self):
        try:
            self.audio_engine.ensure_started()
        except Exception as e:
            self._log_limited("audio", f"Audio haptics start failed: {e}")
        with self._audio_lock:
            self._audio_starting = False
            stop_now = self._audio_stop_pending
            self._audio_stop_pending = False
        if stop_now:
            self._stop_audio_stream()

    def _stop_audio_stream(self):
        try:
            self.audio_engine.stop()
        except Exception as e:
            logger.debug(f"Error stopping audio engine on disconnect: {e}")

    def _on_controller_disconnected(self):
        """Cleanly stops haptic audio stream when controller disconnects, preventing glitched PortAudio handles."""
        logger.info("Controller disconnect event detected; resetting haptic audio engine.")
        with self._audio_lock:
            if self._audio_starting:
                # Waiting for the start would block the controller thread: let the worker undo it.
                self._audio_stop_pending = True
                return
        self._stop_audio_stream()

    def _listen_loop(self):
        """Worker loop receiving incoming UDP datagrams."""
        sock, stop = self.sock, self._stop_event
        while self.running and not stop.is_set():
            try:
                data, _ = sock.recvfrom(65535)
                if data:
                    self._handle_packet(data)
            except socket.timeout:
                continue
            except Exception as e:
                if self.running and not stop.is_set():
                    self._log_limited("udp", f"Error receiving UDP packet: {e}")
                    stop.wait(0.01)

    def _handle_packet(self, data: bytes):
        """Decodes JSON telemetry packet and dispatches DualSenseXLink instructions."""
        if self._paused:
            return
        try:
            payload = json.loads(data.decode("utf-8", errors="ignore"))
            instructions = payload["instructions"]
            if not isinstance(instructions, list):
                raise ValueError("instructions is not a list")
        except Exception as e:
            self._log_limited("packet", f"Ignoring malformed UDP packet: {type(e).__name__}")
            return

        applied = False
        with self._dispatch_lock:
            if self._paused or self._stop_event.is_set():
                return
            for inst in instructions:
                try:
                    applied = self._apply_instruction(inst) or applied
                except Exception as e:
                    self._log_limited("instruction", f"Ignoring invalid UDP instruction: {type(e).__name__}")
            if not applied:
                return
            self._effects_live = True
            self.controller.touch_telemetry()
            now = time.time()
            self.last_udp_packet_time = now
            self._count_packet(now)

        if self.on_telemetry_updated:
            self.on_telemetry_updated()

    def _count_packet(self, now: float):
        self.packet_count += 1
        self.last_packet_time = now
        self._fps_count += 1
        if now - self._fps_timer >= 1.0:
            self.packets_per_second = self._fps_count / (now - self._fps_timer)
            self._fps_count = 0
            self._fps_timer = now

    def _apply_instruction(self, inst: dict) -> bool:
        """Validates and applies one instruction. Returns False for unsupported types, raises if malformed."""
        itype = inst["type"]
        params = inst["parameters"]
        if isinstance(itype, bool) or not isinstance(itype, int):
            raise ValueError("instruction type is not an integer")
        if not isinstance(params, list):
            raise ValueError("parameters is not a list")

        # DualSenseXLink type 1: adaptive trigger command
        if itype == 1:
            trigger_side = params[1]
            mode = int(_number(params[2], 0, 255))
            start_pos = int(_number(params[3], 0, 255)) if len(params) > 3 else 0
            strength = _number(params[4], 0, 255) if len(params) > 4 else 0
            freq = int(_number(params[5], 0, 255)) if len(params) > 5 else 0
            if isinstance(trigger_side, bool) or trigger_side not in (1, 2):
                raise ValueError("unknown trigger side")

            if not self.enable_triggers:
                mode = 0
                strength = 0

            if trigger_side == 1:
                scaled_str = int(round(strength * self.left_trigger_scale))
                self.last_lt_info = {"mode": mode, "strength": scaled_str, "freq": freq}
                self.controller.set_left_trigger(mode, start_pos, scaled_str, freq)
            else:
                scaled_str = int(round(strength * self.right_trigger_scale))
                self.last_rt_info = {"mode": mode, "strength": scaled_str, "freq": freq}
                self.controller.set_right_trigger(mode, start_pos, scaled_str, freq)
            return True

        # DualSenseXLink type 2: RGB lightbar
        if itype == 2:
            rgb = tuple(int(round(_number(params[i], 0, 255) * self.rgb_brightness_scale)) for i in (1, 2, 3))
            if not self.enable_rgb:
                rgb = (0, 0, 0)
            self.last_rgb = rgb
            self.controller.set_led(*rgb)
            return True

        # DualSenseXLink type 3: player indicator LEDs bitmask
        if itype == 3:
            flags = params[1:6]
            if not flags:
                raise ValueError("no LED flags")
            mask = 0
            for i, flag in enumerate(flags):
                if flag if isinstance(flag, bool) else _number(flag, -1, 1):
                    mask |= (1 << i)
            if not self.enable_player_leds:
                mask = 0
            self.last_player_leds = mask
            self.controller.set_player_leds(mask)
            return True

        # DualSenseXLink type 4: discrete audio haptic amplitudes & frequencies
        if itype == 4:
            left_freq, right_freq = (float(_number(params[i], 0, 1000)) for i in (3, 4))
            gain = self.haptic_processor.master_gain
            left_amp, right_amp, abs_l, abs_r = (
                max(0.0, min(1.0, _number(params[i], 0.0, 1.0) * gain)) for i in (1, 2, 5, 6)
            )
            if self.enable_audio_haptics:
                self._request_audio_start()
                if self.audio_engine.is_active:
                    self.audio_engine.update_haptics(
                        left_amp=left_amp,
                        right_amp=right_amp,
                        left_freq=left_freq,
                        right_freq=right_freq,
                        abs_l=abs_l,
                        abs_r=abs_r,
                    )
            self.controller.set_rumble(0, 0)
            return True

        return False

    def _sm_loop(self):
        """Polls Assetto Corsa Shared Memory and supervises the game lifecycle."""
        stop = self._stop_event
        self._last_tick = None
        self.process_thread = threading.Thread(target=self._process_loop, args=(stop,), daemon=True)
        self.process_thread.start()
        try:
            while self.running and not stop.is_set():
                delay = TICK_INTERVAL
                try:
                    delay = self._sm_tick()
                except Exception as e:
                    self._log_limited("telemetry", f"Telemetry processing error: {type(e).__name__}: {e}")
                if stop.is_set():
                    break
                if delay > TICK_INTERVAL:
                    stop.wait(delay)
                else:
                    # Event.wait() rounds up to the 15.6 ms system tick, which would halve the update rate
                    time.sleep(delay)
        finally:
            self.sm.close()

    def _sm_tick(self) -> float:
        """Runs one telemetry iteration and returns the delay before the next one."""
        now = time.time()
        tick = time.perf_counter()
        dt = TICK_INTERVAL if self._last_tick is None else tick - self._last_tick
        self._last_tick = tick

        udp_recent = self.packet_count > 0 and 0.0 <= now - self.last_udp_packet_time < 0.20

        updated = False
        delay = IDLE_INTERVAL
        with self._dispatch_lock:
            if not self._paused:
                delay, updated = self._process_shared_memory(now, dt, udp_recent)

        if updated and self.on_telemetry_updated:
            self.on_telemetry_updated()

        if not udp_recent:
            self._check_game_closed()
        return delay

    def _check_game_closed(self):
        """Fires on_game_closed once per observed game session, after all AC processes have exited."""
        closed_since = self._ac_closed_since
        if not self._game_seen or self._ac_running or closed_since is None:
            return
        if time.perf_counter() - closed_since <= GAME_CLOSE_DELAY:
            return
        self._game_seen = False
        if self.on_game_closed is not None and self.auto_exit_on_game_close:
            logger.info("Assetto Corsa process exited. Auto-closing...")
            self.on_game_closed()

    def _process_shared_memory(self, now: float, dt: float, udp_recent: bool) -> tuple[float, bool]:
        """Reads one telemetry frame and applies it. Returns (delay before next frame, frame applied)."""
        sim_alive = self._sim_running
        if not sim_alive and self.sm.connected:
            self.sm.close()

        sm_running = sim_alive and self.sm.is_game_running()
        self.is_game_active = sm_running or udp_recent

        if not self.is_game_active:
            if self._effects_live:
                logger.debug("Assetto Corsa telemetry stopped. Resetting effects.")
                self._clear_effects()
            return (TICK_INTERVAL if sim_alive else IDLE_INTERVAL), False

        self._effects_live = True

        phys = self.sm.physics if sm_running else None
        if phys is None:
            # Direct UDP haptics have their own layer and must survive the absence of shared memory
            if self._last_haptic_state is not None:
                self._reset_haptics()
                self.controller.speed_kmh = 0.0
            self.audio_engine.stop_telemetry_layers()
            return TICK_INTERVAL, False

        self.controller.speed_kmh = float(phys.speedKmh)
        hap_state = self._update_haptic_state(phys, dt)

        if self.enable_audio_haptics:
            self._request_audio_start()
            if self.audio_engine.is_active and not self.is_testing:
                self.audio_engine.update_layers(**hap_state.audio_layers(self.haptic_processor.master_gain))

        self.controller.set_rumble(0, 0)

        if 0.0 <= now - self.last_udp_packet_time < 0.5:
            return TICK_INTERVAL, False

        locking = self._detect_lockup(phys, hap_state.slip_ratios)
        self._brake_hold = EFFECT_HOLD if locking else max(0.0, self._brake_hold - dt)
        spinning = self._detect_wheelspin(phys, hap_state.slip_ratios)
        self._traction_hold = EFFECT_HOLD if spinning else max(0.0, self._traction_hold - dt)

        self._apply_lights(phys, dt)
        self._apply_triggers(hap_state)

        self.controller.touch_telemetry()
        self._count_packet(now)
        return TICK_INTERVAL, True

    def _update_haptic_state(self, phys, dt: float):
        """Feeds each physics frame to the haptic processor exactly once, with the time since the previous one."""
        self._physics_dt += dt
        if self._last_haptic_state is not None and phys.packetId == self._last_physics_packet:
            return self._last_haptic_state

        if self._last_haptic_state is None:
            self._physics_dt = TICK_INTERVAL
        elif self._physics_dt > MAX_FRAME_GAP:
            self._reset_haptics()
            self._physics_dt = TICK_INTERVAL

        static = self.sm.static
        self._last_haptic_state = self.haptic_processor.process(
            phys,
            delta_t=self._physics_dt,
            in_kerb_l=self.controller.game_rumble_left,
            in_kerb_r=self.controller.game_rumble_right,
            tyre_radii=list(static.tyreRadius) if static else None,
        )
        self._last_physics_packet = phys.packetId
        self._physics_dt = 0.0
        return self._last_haptic_state

    @staticmethod
    def _detect_lockup(phys, slip_ratios) -> bool:
        """Detects a locking wheel under braking, independently of the audio gains."""
        if phys.speedKmh <= 3.0 or phys.brake <= 0.05:
            return False
        return min(slip_ratios) < -SLIP_LIMIT or min(phys.wheelSlip) < -SLIP_LIMIT

    @staticmethod
    def _detect_wheelspin(phys, slip_ratios) -> bool:
        """Detects driven wheels spinning faster than the car moves while on throttle and in gear."""
        # phys.tc, phys.clutch and the wheelSlip magnitude are not used: their semantics are undocumented
        if phys.gear == 1 or phys.gas <= 0.12:
            return False
        if max(slip_ratios) > SLIP_LIMIT:
            return True

        speeds = [abs(w) for w in phys.wheelAngularSpeed]
        front = (speeds[0] + speeds[1]) * 0.5
        rear = (speeds[2] + speeds[3]) * 0.5
        if phys.speedKmh < 5.0:
            # Slip ratios are undefined here; a rolling wheel turns at less than 6 rad/s
            return max(front, rear) > 12.0

        # A locked axle also makes the axles differ, so the faster one has to outrun the car
        if any(slip_ratios):
            if max(slip_ratios) < 0.05:
                return False
        elif phys.brake > 0.05:
            return False
        return abs(rear - front) > 0.16 * max(min(front, rear), 3.0)

    def _apply_lights(self, phys, dt: float):
        """Drives the lightbar (lockup, pit limiter, shift light) and the gear indicator LEDs."""
        rpm = phys.rpms
        max_rpm = self.sm.max_rpm
        if rpm > max_rpm:
            # Adaptive safety: if vehicle revs higher than reported static max RPM
            max_rpm = rpm
            self.sm.max_rpm = rpm
        rpm_percent = max(0.0, min(1.0, rpm / max_rpm))
        hue = max(0.0, min(0.33, 1.2 - (rpm_percent * 1.25)))

        graphics = self.sm.graphics
        in_pit = (graphics and graphics.isInPitLine == 1) or (phys.pitLimiterOn == 1)
        flash_interval = None
        if self._brake_hold > 0.0:
            hue = 0.0
            flash_interval = FAST_FLASH_INTERVAL
        elif in_pit:
            flash_interval = PIT_FLASH_INTERVAL
        elif rpm_percent > 0.96:
            flash_interval = FAST_FLASH_INTERVAL

        if flash_interval is None:
            self.flash_timer = 0.0
            self.flash_level = True
        else:
            self.flash_timer += dt
            if self.flash_timer > flash_interval:
                self.flash_level = not self.flash_level
                self.flash_timer = 0.0

        brightness = self.rgb_brightness_scale if self.flash_level else 0.0
        rgb = (0, 0, 0)
        if self.enable_rgb:
            rgb = tuple(int(c * 255) for c in colorsys.hsv_to_rgb(hue, 1.0, brightness))
        self.last_rgb = rgb
        self.controller.set_led(*rgb)

        mask = _gear_led_mask(phys.gear) if self.enable_player_leds else 0
        self.last_player_leds = mask
        self.controller.set_player_leds(mask)

    def _apply_triggers(self, hap_state):
        """Drives adaptive trigger resistance and vibration."""
        if not self.enable_triggers:
            self.controller.set_left_trigger(0, 0, 0)
            self.controller.set_right_trigger(0, 0, 0)
            self.last_lt_info = {"mode": 0, "strength": 0, "freq": 0}
            self.last_rt_info = {"mode": 0, "strength": 0, "freq": 0}
            return

        # 1. Brake (L2): progressive hydraulic pedal with threshold wall + ABS pulse + subtle kerb jolt
        # - Pre-wall travel: progressive resistance for trail-braking
        # - Wall position: tactile step preventing accidental wheel lockup
        # - ABS / Lockup: 24 Hz hydraulic pulse beyond wall
        wall_pos = max(5, min(8, self.brake_wall_pos))
        wall_force = max(3, min(7, self.brake_wall_force))

        if self.enable_abs_vibration and self._brake_hold > 0.0:
            # Hydraulic ABS pulse beyond threshold wall (24 Hz, strength 6)
            scaled_str = int(round(6 * self.left_trigger_scale))
            self.controller.set_left_trigger(17, wall_pos, scaled_str, 24)
            self.last_lt_info = {"mode": 17, "strength": scaled_str, "freq": 24}
        elif hap_state.kerb_l > 0.40:
            # Subtle kerb tactile shudder on left trigger
            scaled_str = max(1, int(round(2 * self.left_trigger_scale)))
            self.controller.set_left_trigger(17, wall_pos, scaled_str, 32)
            self.last_lt_info = {"mode": 17, "strength": scaled_str, "freq": 32}
        else:
            # Progressive hydraulic resistance up to threshold wall
            scaled_str = int(round(wall_force * self.left_trigger_scale))
            self.controller.set_left_trigger(13, wall_pos, scaled_str)
            self.last_lt_info = {"mode": 13, "strength": scaled_str, "freq": 0}

        # 2. Throttle (R2): progressive spring resistance + traction loss rumble (22 Hz) + subtle kerb jolt
        throttle_spring = max(1, min(6, self.throttle_spring_force))

        if self._traction_hold > 0.0:
            # Traction loss / wheelspin vibration (22 Hz)
            scaled_str = int(round(4 * self.right_trigger_scale))
            self.controller.set_right_trigger(17, 0, scaled_str, 22)
            self.last_rt_info = {"mode": 17, "strength": scaled_str, "freq": 22}
        elif hap_state.kerb_r > 0.40:
            # Subtle kerb tactile shudder on right trigger
            scaled_str = max(1, int(round(2 * self.right_trigger_scale)))
            self.controller.set_right_trigger(17, 0, scaled_str, 32)
            self.last_rt_info = {"mode": 17, "strength": scaled_str, "freq": 32}
        else:
            # Progressive throttle pedal resistance
            scaled_str = int(round(throttle_spring * self.right_trigger_scale))
            self.controller.set_right_trigger(13, 0, scaled_str)
            self.last_rt_info = {"mode": 13, "strength": scaled_str, "freq": 0}
