"""Configuration location, migration, corruption handling, atomic persistence and validation."""

import json
import os
import sys
import threading

import pytest

from DualSenseACBridge import config as config_module
from DualSenseACBridge.config import Config, DEFAULT_CONFIG
from DualSenseACBridge.ui.i18n import CONFIG_ITEMS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Real settings written by v1.2.0; every value must survive an upgrade.
REAL_USER_CONFIG = {
    "left_trigger_scale": 0.35,
    "right_trigger_scale": 1,
    "brake_wall_force": 1,
    "haptic_master_gain": 2.25,
    "haptic_kerb_gain": 1.6,
    "enable_abs_vibration": False,
    "brake_gamma": 1,
    "gyro_max_angle": 90,
    "gyro_scale": 17,
    "key_binds": {"dpad_right": "f10", "dpad_left": "f7"},
}


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    """Simulates the packaged exe: returns (user config path, exe dir, _internal dir)."""
    monkeypatch.delenv("DUALSENSE_BRIDGE_CONFIG")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    exe_dir = tmp_path / "app"
    internal = exe_dir / "_internal"
    internal.mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(internal), raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "DualSenseACBridge.exe"))
    return tmp_path / "local" / "DualSenseACBridge" / "config.json", exe_dir, internal


# --- Location and migration -------------------------------------------------

def test_explicit_path_wins_over_env(tmp_path, isolated_config):
    explicit = tmp_path / "mine.json"
    assert Config(str(explicit)).config_path == str(explicit)
    assert not isolated_config.exists()


def test_env_override(isolated_config):
    assert Config().config_path == str(isolated_config)
    assert isolated_config.exists()


def test_default_location_is_local_appdata(frozen):
    user_path, _, _ = frozen
    Config()
    assert read(user_path) == DEFAULT_CONFIG


def test_missing_localappdata_falls_back_to_home(tmp_path, monkeypatch):
    monkeypatch.delenv("DUALSENSE_BRIDGE_CONFIG")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    home = tmp_path / "home"
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    assert os.path.commonpath([Config.default_path(), str(home)]) == str(home)


def test_migrates_internal_config(frozen):
    user_path, _, internal = frozen
    write(internal / "config.json", REAL_USER_CONFIG)
    cfg = Config()
    for key, value in REAL_USER_CONFIG.items():
        assert cfg.get(key) == value
        assert read(user_path)[key] == value
    assert read(internal / "config.json") == REAL_USER_CONFIG


@pytest.mark.parametrize("newer, expected", [("exe", 20.0), ("internal", 30.0)])
def test_most_recently_saved_legacy_config_wins(frozen, newer, expected):
    _, exe_dir, internal = frozen
    write(exe_dir / "config.json", {"gyro_scale": 20.0})
    write(internal / "config.json", {"gyro_scale": 30.0})
    os.utime(exe_dir / "config.json", (2000, 2000) if newer == "exe" else (1000, 1000))
    os.utime(internal / "config.json", (2000, 2000) if newer == "internal" else (1000, 1000))
    assert Config().get("gyro_scale") == expected


def test_unreadable_legacy_falls_through_to_next(frozen):
    _, exe_dir, internal = frozen
    write(exe_dir / "config.json", "{broken")
    write(internal / "config.json", {"gyro_scale": 30.0})
    assert Config().get("gyro_scale") == 30.0
    assert (exe_dir / "config.json").read_text() == "{broken"


def test_existing_user_config_is_never_replaced_by_legacy(frozen):
    user_path, exe_dir, _ = frozen
    write(user_path, {"gyro_scale": 11.0})
    write(exe_dir / "config.json", {"gyro_scale": 20.0})
    assert Config().get("gyro_scale") == 11.0


def test_no_migration_for_env_or_explicit_path(frozen, tmp_path, monkeypatch):
    _, exe_dir, _ = frozen
    write(exe_dir / "config.json", {"gyro_scale": 20.0})
    assert Config(str(tmp_path / "x.json")).get("gyro_scale") == 16.384
    monkeypatch.setenv("DUALSENSE_BRIDGE_CONFIG", str(tmp_path / "y.json"))
    assert Config().get("gyro_scale") == 16.384


# --- Corrupt and unreadable files -------------------------------------------

@pytest.mark.parametrize("content", ['{"gyro_scale": 17,', "[1, 2]", "", "null"])
def test_corrupt_file_is_set_aside(tmp_path, content):
    path = tmp_path / "config.json"
    write(path, content)
    cfg = Config(str(path))
    assert cfg.data == DEFAULT_CONFIG
    saved = list(tmp_path.glob("config.json.corrupt-*"))
    assert [p.read_text(encoding="utf-8") for p in saved] == [content]
    assert read(path) == DEFAULT_CONFIG


def test_file_with_bom_is_accepted(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"gyro_scale": 17}', encoding="utf-8-sig")
    assert Config(str(path)).get("gyro_scale") == 17
    assert not list(tmp_path.glob("*.corrupt-*"))


def test_read_error_never_overwrites_the_file(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    write(path, {"gyro_scale": 17})
    before = path.read_bytes()

    real_open = open

    def denied(file, mode="r", *args, **kwargs):
        if str(file) == str(path) and "r" in mode:
            raise PermissionError(13, "denied")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(config_module, "open", denied, raising=False)
    monkeypatch.setattr(config_module.time, "sleep", lambda s: None)
    cfg = Config(str(path))
    assert cfg.get("gyro_scale") == 16.384
    cfg.save()
    ok, err = cfg.update_many({"gyro_scale": 20.0})
    assert not ok and err
    assert path.read_bytes() == before


# --- Atomic save ------------------------------------------------------------

def test_failed_write_keeps_previous_file_and_leaves_no_temp(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    cfg = Config(str(path))
    before = path.read_bytes()

    def broken_replace(src, dst):
        raise OSError("disk trouble")

    monkeypatch.setattr(config_module.time, "sleep", lambda s: None)
    monkeypatch.setattr(config_module.os, "replace", broken_replace)
    ok, err = cfg.update_many({"gyro_scale": 20.0})
    assert not ok and err
    assert cfg.get("gyro_scale") == 16.384
    assert path.read_bytes() == before
    assert os.listdir(tmp_path) == ["config.json"]


def test_concurrent_saves_from_several_instances(tmp_path):
    path = tmp_path / "config.json"
    configs = [Config(str(path)) for _ in range(4)]
    errors = []

    def work(cfg, seed):
        try:
            for i in range(10):
                assert cfg.update_many({"udp_port": 5000 + seed * 100 + i})[0]
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=work, args=(c, n)) for n, c in enumerate(configs)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert set(read(path)) == set(DEFAULT_CONFIG)
    assert os.listdir(tmp_path) == ["config.json"]


# --- Validation -------------------------------------------------------------

def test_every_default_is_valid():
    for key, value in DEFAULT_CONFIG.items():
        assert Config.validate_key(key, value) == (True, ""), key


def test_every_slider_and_select_value_is_valid():
    for item in CONFIG_ITEMS:
        if item["widget"] == "slider":
            values = [item["min_val"], item["max_val"]]
        elif item["widget"] == "select":
            values = [o["value"] if isinstance(o, dict) else o for o in item["options"]]
        else:
            values = [True, False]
        for value in values:
            assert Config.validate_key(item["key"], value)[0], (item["key"], value)


def test_real_user_values_are_valid():
    for key, value in REAL_USER_CONFIG.items():
        assert Config.validate_key(key, value) == (True, "")


@pytest.mark.parametrize("key,value", [
    ("gyro_scale", 0), ("gyro_scale", -1), ("gyro_scale", float("nan")), ("gyro_scale", True),
    ("gyro_scale", "17"), ("gyro_scale", None), ("gyro_scale", 10 ** 400),
    ("brake_gamma", 0), ("throttle_gamma", -2.0), ("gyro_gamma", 0.0),
    ("haptic_master_gain", float("inf")), ("haptic_master_gain", -0.1), ("haptic_kerb_gain", 1000),
    ("gyro_centering_tau", True), ("gyro_max_angle", True), ("gyro_max_angle", 181),
    ("udp_port", 0), ("udp_port", 65536), ("udp_port", 6969.5), ("udp_port", True), ("udp_port", "6969"),
    ("udp_host", ""), ("udp_host", 5), ("udp_host", None),
    ("brake_wall_pos", 10), ("brake_wall_force", 9), ("throttle_spring_force", 2.5),
    ("rgb_brightness_scale", 1.5),
    ("enable_rgb", 1), ("enable_rgb", "true"), ("enable_rgb", None),
    ("gyro_axis", "w"), ("gyro_axis", 1), ("controller_mode", "ps5"), ("language", []),
    ("key_binds", []), ("key_binds", {"cross": 5}), ("key_binds", {1: "a"}), ("key_binds", None),
    ("no_such_setting", 1),
])
def test_invalid_values_are_rejected(key, value):
    ok, err = Config.validate_key(key, value)
    assert ok is False
    assert key in err


@pytest.mark.parametrize("key,value", [
    ("gyro_gamma", 1), ("udp_port", 7000.0), ("key_binds", {"cross": "", "l1": None, "r1": "a"}),
])
def test_equivalent_json_forms_are_accepted(key, value):
    assert Config.validate_key(key, value) == (True, "")


def test_load_replaces_only_invalid_values(tmp_path, caplog):
    path = tmp_path / "config.json"
    write(path, '{"gyro_scale": 0, "brake_gamma": NaN, "udp_port": "abc", "haptic_master_gain": 2.25,'
                ' "enable_rgb": "no", "future_option": 5, "key_binds": {"cross": "a", "l1": 7}}')
    with caplog.at_level("WARNING"):
        cfg = Config(str(path))
    assert cfg.get("gyro_scale") == 16.384
    assert cfg.get("brake_gamma") == 2.4
    assert cfg.get("udp_port") == 6969
    assert cfg.get("enable_rgb") is True
    assert cfg.get("haptic_master_gain") == 2.25
    assert cfg.get("key_binds") == {"cross": "a"}
    assert cfg.get("future_option") == 5
    for key in ("gyro_scale", "brake_gamma", "udp_port", "enable_rgb", "key_binds"):
        assert key in caplog.text


def test_integral_float_is_stored_as_int(tmp_path):
    path = tmp_path / "config.json"
    write(path, {"brake_wall_pos": 6.0})
    cfg = Config(str(path))
    assert type(cfg.get("brake_wall_pos")) is int
    cfg.set("udp_port", 7000.0)
    assert type(cfg.get("udp_port")) is int


def test_update_many_is_all_or_nothing(tmp_path):
    path = tmp_path / "config.json"
    cfg = Config(str(path))
    ok, err = cfg.update_many({"udp_port": 7000, "gyro_scale": -1})
    assert not ok and "gyro_scale" in err
    assert cfg.get("udp_port") == 6969 and read(path)["udp_port"] == 6969
    assert cfg.update_many({"udp_port": 7000, "gyro_scale": 18}) == (True, "")
    assert read(path)["udp_port"] == 7000 and read(path)["gyro_scale"] == 18
    assert not cfg.update_many({"bogus": 1})[0]
    assert "bogus" not in cfg.data


def test_update_many_accepts_unknown_keys_echoed_from_the_loaded_file(tmp_path):
    """The UI sends back the whole config it was given, unknown keys included."""
    path = tmp_path / "config.json"
    write(path, {"future_option": 5})
    cfg = Config(str(path))
    assert cfg.update_many({**cfg.data, "udp_port": 7000}) == (True, "")
    assert read(path)["future_option"] == 5 and read(path)["udp_port"] == 7000


# --- Defaults ---------------------------------------------------------------

def test_instances_do_not_share_key_binds(tmp_path):
    first = Config(str(tmp_path / "a.json"))
    first.data["key_binds"]["cross"] = "a"
    assert Config(str(tmp_path / "b.json")).get("key_binds") == {}
    assert DEFAULT_CONFIG["key_binds"] == {}


def test_get_falls_back_to_builtin_default(tmp_path):
    cfg = Config(str(tmp_path / "a.json"))
    del cfg.data["gyro_max_angle"]
    assert cfg.get("gyro_max_angle") == 90.0
    assert cfg.get("gyro_max_angle", 5) == 5
    assert cfg.get("nope") is None


def test_default_master_gain_is_neutral():
    assert DEFAULT_CONFIG["haptic_master_gain"] == 1.0


def test_template_matches_builtin_defaults():
    with open(os.path.join(ROOT, "config.default.json"), encoding="utf-8") as f:
        assert json.load(f) == DEFAULT_CONFIG
