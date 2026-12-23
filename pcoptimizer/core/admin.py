"""Проверка прав администратора и перезапуск с запросом UAC."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys

IS_WINDOWS = os.name == "nt"

# Флаг, который передаётся повышенному экземпляру, чтобы исключить
# бесконечный цикл перезапусков, если UAC по какой-то причине не дал прав.
NO_ELEVATE_FLAG = "--no-elevate"


def is_admin() -> bool:
    """True, если процесс запущен с правами администратора."""
    if not IS_WINDOWS:
        try:
            return os.geteuid() == 0  # type: ignore[attr-defined]
        except AttributeError:
            return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    except Exception:
        return False


def _build_relaunch_command() -> tuple[str, str]:
    """Возвращает (исполняемый файл, строка параметров) для перезапуска."""
    args = [a for a in sys.argv[1:] if a != NO_ELEVATE_FLAG]
    if getattr(sys, "frozen", False):
        # Собранный PyInstaller .exe — запускаем сам себя.
        params = args
    else:
        # Запуск из исходников: python.exe <путь к main.py> [аргументы]
        params = [os.path.abspath(sys.argv[0])] + args
    params.append(NO_ELEVATE_FLAG)
    return sys.executable, subprocess.list2cmdline(params)


def relaunch_as_admin() -> bool:
    """Перезапускает программу через ShellExecuteW(verb="runas").

    Возвращает True, если новый процесс успешно запущен (пользователь
    подтвердил UAC). Текущий процесс после этого должен завершиться.
    """
    if not IS_WINDOWS:
        return False
    exe, params = _build_relaunch_command()
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(  # type: ignore[attr-defined]
            None, "runas", exe, params, os.getcwd(), 1
        )
    except Exception:
        return False
    # ShellExecuteW возвращает значение > 32 при успехе.
    return int(rc) > 32
