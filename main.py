"""
Main entry point for DualSense AC Bridge.
Initializes hardware controller, telemetry receivers, and launches Web GUI or CLI mode.
"""

import sys
import os
import time
import argparse
import logging
import signal
from logging.handlers import RotatingFileHandler

# A windowed exe has no std streams; remember that before they are replaced below.
HAS_CONSOLE = sys.stderr is not None


def ensure_std_streams():
    """Makes print(), argparse and logging safe without a console, and UTF-8 with one."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
        elif sys.platform == "win32":
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


ensure_std_streams()

# Allow running directly from source tree without PYTHONPATH set
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# The elevated audio wizard relaunches this executable; handle it before the application stack loads
if "--elevated-audio-worker" in sys.argv:
    from DualSenseACBridge.haptics.audio_setup_worker import run_worker_main
    sys.exit(run_worker_main())

from DualSenseACBridge.controller.dualsense import DualSenseController
from DualSenseACBridge.ac_integration.receiver import TelemetryReceiver
from DualSenseACBridge.config import Config, DEFAULT_CONFIG

logger = logging.getLogger("DualSenseACBridge.Main")


def setup_logging(config_dir: str):
    """Logs to the console and to a small rotating file next to the user config."""
    log_format = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    logging.basicConfig(level=logging.INFO, format=log_format)
    try:
        log_dir = os.path.join(config_dir, "logs")
        os.makedirs(log_dir, exist_ok=True)
        handler = RotatingFileHandler(
            os.path.join(log_dir, "bridge.log"), maxBytes=512 * 1024, backupCount=2, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter(log_format))
        logging.getLogger().addHandler(handler)
    except OSError as e:
        logger.warning(f"Could not create log file: {e}")


def show_error_box(message: str):
    """Shows a blocking native error dialog (MB_ICONERROR | MB_SETFOREGROUND)."""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, "DualSense AC Bridge", 0x10 | 0x10000)
    except Exception as e:
        logger.error(f"Could not show error dialog: {e}")


def fail_startup(message: str, gui: bool):
    """Reports a fatal startup problem to the user and exits with code 1."""
    logger.error(message)
    if gui:
        show_error_box(message)
    else:
        print(message, file=sys.stderr)
    sys.exit(1)


def start_receiver(receiver: TelemetryReceiver, gui: bool):
    """Starts the telemetry receiver, falling back to the default address if the configured one is unusable."""
    if receiver.start():
        return
    if receiver.start_error_kind == "bad_address":
        host, port = DEFAULT_CONFIG["udp_host"], DEFAULT_CONFIG["udp_port"]
        logger.warning(
            f"Cannot listen on {receiver.host}:{receiver.port} ({receiver.start_error}). Falling back to {host}:{port}."
        )
        receiver.host, receiver.port = host, port
        if receiver.start():
            return
    if receiver.start_error_kind == "port_in_use":
        fail_startup(
            f"UDP port {receiver.port} is already in use.\n\n"
            "DualSense AC Bridge is probably already running (check the system tray), "
            "or another telemetry application uses this port.", gui
        )
    fail_startup(
        f"Could not start the telemetry receiver on {receiver.host}:{receiver.port}: {receiver.start_error}", gui
    )


def run_cli(controller: DualSenseController, receiver: TelemetryReceiver):
    """Runs headless CLI status monitor."""
    logger.info("Running in CLI mode. Press Ctrl+C to stop.")
    running = True

    def signal_handler(sig, frame):
        nonlocal running
        print("\nStopping DualSense AC Bridge...")
        running = False

    def on_game_closed():
        nonlocal running
        print("\nAssetto Corsa closed. Stopping DualSense AC Bridge...")
        running = False

    receiver.on_game_closed = on_game_closed
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        while running:
            now = time.time()
            telemetry_active = (now - receiver.last_packet_time < 1.0) and (receiver.packet_count > 0)
            ctrl_status = f"{controller.product_name} ({'USB' if controller.conn_type == 1 else 'BT' if controller.conn_type == 2 else 'DISCONNECTED'})"
            telemetry_status = f"LIVE ({receiver.packets_per_second:.0f} Hz, {receiver.packet_count} pkts)" if telemetry_active else "WAITING"
            lt = receiver.last_lt_info
            rt = receiver.last_rt_info
            gyro_str = f"{controller.gyro.filtered_angle:+.1f}° ({controller.gyro.final_output * 100:+.0f}%)" if controller.gyro.enabled else "OFF"
            print(
                f"\r[Ctrl: {ctrl_status}] [Gyro: {gyro_str}] [AC: {telemetry_status}] [L2 ABS: {lt.get('strength', 0)}/8] [R2: {rt.get('strength', 0)}/8]",
                end="",
                flush=True
            )
            time.sleep(0.05)
    finally:
        print("\nShutting down...")
        controller.reset_effects()
        controller.stop()
        receiver.stop()
        print("Done.")


def main():
    """Parses CLI flags, loads configuration, and bootstraps application runtime."""
    parser = argparse.ArgumentParser(description="DualSense AC Bridge for Steam Input & Assetto Corsa")
    parser.add_argument("--cli", action="store_true", help="Run in headless console CLI mode without GUI")
    parser.add_argument("--port", type=int, default=None, help="UDP port override (default from config: 6969)")
    args = parser.parse_args()

    setup_logging(os.path.dirname(os.path.abspath(Config.default_path())))
    config = Config()
    port = args.port or config.get("udp_port")
    host = config.get("udp_host")

    controller = DualSenseController()
    receiver = TelemetryReceiver(controller, host=host, port=port)
    receiver.left_trigger_scale = config.get("left_trigger_scale")
    receiver.right_trigger_scale = config.get("right_trigger_scale")
    receiver.rgb_brightness_scale = config.get("rgb_brightness_scale")
    receiver.enable_triggers = config.get("enable_triggers")
    receiver.enable_abs_vibration = config.get("enable_abs_vibration")
    receiver.enable_rgb = config.get("enable_rgb")
    receiver.enable_audio_haptics = config.get("enable_audio_haptics")
    receiver.haptic_processor.master_gain = float(config.get("haptic_master_gain"))
    receiver.haptic_processor.kerb_gain = float(config.get("haptic_kerb_gain"))
    receiver.haptic_processor.lockup_gain = float(config.get("haptic_lockup_gain"))
    receiver.haptic_processor.drift_gain = float(config.get("haptic_drift_gain"))
    receiver.haptic_processor.gearshift_gain = float(config.get("haptic_gearshift_gain"))
    receiver.auto_exit_on_game_close = bool(config.get("auto_exit_on_game_close"))
    start_receiver(receiver, gui=not args.cli)

    controller.enable_rumble = False
    controller.enable_rgb = config.get("enable_rgb")
    controller.enable_player_leds = config.get("enable_player_leds")
    controller.controller_mode = str(config.get("controller_mode")).lower()
    controller.keyboard_emulator.update_binds(config.get("key_binds"))

    controller.gyro.enabled = config.get("enable_gyro")
    controller.gyro.max_steer_angle = float(config.get("gyro_max_angle"))
    controller.gyro.deadzone = float(config.get("gyro_deadzone"))
    controller.gyro.gamma = float(config.get("gyro_gamma"))
    controller.gyro.invert_steer = bool(config.get("gyro_invert"))
    controller.gyro.stick_override = bool(config.get("gyro_stick_override"))
    controller.gyro.stick_override_threshold = float(config.get("gyro_stick_override_threshold"))
    controller.gyro.speed_sensitivity = float(config.get("gyro_speed_sensitivity"))
    controller.gyro.enable_speed_sensitivity = bool(config.get("gyro_enable_speed_sensitivity"))

    controller.gyro.gyro_axis = str(config.get("gyro_axis")).lower()
    controller.gyro.gyro_rate_invert = bool(config.get("gyro_rate_invert"))

    controller.start()

    if args.cli:
        run_cli(controller, receiver)
    else:
        try:
            from DualSenseACBridge.ui.web_gui import WebBridgeApp
            app = WebBridgeApp(controller, receiver, config)
            app.run()
        except Exception as e:
            if HAS_CONSOLE:
                logger.exception(f"Failed to start GUI: {e}, falling back to CLI mode")
                run_cli(controller, receiver)
                return
            # Without a console the CLI fallback would be an invisible process the user cannot stop
            logger.exception("Failed to start GUI")
            controller.reset_effects()
            controller.stop()
            receiver.stop()
            fail_startup(f"The application window could not be opened: {e}", gui=True)


if __name__ == "__main__":
    main()
