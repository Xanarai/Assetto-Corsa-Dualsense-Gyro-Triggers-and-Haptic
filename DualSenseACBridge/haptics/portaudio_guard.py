"""
Process-wide guard around PortAudio.

PortAudio keeps global state: re-initialising it while any stream is open (or while another
thread is opening one) invalidates native handles and can crash the process. Every caller that
opens, closes or re-enumerates devices must hold LOCK, and must re-enumerate via reinitialize().
"""

import logging
import threading

logger = logging.getLogger("DualSenseACBridge.PortAudio")

LOCK = threading.RLock()
_open_streams = 0


def stream_opened():
    """Records that a stream was opened. Call while holding LOCK."""
    global _open_streams
    with LOCK:
        _open_streams += 1


def stream_closed():
    """Records that a stream was closed. Call while holding LOCK."""
    global _open_streams
    with LOCK:
        _open_streams = max(0, _open_streams - 1)


def has_open_streams() -> bool:
    with LOCK:
        return _open_streams > 0


def reinitialize(sd) -> bool:
    """Re-enumerates audio devices. Returns False without touching PortAudio if a stream is open."""
    with LOCK:
        if _open_streams > 0:
            return False
        try:
            sd._terminate()
            sd._initialize()
            return True
        except Exception as e:
            logger.warning(f"PortAudio re-initialisation failed: {e}")
            return False
