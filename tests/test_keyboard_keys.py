"""Keyboard emulation: key name normalisation, single-key presses and stuck-key protection."""

from unittest import mock

import keyboard
import pytest

from DualSenseACBridge.controller.keyboard_emulator import KeyboardEmulator


@pytest.fixture
def events(monkeypatch):
    """Record the scan codes that would reach the OS."""
    log = []
    monkeypatch.setattr(keyboard._os_keyboard, "press", lambda code: log.append(("down", code)))
    monkeypatch.setattr(keyboard._os_keyboard, "release", lambda code: log.append(("up", code)))
    return log


def held(log):
    down = []
    for kind, code in log:
        if kind == "down":
            down.append(code)
        elif code in down:
            down.remove(code)
    return down


@pytest.mark.parametrize("browser, expected", [
    ("arrowup", "up"), ("ArrowDown", "down"), ("arrowleft", "left"), ("arrowright", "right"),
    ("meta", "windows"), ("win", "windows"), ("altgraph", "alt gr"), (" ", "space"),
    ("escape", "esc"), ("control", "ctrl"), ("pageup", "page up"), ("scrolllock", "scroll lock"),
    ("capslock", "caps lock"), ("contextmenu", "menu"), ("W", "w"), ("+", "+"), (",", ","), ("f5", "f5"),
])
def test_browser_names_become_pressable(browser, expected):
    assert KeyboardEmulator.normalize_key(browser) == expected


@pytest.mark.parametrize("bad", [None, "", "dead", "unidentified", "nosuchkey", "ctrl+a", "a, b", 5, ["a"]])
def test_unusable_keys_are_rejected(bad):
    assert KeyboardEmulator.normalize_key(bad) is None


@pytest.mark.parametrize("key", list("`[]\\;'-=,./"))
def test_on_screen_punctuation_is_pressable_on_any_layout(key, events):
    emu = KeyboardEmulator()
    emu.update_binds({"cross": key})
    emu.press_button("cross")
    assert len(held(events)) == 1


def test_unpressable_key_leaves_button_on_gamepad():
    emu = KeyboardEmulator()
    emu.update_binds({"cross": "nosuchkey", "circle": "arrowup", "square": "", "l1": None})
    assert emu.get_bound_buttons() == {"circle"}
    assert not emu.is_bound("cross")


def test_none_binds():
    emu = KeyboardEmulator()
    emu.update_binds(None)
    assert emu.get_bound_buttons() == set()


@pytest.mark.parametrize("key", ["+", ",", "arrowup", "num +", "space"])
def test_exactly_one_key_pressed_and_released(key, events):
    emu = KeyboardEmulator()
    emu.update_binds({"cross": key})
    emu.press_button("cross")
    assert [kind for kind, _ in events] == ["down"]
    emu.release_button("cross")
    assert [kind for kind, _ in events] == ["down", "up"]
    assert held(events) == []


def test_comma_is_the_main_block_key(events):
    emu = KeyboardEmulator()
    emu.update_binds({"cross": ","})
    emu.press_button("cross")
    assert events == [("down", 51)]  # set 1 scan code of ',<'; 83 would be numpad Del


def test_rebinding_while_held_does_not_stick(events):
    emu = KeyboardEmulator()
    emu.update_binds({"cross": "a", "circle": "b"})
    emu.press_button("cross")
    emu.update_binds({"cross": "b", "circle": "b"})
    assert held(events) == []
    emu.press_button("circle")
    emu.release_button("cross")  # was never pressed under the new bind
    assert len(held(events)) == 1
    emu.release_button("circle")
    assert held(events) == []


def test_shared_key_released_with_last_button(events):
    emu = KeyboardEmulator()
    emu.update_binds({"cross": "a", "circle": "a"})
    emu.press_button("cross")
    emu.press_button("circle")
    emu.release_button("cross")
    assert len(held(events)) == 1
    emu.release_button("circle")
    assert held(events) == []


def test_failed_press_is_not_fatal():
    emu = KeyboardEmulator()
    emu.update_binds({"cross": "a"})
    with mock.patch.object(keyboard, "press", side_effect=OSError("blocked")):
        emu.press_button("cross")
