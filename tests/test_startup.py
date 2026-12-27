"""Entry point behaviour (main.py) and distribution hygiene (build_exe.py, spec)."""

import io
import logging
import os
import runpy
import sys
import zipfile
from types import SimpleNamespace
from unittest import mock

import pytest

import build_exe
import main

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeReceiver:
    """Stands in for TelemetryReceiver; `failures` lists start_error_kind per failing start()."""

    failures = []
    instances = []

    def __init__(self, controller, host, port):
        self.host, self.port = host, port
        self.haptic_processor = SimpleNamespace()
        self.start_error = ""
        self.start_error_kind = ""
        self.attempts = []
        self._failures = list(self.failures)
        FakeReceiver.instances.append(self)

    def start(self):
        self.attempts.append((self.host, self.port))
        if self._failures:
            self.start_error_kind = self._failures.pop(0)
            self.start_error = "simulated"
            return False
        self.start_error_kind = self.start_error = ""
        return True

    def stop(self):
        pass


@pytest.fixture
def app(monkeypatch):
    FakeReceiver.failures, FakeReceiver.instances = [], []
    env = SimpleNamespace(controller=mock.MagicMock(), cli=mock.MagicMock(), box=mock.MagicMock())
    monkeypatch.setattr(main, "DualSenseController", lambda: env.controller)
    monkeypatch.setattr(main, "TelemetryReceiver", FakeReceiver)
    monkeypatch.setattr(main, "run_cli", env.cli)
    monkeypatch.setattr(main, "show_error_box", env.box)
    monkeypatch.setattr(sys, "argv", ["main.py", "--cli"])
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    yield env
    for handler in [h for h in root.handlers if h not in saved[0]]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(saved[1])


def test_cli_start_uses_user_config_and_writes_log(app, isolated_config):
    isolated_config.write_text('{"udp_port": 7123, "gyro_max_angle": 75}', encoding="utf-8")
    main.main()
    assert FakeReceiver.instances[0].attempts == [("127.0.0.1", 7123)]
    assert app.controller.gyro.max_steer_angle == 75
    app.cli.assert_called_once()
    assert (isolated_config.parent / "logs" / "bridge.log").exists()


def test_log_directory_failure_does_not_stop_app(app, isolated_config):
    (isolated_config.parent / "logs").write_text("a file, not a directory")
    main.main()
    app.cli.assert_called_once()


@pytest.mark.parametrize("kind", ["port_in_use", "other"])
def test_cli_start_failure_reports_and_exits_1(app, kind, capsys):
    FakeReceiver.failures = [kind]
    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code == 1
    assert "6969" in capsys.readouterr().err
    app.box.assert_not_called()
    app.cli.assert_not_called()


def test_gui_start_failure_shows_message_box(app, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["main.py"])
    FakeReceiver.failures = ["port_in_use"]
    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code == 1
    assert "6969" in app.box.call_args[0][0]


def test_bad_address_retries_with_defaults(app, isolated_config):
    isolated_config.write_text('{"udp_host": "10.99.99.99", "udp_port": 7000}', encoding="utf-8")
    FakeReceiver.failures = ["bad_address"]
    main.main()
    assert FakeReceiver.instances[0].attempts == [("10.99.99.99", 7000), ("127.0.0.1", 6969)]
    app.cli.assert_called_once()


def test_bad_address_retry_failure_exits_1(app):
    FakeReceiver.failures = ["bad_address", "port_in_use"]
    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code == 1


def _break_gui(monkeypatch):
    import DualSenseACBridge.ui.web_gui as web_gui

    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setattr(web_gui, "WebBridgeApp", mock.MagicMock(side_effect=RuntimeError("no webview")))


def test_gui_failure_with_console_falls_back_to_cli(app, monkeypatch):
    _break_gui(monkeypatch)
    monkeypatch.setattr(main, "HAS_CONSOLE", True)
    main.main()
    app.cli.assert_called_once()


def test_gui_failure_without_console_reports_and_exits(app, monkeypatch):
    """A windowed exe must not keep running as an invisible headless process."""
    _break_gui(monkeypatch)
    monkeypatch.setattr(main, "HAS_CONSOLE", False)
    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code == 1
    assert "no webview" in app.box.call_args[0][0]
    app.controller.stop.assert_called_once()
    app.cli.assert_not_called()


def test_missing_std_streams_are_replaced(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    main.ensure_std_streams()
    print("hello \u00b0")
    sys.stderr.write("hello")
    logging.StreamHandler().stream.write("hello")


def test_elevated_worker_flag_skips_the_application(monkeypatch):
    import DualSenseACBridge.haptics.audio_setup_worker as worker

    monkeypatch.setattr(worker, "run_worker_main", lambda: 7, raising=False)
    monkeypatch.setattr(sys, "argv", ["main.py", "--elevated-audio-worker", "r.json", "w.log"])
    # An import of the controller stack would fail here, proving the worker runs before it.
    monkeypatch.setitem(sys.modules, "DualSenseACBridge.controller.dualsense", None)
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(os.path.join(ROOT, "main.py"), run_name="__main__")
    assert exc.value.code == 7


# --- build_exe.py -----------------------------------------------------------

@pytest.fixture
def dist(tmp_path, monkeypatch):
    """Redirects the build output; the fake PyInstaller wipes the output folder like --noconfirm does."""
    dist_dir = tmp_path / "dist"
    out = dist_dir / "DualSenseACBridge"
    (out / "_internal").mkdir(parents=True)
    monkeypatch.setattr(build_exe, "DIST_DIR", str(dist_dir))
    monkeypatch.setattr(build_exe, "OUT_DIR", str(out))
    state = SimpleNamespace(dir=dist_dir, out=out, returncode=0, produced={"DualSenseACBridge.exe": "exe"})

    def fake_run(cmd, **kwargs):
        import shutil

        shutil.rmtree(out)
        if state.returncode == 0:
            for name, content in state.produced.items():
                (out / name).parent.mkdir(parents=True, exist_ok=True)
                (out / name).write_text(content)
        return SimpleNamespace(returncode=state.returncode)

    monkeypatch.setattr(build_exe.subprocess, "run", fake_run)
    return state


def test_build_ships_no_config(dist):
    assert build_exe.main([]) == 0
    assert not (dist.out / "config.json").exists()


def test_build_keeps_internal_config_over_exe_side(dist):
    (dist.out / "config.json").write_text("exe side")
    (dist.out / "_internal" / "config.json").write_text("used by 1.2.0")
    assert build_exe.main([]) == 0
    assert (dist.out / "config.json").read_text() == "used by 1.2.0"
    assert not (dist.out / "_internal" / "config.json").exists()


def test_failed_build_does_not_lose_the_config(dist):
    (dist.out / "config.json").write_text("mine")
    dist.returncode = 3
    assert build_exe.main([]) == 3
    assert (dist.out / "config.json").read_text() == "mine"


def test_release_build_zips_without_user_config(dist):
    (dist.out / "config.json").write_text("mine")
    assert build_exe.main(["--release"]) == 0
    assert not (dist.out / "config.json").exists()
    names = zipfile.ZipFile(dist.dir / "DualSenseACBridge-v1.3.0.zip").namelist()
    assert "DualSenseACBridge/DualSenseACBridge.exe" in names
    assert all(n.startswith("DualSenseACBridge/") for n in names)
    assert not any(n.endswith("config.json") for n in names)
    # The user's settings are moved out of the shipped folder, not destroyed.
    assert "mine" in [p.read_text() for p in dist.dir.glob("*.json")]


@pytest.mark.parametrize("name", ["_internal/config.json", "_internal/vgamepad/ViGEmBusSetup_x64.msi"])
def test_release_fails_on_forbidden_files(dist, name):
    dist.produced[name] = "x"
    assert build_exe.main(["--release"]) != 0
    assert not list(dist.dir.glob("*.zip"))


def test_spec_bundles_only_the_default_template():
    """Runs the spec with PyInstaller stubbed out and inspects what it would collect."""
    captured = {}

    def fake_collect_all(package):
        return ([(f"/x/{package}/ViGEmBusSetup_x64.msi", package), (f"/x/{package}/data.txt", package)],
                [(f"/x/{package}/ViGEmClient.dll", package), (f"/x/{package}/VIGEMBUSSETUP_x86.msi", package)],
                [])

    def analysis(scripts, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            pure=[], scripts=[],
            binaries=[("vgamepad/ViGEmClient.dll", "/x", "BINARY"), ("v/ViGEmBusSetup_x64.msi", "/x", "BINARY")],
            datas=[("v/ViGEmBusSetup_x64.msi", "/x", "DATA"), ("config.default.json", "/x", "DATA")],
        )

    collect = mock.MagicMock()
    spec = os.path.join(ROOT, "DualSenseACBridge.spec")
    hooks = mock.MagicMock(collect_all=fake_collect_all, collect_submodules=lambda p, **k: [p])
    with mock.patch.dict(sys.modules, {"PyInstaller": mock.MagicMock(), "PyInstaller.utils": mock.MagicMock(),
                                       "PyInstaller.utils.hooks": hooks}):
        with io.open(spec, encoding="utf-8") as f:
            exec(compile(f.read(), spec, "exec"), {
                "SPEC": spec, "Analysis": analysis, "PYZ": mock.MagicMock(),
                "EXE": mock.MagicMock(), "COLLECT": collect,
            })

    sources = [os.path.basename(src).lower() for src, _ in captured["datas"] + captured["binaries"]]
    assert "config.default.json" in sources
    assert "config.json" not in sources
    assert "vigemclient.dll" in sources
    assert not [s for s in sources if s.startswith("vigembussetup")]
    for module in ("DualSenseACBridge.haptics.audio_setup_worker", "pycaw", "comtypes"):
        assert module in captured["hiddenimports"]
    shipped = [entry[0] for toc in collect.call_args[0][1:] for entry in toc]
    assert sorted(shipped) == ["config.default.json", "vgamepad/ViGEmClient.dll"]
