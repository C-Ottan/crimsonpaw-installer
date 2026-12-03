#!/usr/bin/env python3
"""Build a standalone Windows executable for the Crimson Paw deployer.

Produces dist/CrimsonPawDeployer.exe with the paw icon and the bundled logo.
Run from the project root:  python build_exe.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
NAME = "CrimsonPawDeployer"
ICON = os.path.join(ROOT, "app.ico")
LOGO = os.path.join(ROOT, "assets", "logo.png")


def ensure_icon():
    if os.path.exists(ICON):
        return
    from PIL import Image
    Image.open(LOGO).convert("RGBA").save(
        ICON, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64),
                     (128, 128), (256, 256)])
    print(f"[+] generated {ICON}")


def main():
    os.chdir(ROOT)
    if shutil.which("pyinstaller") is None:
        try:
            import PyInstaller  # noqa: F401
        except ImportError:
            sys.exit("PyInstaller missing — run: pip install pyinstaller")
    ensure_icon()

    sep = ";" if os.name == "nt" else ":"
    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", NAME,
        "--icon", ICON,
        "--add-data", f"{LOGO}{sep}assets",
        "--add-data", f"{ICON}{sep}.",
        "--collect-submodules", "paramiko",
        "--hidden-import", "PIL._tkinter_finder",
        "crimsonpaw_setup.py",
    ]
    print("[*] " + " ".join(args))
    subprocess.run(args, check=True)
    out = os.path.join(ROOT, "dist", NAME + (".exe" if os.name == "nt" else ""))
    print(f"\n[+] built {out}")


if __name__ == "__main__":
    main()
