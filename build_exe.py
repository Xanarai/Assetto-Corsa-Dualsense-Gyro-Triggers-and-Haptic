"""
PyInstaller build launcher for DualSense AC Bridge.
Compiles the application into a onedir distribution via DualSenseACBridge.spec.
"""
import os
import sys
import subprocess
import shutil

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SPEC_FILE = os.path.join(BASE_DIR, "DualSenseACBridge.spec")
DIST_DIR = os.path.join(BASE_DIR, "dist")
BUILD_DIR = os.path.join(BASE_DIR, "build")
ASSETS_DIR = os.path.join(BASE_DIR, "assets")
CONFIG_JSON = os.path.join(BASE_DIR, "config.json")
OUT_DIR = os.path.join(DIST_DIR, "DualSenseACBridge")
TARGET_CONFIG = os.path.join(OUT_DIR, "config.json")

# Preserve existing user config from dist/DualSenseACBridge/config.json if it exists
existing_config_backup = None
if os.path.exists(TARGET_CONFIG):
    try:
        with open(TARGET_CONFIG, "r", encoding="utf-8") as f:
            existing_config_backup = f.read()
        print("[CONFIG] Found existing config in distribution. Backing up to preserve user settings.")
    except Exception as e:
        print(f"[CONFIG WARNING] Could not read existing config for backup: {e}")

cmd = [
    sys.executable, "-m", "PyInstaller",
    "--noconfirm",
    f"--distpath={DIST_DIR}",
    f"--workpath={BUILD_DIR}",
    SPEC_FILE
]

print("Starting optimized PyInstaller build using spec...")
print(" ".join(cmd))
res = subprocess.run(cmd, cwd=BASE_DIR)

if res.returncode == 0:
    out_dir = OUT_DIR
    out_assets = os.path.join(out_dir, "assets")
    os.makedirs(out_assets, exist_ok=True)
    for f in os.listdir(ASSETS_DIR):
        shutil.copy2(os.path.join(ASSETS_DIR, f), os.path.join(out_assets, f))

    # Restore existing user config if one was preserved, otherwise copy default config
    if existing_config_backup is not None:
        try:
            with open(TARGET_CONFIG, "w", encoding="utf-8") as f:
                f.write(existing_config_backup)
            print(f"[CONFIG] Successfully preserved existing user config: {TARGET_CONFIG}")
        except Exception as e:
            print(f"[CONFIG ERROR] Failed to restore preserved config: {e}")
    elif not os.path.exists(TARGET_CONFIG):
        shutil.copy2(CONFIG_JSON, TARGET_CONFIG)
        print(f"[CONFIG] Installed default config: {TARGET_CONFIG}")
    else:
        print(f"[CONFIG] Config already present: {TARGET_CONFIG}")

    print("\n[SUCCESS] Build completed successfully!")
    print(f"Output folder: {out_dir}")
else:
    print(f"\n[ERROR] Build failed with exit code {res.returncode}")
    sys.exit(res.returncode)
