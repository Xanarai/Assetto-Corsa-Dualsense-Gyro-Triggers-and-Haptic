"""
PyInstaller build launcher for DualSense AC Bridge.
Compiles the application into a onedir distribution via DualSenseACBridge.spec.

Usage:
    python build_exe.py             build, keeping a config.json found in the output folder
    python build_exe.py --release   clean build without any user config, plus a versioned zip
"""
import argparse
import os
import shutil
import subprocess
import sys
import time

from DualSenseACBridge import __version__

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SPEC_FILE = os.path.join(BASE_DIR, "DualSenseACBridge.spec")
DIST_DIR = os.path.join(BASE_DIR, "dist")
BUILD_DIR = os.path.join(BASE_DIR, "build")
ASSETS_DIR = os.path.join(BASE_DIR, "assets")
APP_NAME = "DualSenseACBridge"
OUT_DIR = os.path.join(DIST_DIR, APP_NAME)


def backup_user_config() -> str | None:
    """Copies a config.json out of the output folder, which PyInstaller wipes. Returns the copy's path."""
    # v1.2.0 actually read and wrote the _internal copy, so that one holds the user's settings
    for source in (os.path.join(OUT_DIR, "_internal", "config.json"), os.path.join(OUT_DIR, "config.json")):
        if os.path.exists(source):
            backup = os.path.join(DIST_DIR, f"config.backup-{time.strftime('%Y%m%d-%H%M%S')}.json")
            shutil.copy2(source, backup)
            print(f"[CONFIG] Backed up {source} to {backup}")
            return backup
    return None


def restore_user_config(backup: str):
    """Puts the backed up config next to the executable, where the app migrates it from."""
    target = os.path.join(OUT_DIR, "config.json")
    os.makedirs(OUT_DIR, exist_ok=True)
    shutil.copy2(backup, target)
    os.remove(backup)
    print(f"[CONFIG] Preserved existing user config: {target}")


def find_forbidden_files(folder: str) -> list[str]:
    """Lists files that must never be published: user configs and the outdated ViGEmBus installers."""
    return [
        os.path.join(root, name)
        for root, _, names in os.walk(folder)
        for name in names
        if name.lower() == "config.json" or name.lower().startswith("vigembussetup")
    ]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build DualSense AC Bridge")
    parser.add_argument("--release", action="store_true", help="build without any user config and create the release zip")
    args = parser.parse_args(argv)

    backup = backup_user_config()

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        f"--distpath={DIST_DIR}",
        f"--workpath={BUILD_DIR}",
        SPEC_FILE
    ]
    print("Starting optimized PyInstaller build using spec...")
    print(" ".join(cmd))
    returncode = subprocess.run(cmd, cwd=BASE_DIR).returncode

    if backup and not args.release:
        restore_user_config(backup)

    if returncode != 0:
        print(f"\n[ERROR] Build failed with exit code {returncode}")
        return returncode

    shutil.copytree(ASSETS_DIR, os.path.join(OUT_DIR, "assets"), dirs_exist_ok=True)

    if args.release:
        forbidden = find_forbidden_files(OUT_DIR)
        if forbidden:
            print("\n[ERROR] Release folder contains files that must not be published:")
            print("\n".join(forbidden))
            return 1
        archive = shutil.make_archive(
            os.path.join(DIST_DIR, f"{APP_NAME}-v{__version__}"), "zip", root_dir=DIST_DIR, base_dir=APP_NAME
        )
        print(f"Release archive: {archive}")

    print("\n[SUCCESS] Build completed successfully!")
    print(f"Output folder: {OUT_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
