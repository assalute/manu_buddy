# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir spec for Manu Desktop Buddy (Windows 11 portable build)."""

from pathlib import Path

SPEC_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SPEC_DIR.parent.parent

a = Analysis(
    [str(SPEC_DIR / "launcher.py")],
    pathex=[str(REPO_ROOT / "src")],
    binaries=[],
    datas=[
        (str(REPO_ROOT / "assets" / "sprites"), "assets/sprites"),
        (str(REPO_ROOT / "packaging" / "icons" / "manu-buddy.ico"), "icons"),
    ],
    hiddenimports=[
        "manu_buddy.platform.windows",
        "manu_buddy.platform.windows.win32_api",
        "manu_buddy.platform.windows.menu_win32",
        "manu_buddy.platform.windows.runner_win32",
        "manu_buddy.platform.windows.overlay_win32",
        "manu_buddy.platform.windows.window_tracker_win32",
        "manu_buddy.platform.windows.game_detector_win32",
        "manu_buddy.platform.windows.tray_win32",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "manu_buddy.platform.linux",
        "gi",
        "cairo",
        "psutil",
        "tkinter",
        "_tkinter",
        "unittest",
        "pydoc",
        "doctest",
        "test",
        "xmlrpc",
    ],
    noarchive=False,
    optimize=1,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="manu-buddy",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(REPO_ROOT / "packaging" / "icons" / "manu-buddy.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="manu-buddy",
)
