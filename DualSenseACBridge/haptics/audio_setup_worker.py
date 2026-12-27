"""
DualSense Elevated Audio Setup Worker.

run_worker_main() runs in the elevated process that audio_setup.run_elevated_setup() starts
(`main.py --elevated-audio-worker`). It reports only through its exit code and writes no files.
Running this file directly does nothing.
"""

import logging

logger = logging.getLogger("DualSenseACBridge.AudioSetupWorker")


def run_worker_main() -> int:
    """Performs the admin part of the audio setup. Returns EXIT_MARKER plus the result bits."""
    from DualSenseACBridge.haptics import audio_setup as setup

    code = setup.EXIT_MARKER
    try:
        if not setup._is_admin():
            logger.error("Audio setup worker needs administrator rights.")
            return code

        repaired = setup._repair_endpoint_properties()
        enabled = setup.enable_dualsense_endpoint_com()
        format_ok = setup.set_dualsense_format_com()
        if not format_ok:
            registry_enabled, format_ok = setup._enable_and_format_device_registry(force_restart=repaired)
            enabled = enabled or registry_enabled
        if enabled:
            code |= setup.EXIT_DEVICE_ENABLED
        if format_ok:
            code |= setup.EXIT_FORMAT_OK

        # A just-enabled endpoint or a restarted audio service needs a moment to come up.
        for attempt in range(4):
            if attempt:
                setup._sleep(0.5)
            if setup._set_volume_pycaw(1.0)[0]:
                code |= setup.EXIT_VOLUME_OK
                break
    except Exception as e:
        logger.error(f"Audio setup worker failed: {e}", exc_info=True)
    return code


if __name__ == "__main__":
    raise SystemExit("Internal helper: start the audio setup from the application instead.")
