# DualSense AC Bridge

[![GitHub Release](https://img.shields.io/badge/Assetto%20Corsa-DualSense%20Bridge-red?logo=playstation)](https://github.com/Xanarai/Assetto-Corsa-Dualsense-Gyro-Triggers-and-Haptic)
[![ViGEmBus](https://img.shields.io/badge/Driver-ViGEmBus-blue)](https://github.com/nefarius/ViGEmBus/releases/latest)
[![UI](https://img.shields.io/badge/Interface-PyWebView-success)](#)
[![Haptics](https://img.shields.io/badge/Haptics-Voice--Coil%20HD-purple)](#)

## About the Project

**DualSense AC Bridge** is a Windows companion application designed to unlock the full hardware potential of the **Sony PlayStation 5 DualSense** controller in **Assetto Corsa**.

It bridges vehicle physics and telemetry directly into the gamepad, enabling steering wheel simulation via motion gyro, progressive adaptive resistance on triggers, and true high-definition voice-coil haptics.

---

## Features

* **Precision Gyroscope Steering**:
  * Steer your car smoothly by rotating the gamepad in your hands like a real racing wheel.
  * Speed sensitivity scaling to keep the vehicle calm and stable on high-speed straights.
* **Adaptive Triggers (L2 / R2)**:
  * **Brake Resistance (L2)**: progressive hydraulic pedal firmness with a solid resistance wall.
  * **ABS Vibration**: distinct tactile kicking pulsations when anti-lock brakes engage.
  * **Throttle Spring (R2)**: realistic accelerator spring return force for optimal throttle modulation.
* **True Voice-Coil HD Haptics**:
  * DualSense audio actuators reproduce detailed road physics:
  * **Kerbs & bumps**: physical road texture and kerb impact sensations.
  * **Wheel lockup**: high-frequency tire judder under heavy braking.
  * **Drift & lateral slip**: real-time sensation of rear-end breakaway and tire scrub.
  * **Gear shift thump**: crisp mechanical impulse delivered through the controller body on gear changes.
* **Telemetry Lighting (RGB & LEDs)**:
  * Dynamic lightbar color transitions reflecting engine RPM and flashing on wheel lockup.
  * 5 white player LEDs beneath the touchpad indicate the current gear.

---

## Requirements & Setup Guide

### 1. Download the Application
* Go to the [Releases](https://github.com/Xanarai/Assetto-Corsa-Dualsense-Gyro-Triggers-and-Haptic/releases/latest) page on GitHub.
* Download the latest `.zip` archive.
* Extract the archive to any folder on your PC (e.g., your Desktop or Documents).
* Settings are stored in `%LOCALAPPDATA%\DualSenseACBridge`.
* **Updating:** settings of an older version kept beside the `.exe` are migrated on first start if you unpack the new version over the old one, or copy the old `config.json` next to the new `.exe`.

### 2. Install ViGEmBus Driver (Mandatory)
The bridge creates a virtual Xbox 360 controller via the ViGEmBus system driver so Assetto Corsa can read smooth motion steering axes. Without this driver, the game will not detect input.
* **Download:** [ViGEmBus Releases on GitHub](https://github.com/nefarius/ViGEmBus/releases/latest)
* Download and run `ViGEmBus_Setup_...exe` to complete the installation.

### 3. Connect via USB Cable ONLY
> [!IMPORTANT]
> **Why is a USB cable required?**  
> True HD voice-coil haptics require 4-channel audio output to the controller's internal actuators.  
> **Windows only exposes the 4-channel Quadraphonic audio interface over a wired USB connection.**  
> *(Bluetooth only supports gyroscope steering. Neither adaptive triggers nor haptic feedback are supported over Bluetooth).*

### 4. Disable Conflicting Software
* **DS4Windows**: If installed, **fully close DS4Windows** to avoid double-input conflicts and exclusive device locks.
* **Steam Input**:
  1. Open **Steam** -> Library.
  2. Right-click **Assetto Corsa** -> **Properties**.
  3. Select the **Controller** tab.
  4. Set the dropdown override to **«Disable Steam Input»**.

---

## Windows Audio Configuration for DualSense

DualSense haptics utilize the gamepad's secondary audio channels (voice-coil actuators).

### Option A: Manual Configuration (Recommended)
1. Press `Win + R`, type `mmsys.cpl` and press **Enter** (opens classic Sound Control Panel).
2. Find **«Wireless Controller»** (DualSense):
   * If disabled, right-click -> **Enable**.
3. **CRITICAL:** Do **NOT** set Wireless Controller as your *Default Playback Device*. Keep your normal speakers/headphones as Default so game audio or music doesn't blast into the haptic motors.
4. Right-click «Wireless Controller» -> **Properties** -> **Levels** -> set volume to **100%** (essential for maximum haptic power).
5. Select «Wireless Controller» and click **Configure** (bottom-left):
   * Select **Quadraphonic (4 channels)** and complete the wizard.

---

### Option B: Built-in Setup Wizard (Experimental / Unstable)
> [!WARNING]
> The automated audio wizard may work unstably depending on Windows sound driver configurations. Configuring audio manually (Option A) is recommended.

1. Plug your DualSense in via USB and launch **DualSense AC Bridge**.
2. Click **«Setup»** on the haptic status banner.
3. The wizard will attempt to automatically configure 4-channel quadraphonic audio and set device volume to 100%.
4. Accept the Windows UAC administrator prompt when requested.

---

## Assetto Corsa / Content Manager Configuration

1. Launch **Content Manager** (or standard Assetto Corsa settings).
2. Navigate to: **Settings** -> **Assetto Corsa** -> **Controls**.
3. Select **Game Controller / Gamepad**.
4. Verify that buttons, triggers, and steering axes respond to your DualSense (gyro tilts the virtual left thumbstick).
5. Telemetry (kerbs, ABS, tire slip, gears) is gathered automatically via native Assetto Corsa Shared Memory — no extra plugins required!

---

## Quick Launch Steps

1. Plug in your DualSense controller via USB.
2. Launch **DualSense AC Bridge**.
3. Check Dashboard statuses:
   * **Controller:** `DualSense (USB)` [Connected]
   * **Assetto Corsa:** `Waiting for game...` / `Connected`
   * **Service State:** `Running`
4. (Optional) Open **«Diagnostics & Tests»** to verify trigger resistance and gyro steering angles.
5. Launch **Assetto Corsa** and hit the track!

---

## Build from Source

Requires Windows and Python 3.

```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
python build_exe.py
```
