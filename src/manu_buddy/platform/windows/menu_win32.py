"""Shared Win32 HMENU renderer for the declarative ``core.menu`` tree."""

from __future__ import annotations

from typing import Any

from manu_buddy.core.menu import MenuItem
from manu_buddy.platform.windows import win32_api as w32


def populate_win32_menu(hmenu: Any, items: tuple[MenuItem, ...]) -> list[Any]:
    """Populate a Win32 ``HMENU`` recursively from declarative ``MenuItem`` nodes.

    Returns created child submenu handles (which Win32 frees automatically when
    the parent ``HMENU`` is destroyed via ``DestroyMenu``).
    """
    submenus: list[Any] = []
    for item in items:
        if item.is_separator:
            w32.user32.AppendMenuW(hmenu, w32.MF_SEPARATOR, 0, None)
            continue

        if item.children:
            sub = w32.user32.CreatePopupMenu()
            if sub:
                submenus.append(sub)
                submenus.extend(populate_win32_menu(sub, item.children))
                flags = w32.MF_POPUP | (0 if item.enabled else w32.MF_GRAYED)
                w32.user32.AppendMenuW(hmenu, flags, int(sub), item.label)
            continue

        flags = w32.MF_STRING
        if not item.enabled:
            flags |= w32.MF_GRAYED
        if item.checked:
            flags |= w32.MF_CHECKED
        w32.user32.AppendMenuW(hmenu, flags, int(item.id), item.label)

    return submenus
