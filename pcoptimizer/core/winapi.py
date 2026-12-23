"""Обёртки над Shell API: корзина."""

from __future__ import annotations

import ctypes

from .admin import IS_WINDOWS

SHERB_NOCONFIRMATION = 0x00000001
SHERB_NOPROGRESSUI = 0x00000002
SHERB_NOSOUND = 0x00000004
E_UNEXPECTED = 0x8000FFFF  # возвращается, если корзина уже пуста


class SHQUERYRBINFO(ctypes.Structure):
    # В shellapi.h для 32-битной сборки структура упакована по 1 байту.
    if ctypes.sizeof(ctypes.c_void_p) == 4:
        _pack_ = 1
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("i64Size", ctypes.c_int64),
        ("i64NumItems", ctypes.c_int64),
    ]


def recycle_bin_info() -> tuple[int, int]:
    """(размер в байтах, количество объектов) по всем дискам."""
    if not IS_WINDOWS:
        return 0, 0
    info = SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(SHQUERYRBINFO)
    try:
        hr = ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info))  # type: ignore[attr-defined]
    except Exception:
        return 0, 0
    if hr != 0:
        return 0, 0
    return int(info.i64Size), int(info.i64NumItems)


def empty_recycle_bin() -> tuple[bool, str]:
    if not IS_WINDOWS:
        return False, "Доступно только в Windows"
    flags = SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND
    try:
        hr = ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, flags)  # type: ignore[attr-defined]
    except Exception as exc:
        return False, str(exc)
    hr &= 0xFFFFFFFF
    if hr == 0:
        return True, "Корзина очищена"
    if hr == E_UNEXPECTED:
        return True, "Корзина уже пуста"
    return False, f"SHEmptyRecycleBinW вернул HRESULT 0x{hr:08X}"
