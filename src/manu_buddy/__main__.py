"""CLI entrypoint for Manu Desktop Buddy (`python3 -m manu_buddy`)."""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
import shutil
import sys
from typing import Sequence

from manu_buddy.app import ManuBuddyApp
from manu_buddy.core.config import default_config_path, render_default_config_toml


def default_autostart_path() -> Path:
    """Return the XDG autostart desktop file path (~/.config/autostart/manu-buddy.desktop)."""
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config).expanduser() if xdg_config else Path.home() / ".config"
    return base / "autostart" / "manu-buddy.desktop"


def _desktop_quote(arg: str) -> str:
    if not arg or any(ch in arg for ch in ' \t\n"\\`$'):
        escaped = arg.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return arg


def init_config(path: str | Path | None = None, *, force: bool = False) -> tuple[Path, bool]:
    """Write a commented default config.toml. Returns ``(path, written)``."""
    target = Path(path).expanduser() if path is not None else default_config_path()
    if target.exists() and not force:
        return target, False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_default_config_toml(), encoding="utf-8")
    return target, True


def render_autostart_desktop_entry(
    *,
    python_executable: str | None = None,
    src_dir: Path | None = None,
    icon_path: Path | None = None,
    config_path: str | Path | None = None,
    installed_binary: str | Path | None = None,
) -> str:
    """Render an XDG desktop entry that launches Manu Desktop Buddy on KDE Plasma login."""
    resolved_src = (src_dir or Path(__file__).resolve().parents[1]).resolve()
    repo_root = resolved_src.parent
    is_dev_checkout = src_dir is not None or (repo_root / "assets" / "sprites" / "manifest.json").is_file()

    resolved_bin: str | None = str(installed_binary) if installed_binary is not None else None
    if resolved_bin is None and not is_dev_checkout:
        resolved_bin = shutil.which("manu-buddy")

    if resolved_bin is not None:
        icon_value = str(icon_path) if icon_path is not None else "manu-buddy"
        exec_parts = [_desktop_quote(resolved_bin)]
    else:
        py_exec = python_executable or sys.executable
        resolved_icon = icon_path
        if resolved_icon is None:
            candidate = repo_root / "assets" / "sprites" / "idle_sit" / "frame_01.png"
            if candidate.is_file():
                resolved_icon = candidate
        icon_value = str(resolved_icon) if resolved_icon is not None else "manu-buddy"
        exec_parts = [
            "env",
            _desktop_quote(f"PYTHONPATH={resolved_src}"),
            _desktop_quote(py_exec),
            "-m",
            "manu_buddy",
        ]

    if config_path is not None:
        exec_parts.extend(["--config", _desktop_quote(str(Path(config_path).expanduser()))])

    exec_line = " ".join(exec_parts)
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.0\n"
        "Name=Manu Desktop Buddy\n"
        "Comment=Lightweight living desktop pet featuring Manu\n"
        f"Exec={exec_line}\n"
        f"Icon={icon_value}\n"
        "Terminal=false\n"
        "Categories=Utility;Amusement;\n"
        "X-KDE-autostart-phase=2\n"
        "X-GNOME-Autostart-enabled=true\n"
    )


def install_autostart(
    autostart_path: str | Path | None = None,
    *,
    python_executable: str | None = None,
    src_dir: Path | None = None,
    icon_path: Path | None = None,
    config_path: str | Path | None = None,
) -> Path:
    """Create the XDG autostart desktop entry and return its path."""
    target = (
        Path(autostart_path).expanduser()
        if autostart_path is not None
        else default_autostart_path()
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    content = render_autostart_desktop_entry(
        python_executable=python_executable,
        src_dir=src_dir,
        icon_path=icon_path,
        config_path=config_path,
    )
    target.write_text(content, encoding="utf-8")
    return target


def uninstall_autostart(autostart_path: str | Path | None = None) -> tuple[Path, bool]:
    """Remove the XDG autostart desktop entry if present. Returns ``(path, removed)``."""
    target = (
        Path(autostart_path).expanduser()
        if autostart_path is not None
        else default_autostart_path()
    )
    if target.exists() or target.is_symlink():
        target.unlink()
        return target, True
    return target, False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="manu-buddy",
        description="Lightweight living desktop buddy featuring Manu on Linux Wayland.",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="Path to TOML config file (default: ~/.config/manu-buddy/config.toml).",
    )
    parser.add_argument(
        "--scale",
        type=float,
        default=None,
        help="Override sprite scale multiplier (e.g. 0.8 or 1.25).",
    )
    parser.add_argument(
        "--no-tray",
        action="store_true",
        help="Disable the KDE StatusNotifierItem system tray icon.",
    )
    parser.add_argument(
        "--no-kwin",
        action="store_true",
        help="Disable the KWin active-window bridge (bottom-of-screen roaming only).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    parser.add_argument(
        "--init-config",
        action="store_true",
        help="Write a commented default config.toml (without overwriting unless --force) and exit.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing config file when used with --init-config.",
    )
    parser.add_argument(
        "--install-autostart",
        action="store_true",
        help="Install ~/.config/autostart/manu-buddy.desktop for login autostart and exit.",
    )
    parser.add_argument(
        "--uninstall-autostart",
        action="store_true",
        help="Remove ~/.config/autostart/manu-buddy.desktop and exit.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.scale is not None and args.scale <= 0:
        parser.error("--scale must be a positive number")

    if args.install_autostart and args.uninstall_autostart:
        parser.error("Cannot combine --install-autostart and --uninstall-autostart")

    did_setup_action = False

    if args.init_config:
        target, written = init_config(args.config, force=args.force)
        if written:
            print(f"Wrote default config to {target}")
        else:
            print(f"Config already exists at {target} (use --force to overwrite)")
        did_setup_action = True

    if args.install_autostart:
        target = install_autostart(config_path=args.config)
        print(f"Installed autostart entry at {target}")
        did_setup_action = True

    if args.uninstall_autostart:
        target, removed = uninstall_autostart()
        if removed:
            print(f"Removed autostart entry at {target}")
        else:
            print(f"No autostart entry found at {target}")
        did_setup_action = True

    if did_setup_action:
        return 0

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    app = ManuBuddyApp(
        config_path=args.config,
        scale_override=args.scale,
        enable_tray=not args.no_tray,
        enable_kwin=not args.no_kwin,
    )
    return app.run()


if __name__ == "__main__":
    sys.exit(main())
