"""Элементы автозагрузки из реестра (Run) и их отключение.

Записи НЕ удаляются. Отключение делается так же, как в Диспетчере задач:
через значение REG_BINARY в ключе ...\\Explorer\\StartupApproved\\Run(32).
Первый байт: чётный (0x02) — включено, нечётный (0x03) — отключено.
Поэтому любое изменение полностью обратимо.
"""

from __future__ import annotations

import os
import re
import struct
import time
from dataclasses import dataclass
from typing import Optional

try:
    import winreg  # type: ignore[import-not-found]
except ImportError:  # не Windows
    winreg = None  # type: ignore[assignment]

_CV = r"Microsoft\Windows\CurrentVersion"

# (область, ключ Run, ключ StartupApproved)
RUN_LOCATIONS = [
    ("HKCU", rf"Software\{_CV}\Run", rf"Software\{_CV}\Explorer\StartupApproved\Run"),
    ("HKLM", rf"SOFTWARE\{_CV}\Run", rf"SOFTWARE\{_CV}\Explorer\StartupApproved\Run"),
    ("HKLM", rf"SOFTWARE\WOW6432Node\{_CV}\Run", rf"SOFTWARE\{_CV}\Explorer\StartupApproved\Run32"),
]

ENABLED_BLOB = b"\x02" + b"\x00" * 11
_EXE_RE = re.compile(r"^(.+?\.(?:exe|com|bat|cmd|vbs|js|lnk))(?=\s|$)", re.IGNORECASE)


@dataclass
class StartupItem:
    name: str
    command: str
    scope: str
    run_key: str
    approved_key: str
    enabled: bool
    exe_path: Optional[str]
    exe_size: Optional[int]

    @property
    def uid(self) -> str:
        return f"{self.scope}|{self.run_key}|{self.name}"

    @property
    def location(self) -> str:
        suffix = " (32-бит)" if "WOW6432Node" in self.run_key else ""
        return f"{self.scope}\\...\\Run{suffix}"

    @property
    def impact(self) -> str:
        """Грубая оценка «тяжести» по размеру исполняемого файла."""
        if self.exe_size is None:
            return "Файл не найден"
        mb = self.exe_size / (1024 * 1024)
        if mb >= 50:
            return "Высокое"
        if mb >= 10:
            return "Среднее"
        return "Низкое"


def extract_executable(command: str) -> str:
    cmd = os.path.expandvars(command.strip())
    if cmd.startswith('"'):
        end = cmd.find('"', 1)
        return cmd[1:end] if end > 0 else cmd[1:]
    match = _EXE_RE.match(cmd)
    if match:
        return match.group(1)
    return cmd.split(" ", 1)[0]


def is_enabled_blob(data: Optional[bytes]) -> bool:
    if not data:
        return True  # нет записи в StartupApproved — значит включено
    return (data[0] & 1) == 0


def disabled_blob(now: Optional[float] = None) -> bytes:
    # FILETIME: интервалы по 100 нс с 01.01.1601
    filetime = int(((now if now is not None else time.time()) + 11644473600) * 10_000_000)
    return b"\x03\x00\x00\x00" + struct.pack("<Q", filetime)


def _hive(scope: str):
    assert winreg is not None
    return winreg.HKEY_CURRENT_USER if scope == "HKCU" else winreg.HKEY_LOCAL_MACHINE


def _read_approved(scope: str, approved_key: str, name: str) -> Optional[bytes]:
    assert winreg is not None
    try:
        with winreg.OpenKey(_hive(scope), approved_key, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            value, vtype = winreg.QueryValueEx(key, name)
            return bytes(value) if vtype == winreg.REG_BINARY else None
    except OSError:
        return None


def list_startup_items() -> list[StartupItem]:
    if winreg is None:
        return []
    items: list[StartupItem] = []
    for scope, run_key, approved_key in RUN_LOCATIONS:
        try:
            key = winreg.OpenKey(_hive(scope), run_key, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
        except OSError:
            continue
        with key:
            index = 0
            while True:
                try:
                    name, value, vtype = winreg.EnumValue(key, index)
                except OSError:
                    break
                index += 1
                if not name or vtype not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                    continue
                command = str(value)
                exe = extract_executable(command)
                try:
                    size: Optional[int] = os.path.getsize(exe)
                except OSError:
                    size = None
                items.append(StartupItem(
                    name=name, command=command, scope=scope, run_key=run_key,
                    approved_key=approved_key,
                    enabled=is_enabled_blob(_read_approved(scope, approved_key, name)),
                    exe_path=exe, exe_size=size,
                ))
    items.sort(key=lambda i: (i.exe_size or 0), reverse=True)
    return items


def set_item_enabled(item: StartupItem, enabled: bool) -> None:
    """Включает/отключает элемент. Бросает OSError при ошибке доступа."""
    if winreg is None:
        raise OSError("Реестр Windows недоступен")
    data = ENABLED_BLOB if enabled else disabled_blob()
    with winreg.CreateKeyEx(_hive(item.scope), item.approved_key, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as key:
        winreg.SetValueEx(key, item.name, 0, winreg.REG_BINARY, data)
    item.enabled = enabled
