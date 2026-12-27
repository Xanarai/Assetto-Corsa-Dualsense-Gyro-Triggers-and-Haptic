"""Hermetic test environment: no user config, no ViGEmBus, no HID, no audio devices."""

import os
import sys
import tempfile
from unittest import mock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Set before any project import so import-time or constructor Config() calls stay isolated.
os.environ["DUALSENSE_BRIDGE_CONFIG"] = os.path.join(
    tempfile.mkdtemp(prefix="dsbridge_tests_"), "config.json"
)

import vgamepad.win.virtual_gamepad as _vpad
from vgamepad.win.vigem_commons import VIGEM_ERRORS

_fake_vcli = mock.MagicMock()
for _name in dir(_vpad.vcli):
    if _name.startswith("vigem_"):
        getattr(_fake_vcli, _name).return_value = VIGEM_ERRORS.VIGEM_ERROR_NONE
_vpad.vcli = _fake_vcli


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setenv("DUALSENSE_BRIDGE_CONFIG", str(path))
    return path


@pytest.fixture(autouse=True)
def no_real_hid(monkeypatch):
    import hid

    monkeypatch.setattr(hid, "enumerate", lambda *a, **k: [])


@pytest.fixture(autouse=True)
def no_real_audio(monkeypatch):
    import sounddevice as sd

    monkeypatch.setattr(sd, "OutputStream", mock.MagicMock(side_effect=RuntimeError("no audio in tests")))
    monkeypatch.setattr(sd, "query_devices", lambda *a, **k: [])
    monkeypatch.setattr(sd, "query_hostapis", lambda *a, **k: [])
    monkeypatch.setattr(sd, "_terminate", lambda: None)
    monkeypatch.setattr(sd, "_initialize", lambda: None)
