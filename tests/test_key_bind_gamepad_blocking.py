"""
Tests verifying that buttons bound to keyboard keys are blocked from being sent to the virtual gamepad.
"""
import pytest
from unittest.mock import MagicMock, patch
import vgamepad as vg
from DualSenseACBridge.controller.dualsense import DualSenseController


def test_dpad_right_blocked_on_xinput_when_bound():
    with patch("DualSenseACBridge.controller.dualsense.check_vigembus_driver", return_value=(True, "")):
        ctrl = DualSenseController()
        mock_gamepad = MagicMock()
        ctrl.virtual_gamepad = mock_gamepad
        ctrl.keyboard_emulator.update_binds({"dpad_right": "e"})

        # b0 = 0x02 -> DPad Right (East)
        b0 = 0x02
        b1 = 0
        b2 = 0

        ctrl._sync_gamepad(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, b0, b1, b2)

        # XUSB_GAMEPAD_DPAD_RIGHT should NOT be pressed because it is bound to keyboard
        pressed_buttons = [call.kwargs.get("button") for call in mock_gamepad.press_button.call_args_list]
        assert vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT not in pressed_buttons


def test_dpad_right_passed_on_xinput_when_not_bound():
    with patch("DualSenseACBridge.controller.dualsense.check_vigembus_driver", return_value=(True, "")):
        ctrl = DualSenseController()
        mock_gamepad = MagicMock()
        ctrl.virtual_gamepad = mock_gamepad
        ctrl.keyboard_emulator.update_binds({})

        # b0 = 0x02 -> DPad Right (East)
        b0 = 0x02
        b1 = 0
        b2 = 0

        ctrl._sync_gamepad(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, b0, b1, b2)

        # XUSB_GAMEPAD_DPAD_RIGHT should be pressed
        pressed_buttons = [call.kwargs.get("button") for call in mock_gamepad.press_button.call_args_list]
        assert vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT in pressed_buttons


def test_action_button_blocked_on_xinput_when_bound():
    with patch("DualSenseACBridge.controller.dualsense.check_vigembus_driver", return_value=(True, "")):
        ctrl = DualSenseController()
        mock_gamepad = MagicMock()
        ctrl.virtual_gamepad = mock_gamepad
        ctrl.keyboard_emulator.update_binds({"cross": "space"})

        # b0 = 0x20 -> Cross (A on XInput)
        b0 = 0x20 | 0x08  # 0x08 is neutral dpad
        b1 = 0
        b2 = 0

        ctrl._sync_gamepad(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, b0, b1, b2)

        pressed_buttons = [call.kwargs.get("button") for call in mock_gamepad.press_button.call_args_list]
        assert vg.XUSB_BUTTON.XUSB_GAMEPAD_A not in pressed_buttons


def test_dpad_right_blocked_on_directinput_when_bound():
    with patch("DualSenseACBridge.controller.dualsense.check_vigembus_driver", return_value=(True, "")):
        ctrl = DualSenseController()
        mock_gamepad = MagicMock(spec=vg.VDS4Gamepad)
        ctrl.virtual_gamepad = mock_gamepad
        ctrl.keyboard_emulator.update_binds({"dpad_right": "e"})

        # b0 = 0x02 -> DPad Right (East)
        b0 = 0x02
        b1 = 0
        b2 = 0

        ctrl._sync_gamepad(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, b0, b1, b2)

        # directional_pad should NOT be set to EAST
        mock_gamepad.directional_pad.assert_called_with(direction=vg.DS4_DPAD_DIRECTIONS.DS4_BUTTON_DPAD_NONE)


def test_dpad_diagonal_preserves_unbound_direction_on_directinput():
    with patch("DualSenseACBridge.controller.dualsense.check_vigembus_driver", return_value=(True, "")):
        ctrl = DualSenseController()
        mock_gamepad = MagicMock(spec=vg.VDS4Gamepad)
        ctrl.virtual_gamepad = mock_gamepad
        # Only dpad_right is bound, dpad_up is not bound
        ctrl.keyboard_emulator.update_binds({"dpad_right": "e"})

        # b0 = 0x01 -> DPad North-East (Up + Right)
        b0 = 0x01
        b1 = 0
        b2 = 0

        ctrl._sync_gamepad(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, b0, b1, b2)

        # directional_pad should be set to NORTH (since Right is blocked)
        mock_gamepad.directional_pad.assert_called_with(direction=vg.DS4_DPAD_DIRECTIONS.DS4_BUTTON_DPAD_NORTH)
