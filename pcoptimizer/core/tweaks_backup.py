"""Резервное копирование и безопасный откат твиков оптимизации Windows.

Перед изменением любого параметра реестра, службы, схемы питания,
параметра TCP/IP или системных флагов сохраняется его исходное состояние в JSON:
    %LocalAppData%\\PCOptimizer\\backups\\optimization_backup.json

Первоначальный (эталонный) снимок ключа НЕ перезаписывается при повторном
применении твиков — добавляются только ранее не сохранённые ключи.
"""

from __future__ import annotations

import base64
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from ..modules.base import Context, ModuleResult
from .admin import IS_WINDOWS
from .events import Level
from .system import _ps_quote, run, run_powershell, windows_tool

try:
    import winreg  # type: ignore[import-not-found]
except ImportError:  # не Windows
    winreg = None  # type: ignore[assignment]

NOT_EXIST = "NOT_EXIST"
BACKUP_VERSION = 2

_GUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_SCHEME_NAME_RE = re.compile(r"\(([^)]+)\)")
_HEX_DWORD_RE = re.compile(r"0x[0-9a-fA-F]{8}")

_AUTOTUNING_RU_MAP = {
    "normal": "normal",
    "disabled": "disabled",
    "restricted": "restricted",
    "highlyrestricted": "highlyrestricted",
    "experimental": "experimental",
    "нормальный": "normal",
    "отключен": "disabled",
    "отключено": "disabled",
    "ограниченный": "restricted",
    "сильно ограниченный": "highlyrestricted",
    "экспериментальный": "experimental",
}


def default_backup_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "PCOptimizer" / "backups" / "optimization_backup.json"


# ==================================================================== registry
def _hive_handle(hive: str) -> Any:
    assert winreg is not None
    upper = hive.upper()
    if upper in ("HKLM", "HKEY_LOCAL_MACHINE"):
        return winreg.HKEY_LOCAL_MACHINE
    if upper in ("HKCU", "HKEY_CURRENT_USER"):
        return winreg.HKEY_CURRENT_USER
    raise ValueError(f"Неподдерживаемый раздел реестра: {hive}")


def reg_type_name(vtype: int) -> str:
    if winreg is None:
        return "UNKNOWN"
    mapping = {
        winreg.REG_SZ: "REG_SZ",
        winreg.REG_EXPAND_SZ: "REG_EXPAND_SZ",
        winreg.REG_DWORD: "REG_DWORD",
        winreg.REG_QWORD: "REG_QWORD",
        winreg.REG_BINARY: "REG_BINARY",
        winreg.REG_MULTI_SZ: "REG_MULTI_SZ",
    }
    return mapping.get(vtype, f"TYPE_{vtype}")


def reg_type_from_name(name: str) -> int:
    assert winreg is not None
    mapping = {
        "REG_SZ": winreg.REG_SZ,
        "REG_EXPAND_SZ": winreg.REG_EXPAND_SZ,
        "REG_DWORD": winreg.REG_DWORD,
        "REG_QWORD": winreg.REG_QWORD,
        "REG_BINARY": winreg.REG_BINARY,
        "REG_MULTI_SZ": winreg.REG_MULTI_SZ,
    }
    if name not in mapping:
        raise ValueError(f"Неподдерживаемый тип реестра: {name}")
    return mapping[name]


def read_reg_value(hive: str, path: str, name: str) -> tuple[bool, Any, Optional[str]]:
    """Читает параметр реестра. Возвращает (exists, value_json_safe, type_name)."""
    if winreg is None:
        return False, NOT_EXIST, None
    try:
        access = winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        with winreg.OpenKey(_hive_handle(hive), path, 0, access) as key:
            value, vtype = winreg.QueryValueEx(key, name)
            tname = reg_type_name(vtype)
            if vtype == winreg.REG_BINARY:
                value = base64.b64encode(bytes(value)).decode("ascii")
            elif vtype == winreg.REG_DWORD:
                value = int(value) & 0xFFFFFFFF
            elif vtype == winreg.REG_QWORD:
                value = int(value)
            elif vtype == winreg.REG_MULTI_SZ:
                value = list(value)
            return True, value, tname
    except OSError:
        return False, NOT_EXIST, None


def write_reg_value(hive: str, path: str, name: str, value: Any, type_name: str) -> None:
    """Создаёт ключ при необходимости и записывает значение в реестр."""
    if winreg is None:
        raise OSError("Запись в реестр поддерживается только в Windows.")
    vtype = reg_type_from_name(type_name)
    if type_name == "REG_BINARY" and isinstance(value, str):
        raw_val: Any = base64.b64decode(value.encode("ascii"))
    elif type_name == "REG_DWORD":
        raw_val = int(value) & 0xFFFFFFFF
    elif type_name == "REG_QWORD":
        raw_val = int(value)
    elif type_name in ("REG_SZ", "REG_EXPAND_SZ"):
        raw_val = str(value)
    elif type_name == "REG_MULTI_SZ":
        raw_val = [str(x) for x in value]
    else:
        raw_val = value
    access = winreg.KEY_SET_VALUE | winreg.KEY_CREATE_SUB_KEY | winreg.KEY_WOW64_64KEY
    with winreg.CreateKeyEx(_hive_handle(hive), path, 0, access) as key:
        winreg.SetValueEx(key, name, 0, vtype, raw_val)


def delete_reg_value(hive: str, path: str, name: str) -> bool:
    """Удаляет значение из реестра. Возвращает True если удалено или уже отсутствовало."""
    if winreg is None:
        return False
    try:
        access = winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY
        with winreg.OpenKey(_hive_handle(hive), path, 0, access) as key:
            winreg.DeleteValue(key, name)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def list_active_tcp_interfaces() -> list[str]:
    """Возвращает список путей к активным сетевым интерфейсам в реестре."""
    if winreg is None:
        return []
    base = r"SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces"
    active: list[str] = []
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, base, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        ) as root:
            idx = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(root, idx)
                except OSError:
                    break
                idx += 1
                sub_path = f"{base}\\{sub_name}"
                try:
                    with winreg.OpenKey(
                        winreg.HKEY_LOCAL_MACHINE, sub_path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY
                    ) as sk:
                        ips: list[str] = []
                        for val_name in ("DhcpIPAddress", "IPAddress"):
                            try:
                                val, _ = winreg.QueryValueEx(sk, val_name)
                                if isinstance(val, str):
                                    ips.append(val)
                                elif isinstance(val, list):
                                    ips.extend(str(x) for x in val)
                            except OSError:
                                pass
                        if any(ip.strip() and ip.strip() != "0.0.0.0" for ip in ips):
                            active.append(sub_path)
                except OSError:
                    continue
    except OSError:
        return []
    return active


def list_pci_high_speed_devices() -> list[str]:
    """Возвращает пути в HKLM к PCI-устройствам GPU и NVMe/Storage для MSI-режима."""
    if winreg is None:
        return []
    base = r"SYSTEM\CurrentControlSet\Enum\PCI"
    found: list[str] = []
    target_classes = {"display", "hdc", "scsiadapter"}
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, base, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        ) as pci_root:
            i = 0
            while True:
                try:
                    dev_id = winreg.EnumKey(pci_root, i)
                except OSError:
                    break
                i += 1
                dev_path = f"{base}\\{dev_id}"
                try:
                    with winreg.OpenKey(
                        winreg.HKEY_LOCAL_MACHINE, dev_path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY
                    ) as dev_key:
                        j = 0
                        while True:
                            try:
                                inst = winreg.EnumKey(dev_key, j)
                            except OSError:
                                break
                            j += 1
                            inst_path = f"{dev_path}\\{inst}"
                            try:
                                with winreg.OpenKey(
                                    winreg.HKEY_LOCAL_MACHINE,
                                    inst_path,
                                    0,
                                    winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
                                ) as ik:
                                    cls_val, _ = winreg.QueryValueEx(ik, "Class")
                                    if str(cls_val).strip().lower() in target_classes:
                                        found.append(inst_path)
                            except OSError:
                                continue
                except OSError:
                    continue
    except OSError:
        return []
    return found


def list_class_subkeys(class_guid: str) -> list[str]:
    """Возвращает числовые подразделы (0000, 0001...) для класса устройств в реестре."""
    if winreg is None:
        return []
    base = rf"SYSTEM\CurrentControlSet\Control\Class\{class_guid}"
    paths: list[str] = []
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, base, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        ) as root:
            idx = 0
            while True:
                try:
                    sub = winreg.EnumKey(root, idx)
                except OSError:
                    break
                idx += 1
                if sub.isdigit() and len(sub) == 4:
                    paths.append(f"{base}\\{sub}")
    except OSError:
        return []
    return paths


def reg_entry_id(hive: str, path: str, name: str) -> str:
    return f"{hive.upper()}\\{path}::{name}"


# ==================================================================== services
def query_service_state(name: str) -> dict[str, Any]:
    """Читает StartType и Status службы Windows."""
    if not IS_WINDOWS:
        return {"exists": False, "name": name, "start_type": NOT_EXIST, "status": NOT_EXIST}
    q = _ps_quote(name)
    rc, out, _ = run_powershell(
        f"$s = Get-Service -Name {q} -ErrorAction SilentlyContinue\n"
        "if (-not $s) { '{\"exists\":false}' } else {\n"
        "  @{ exists = $true; name = [string]$s.Name; "
        "start_type = [string]$s.StartType; status = [string]$s.Status } | ConvertTo-Json -Compress\n"
        "}",
        timeout=30,
    )
    if rc == 0:
        for line in reversed(out.strip().splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    data = json.loads(line)
                    if not data.get("exists"):
                        return {"exists": False, "name": name, "start_type": NOT_EXIST, "status": NOT_EXIST}
                    return {
                        "exists": True,
                        "name": str(data.get("name") or name),
                        "start_type": str(data.get("start_type") or ""),
                        "status": str(data.get("status") or ""),
                    }
                except ValueError:
                    break
    return {"exists": False, "name": name, "start_type": NOT_EXIST, "status": NOT_EXIST}


def set_service_state(name: str, start_type: str, *, stop: bool = False, start: bool = False) -> tuple[bool, str]:
    """Меняет тип запуска и при необходимости останавливает/запускает службу."""
    if not IS_WINDOWS:
        return False, "Не Windows"
    q = _ps_quote(name)
    st = _ps_quote(start_type)
    lines = [
        f"$s = Get-Service -Name {q} -ErrorAction SilentlyContinue",
        "if (-not $s) { 'MISSING' } else {",
        "  try {",
    ]
    if stop:
        lines.append(f"    Stop-Service -Name {q} -Force -ErrorAction SilentlyContinue")
    if start_type and start_type != NOT_EXIST:
        lines.append(f"    Set-Service -Name {q} -StartupType {st} -ErrorAction Stop")
    if start:
        lines.append(f"    Start-Service -Name {q} -ErrorAction SilentlyContinue")
    lines += [
        "    'OK'",
        "  } catch { 'ERR: ' + $_.Exception.Message }",
        "}",
    ]
    rc, out, err = run_powershell("\n".join(lines), timeout=60)
    text = out.strip().splitlines()[-1] if out.strip() else err.strip()
    return text == "OK", text


# ==================================================================== powercfg
def get_active_power_scheme() -> Optional[dict[str, str]]:
    """Возвращает {'guid': ..., 'name': ...} активной схемы питания."""
    if not IS_WINDOWS:
        return None
    rc, out = run([windows_tool("powercfg.exe"), "/getactivescheme"], timeout=20)
    if rc != 0:
        return None
    m_guid = _GUID_RE.search(out)
    if not m_guid:
        return None
    m_name = _SCHEME_NAME_RE.search(out)
    return {
        "guid": m_guid.group(0).lower(),
        "name": m_name.group(1).strip() if m_name else "",
    }


def list_power_schemes() -> list[dict[str, Any]]:
    """Список всех схем питания системы."""
    if not IS_WINDOWS:
        return []
    rc, out = run([windows_tool("powercfg.exe"), "/list"], timeout=20)
    if rc != 0:
        return []
    schemes: list[dict[str, Any]] = []
    for line in out.splitlines():
        m_guid = _GUID_RE.search(line)
        if not m_guid:
            continue
        m_name = _SCHEME_NAME_RE.search(line)
        schemes.append({
            "guid": m_guid.group(0).lower(),
            "name": m_name.group(1).strip() if m_name else "",
            "active": "*" in line,
        })
    return schemes


def set_active_power_scheme(guid: str) -> tuple[bool, str]:
    if not IS_WINDOWS:
        return False, "Не Windows"
    rc, out = run([windows_tool("powercfg.exe"), "/setactive", guid], timeout=20)
    return rc == 0, out.strip()


def duplicate_power_scheme(source_guid: str) -> tuple[Optional[str], str]:
    if not IS_WINDOWS:
        return None, "Не Windows"
    rc, out = run([windows_tool("powercfg.exe"), "-duplicatescheme", source_guid], timeout=30)
    if rc != 0:
        return None, out.strip()
    m_guid = _GUID_RE.search(out)
    return (m_guid.group(0).lower() if m_guid else None), out.strip()


def get_power_setting_index(subgroup: str, setting: str) -> Optional[dict[str, int]]:
    """Читает текущие AC и DC индексы параметра питания (языконезависимо)."""
    if not IS_WINDOWS:
        return None
    rc, out = run([windows_tool("powercfg.exe"), "/query", "SCHEME_CURRENT", subgroup, setting], timeout=20)
    if rc != 0:
        return None
    idx_pos = out.lower().rfind(setting.lower())
    tail = out[idx_pos:] if idx_pos >= 0 else out
    hex_vals = _HEX_DWORD_RE.findall(tail)
    if len(hex_vals) < 2:
        return None
    return {"ac": int(hex_vals[-2], 16), "dc": int(hex_vals[-1], 16)}


def set_power_setting_index(subgroup: str, setting: str, ac: int, dc: Optional[int] = None) -> tuple[bool, str]:
    if not IS_WINDOWS:
        return False, "Не Windows"
    pcfg = windows_tool("powercfg.exe")
    rc1, out1 = run([pcfg, "/setacvalueindex", "SCHEME_CURRENT", subgroup, setting, str(int(ac))], timeout=20)
    if rc1 != 0:
        return False, out1.strip()
    if dc is not None:
        rc2, out2 = run([pcfg, "/setdcvalueindex", "SCHEME_CURRENT", subgroup, setting, str(int(dc))], timeout=20)
        if rc2 != 0:
            return False, out2.strip()
    rc3, out3 = run([pcfg, "/setactive", "SCHEME_CURRENT"], timeout=20)
    return rc3 == 0, out3.strip()


# ==================================================================== netsh TCP & extreme state helpers
def get_tcp_autotuning() -> Optional[str]:
    """Возвращает текущий уровень autotuninglevel (например, 'normal')."""
    if not IS_WINDOWS:
        return None
    rc, out = run([windows_tool("netsh.exe"), "int", "tcp", "show", "global"], timeout=20)
    if rc != 0:
        return None
    for line in out.splitlines():
        low = line.lower()
        if "auto-tuning" in low or "автонастройк" in low:
            if ":" in line:
                val = line.split(":", 1)[1].strip().lower()
                if val in _AUTOTUNING_RU_MAP:
                    return _AUTOTUNING_RU_MAP[val]
                return val
    return None


def set_tcp_autotuning(level: str) -> tuple[bool, str]:
    if not IS_WINDOWS:
        return False, "Не Windows"
    rc, out = run(
        [windows_tool("netsh.exe"), "int", "tcp", "set", "global", f"autotuninglevel={level}"], timeout=20
    )
    return rc == 0, out.strip()


def get_memory_compression_enabled() -> Optional[bool]:
    if not IS_WINDOWS:
        return None
    rc, out, _ = run_powershell("(Get-MMAgent).MemoryCompression", timeout=20)
    if rc != 0:
        return None
    val = out.strip().lower()
    if val in ("true", "1"):
        return True
    if val in ("false", "0"):
        return False
    return None


def set_memory_compression_enabled(enabled: bool) -> tuple[bool, str]:
    if not IS_WINDOWS:
        return False, "Не Windows"
    cmd = "Enable-MMAgent -MemoryCompression" if enabled else "Disable-MMAgent -MemoryCompression"
    rc, out, err = run_powershell(cmd, timeout=30)
    return rc == 0, (out or err).strip()


def get_bcd_dynamic_tick_disabled() -> Optional[bool]:
    if not IS_WINDOWS:
        return None
    rc, out = run([windows_tool("bcdedit.exe"), "/enum", "{current}"], timeout=20)
    if rc != 0:
        return None
    for line in out.splitlines():
        low = line.lower()
        if "disabledynamictick" in low:
            return "yes" in low or "true" in low or "1" in low
    return False


def set_bcd_dynamic_tick_disabled(disabled: bool) -> tuple[bool, str]:
    if not IS_WINDOWS:
        return False, "Не Windows"
    bcd = windows_tool("bcdedit.exe")
    if disabled:
        rc, out = run([bcd, "/set", "disabledynamictick", "yes"], timeout=20)
    else:
        rc, out = run([bcd, "/deletevalue", "disabledynamictick"], timeout=20)
    return rc == 0, out.strip()


def get_hibernation_enabled() -> Optional[bool]:
    ex, val, _ = read_reg_value("HKLM", r"SYSTEM\CurrentControlSet\Control\Power", "HibernateEnabled")
    if not ex:
        return None
    return int(val) == 1


def set_hibernation_enabled(enabled: bool) -> tuple[bool, str]:
    if not IS_WINDOWS:
        return False, "Не Windows"
    rc, out = run([windows_tool("powercfg.exe"), "/h", "on" if enabled else "off"], timeout=20)
    return rc == 0, out.strip()


def get_teredo_disabled() -> Optional[bool]:
    if not IS_WINDOWS:
        return None
    rc, out = run([windows_tool("netsh.exe"), "interface", "teredo", "show", "state"], timeout=20)
    if rc != 0:
        return None
    low = out.lower()
    return "disabled" in low or "отключен" in low


def set_teredo_disabled(disabled: bool) -> tuple[bool, str]:
    if not IS_WINDOWS:
        return False, "Не Windows"
    state = "disabled" if disabled else "default"
    rc, out = run([windows_tool("netsh.exe"), "interface", "teredo", "set", "state", state], timeout=20)
    return rc == 0, out.strip()


# ==================================================================== backup manager
def _empty_data() -> dict[str, Any]:
    now = datetime.now().isoformat(timespec="seconds")
    return {
        "version": BACKUP_VERSION,
        "created_at": now,
        "updated_at": now,
        "registry": {},
        "services": {},
        "power_scheme": None,
        "power_settings": {},
        "netsh": {},
        "system_flags": {},
    }


class TweaksBackup:
    """Управляет эталонным JSON-бэкапом исходных настроек Windows."""

    def __init__(self, path: Optional[Path | str] = None) -> None:
        self.path = Path(path) if path is not None else default_backup_path()
        self.data: dict[str, Any] = _empty_data()
        self.load()

    def load(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    base = _empty_data()
                    for k in ("version", "created_at", "updated_at", "power_scheme"):
                        if k in raw:
                            base[k] = raw[k]
                    for k in ("registry", "services", "power_settings", "netsh", "system_flags"):
                        if isinstance(raw.get(k), dict):
                            base[k] = raw[k]
                    self.data = base
                    return self.data
            except (OSError, ValueError):
                pass
        self.data = _empty_data()
        return self.data

    def save(self) -> None:
        self.data["updated_at"] = datetime.now().isoformat(timespec="seconds")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def has_entries(self) -> bool:
        return bool(
            self.data.get("registry")
            or self.data.get("services")
            or self.data.get("power_scheme")
            or self.data.get("power_settings")
            or self.data.get("netsh")
            or self.data.get("system_flags")
        )

    def summary(self) -> dict[str, int]:
        return {
            "registry": len(self.data.get("registry", {})),
            "services": len(self.data.get("services", {})),
            "power_scheme": 1 if self.data.get("power_scheme") else 0,
            "power_settings": len(self.data.get("power_settings", {})),
            "netsh": len(self.data.get("netsh", {})),
            "system_flags": len(self.data.get("system_flags", {})),
        }

    # ---- запись (строго без перезаписи эталона!) ----
    def record_registry(self, hive: str, path: str, name: str) -> bool:
        key = reg_entry_id(hive, path, name)
        if key in self.data["registry"]:
            return False
        exists, value, tname = read_reg_value(hive, path, name)
        self.data["registry"][key] = {
            "hive": hive.upper(),
            "path": path,
            "name": name,
            "exists": exists,
            "value": value,
            "type": tname,
        }
        return True

    def record_service(self, name: str) -> bool:
        key = name.lower()
        if key in self.data["services"]:
            return False
        self.data["services"][key] = query_service_state(name)
        return True

    def record_power_scheme(self) -> bool:
        if self.data.get("power_scheme") is not None:
            return False
        scheme = get_active_power_scheme()
        if scheme is None:
            return False
        self.data["power_scheme"] = scheme
        return True

    def record_power_setting(self, subgroup: str, setting: str) -> bool:
        key = f"{subgroup.lower()}|{setting.lower()}"
        if key in self.data["power_settings"]:
            return False
        idx = get_power_setting_index(subgroup, setting)
        if idx is None:
            return False
        self.data["power_settings"][key] = {
            "subgroup": subgroup.lower(),
            "setting": setting.lower(),
            "ac": idx["ac"],
            "dc": idx["dc"],
        }
        return True

    def record_netsh_autotuning(self) -> bool:
        if "autotuninglevel" in self.data["netsh"]:
            return False
        level = get_tcp_autotuning()
        if level is None:
            return False
        self.data["netsh"]["autotuninglevel"] = level
        return True

    def record_system_flag(self, flag_name: str, value: Any) -> bool:
        if flag_name in self.data["system_flags"] or value is None:
            return False
        self.data["system_flags"][flag_name] = value
        return True


def restore_defaults(ctx: Context, backup_path: Optional[Path | str] = None) -> ModuleResult:
    """Откатывает все изменённые параметры реестра, службы, питание, TCP/IP и системные флаги."""
    backup = TweaksBackup(backup_path)
    if not backup.path.exists() or not backup.has_entries():
        msg = f"Файл резервной копии не найден или пуст ({backup.path}). Откатывать нечего."
        ctx.log(msg, Level.WARN)
        return ModuleResult(success=False, message=msg)

    counts = backup.summary()
    ctx.log(
        f"Загрузка резервной копии от {backup.data.get('created_at', '—')} "
        f"(реестр: {counts['registry']}, службы: {counts['services']}, "
        f"схема питания: {counts['power_scheme']}, параметры питания: {counts['power_settings']}, "
        f"TCP/IP: {counts['netsh']}, системные флаги: {counts['system_flags']})",
        Level.HEAD,
    )

    restored = 0
    failures = 0

    # 1. Реестр
    for key, entry in backup.data.get("registry", {}).items():
        if ctx.cancelled:
            break
        hive = entry["hive"]
        path = entry["path"]
        name = entry["name"]
        exists = bool(entry.get("exists"))
        if ctx.dry_run:
            action = (
                f"установить {entry.get('value')} ({entry.get('type')})"
                if exists
                else "удалить значение (отсутствовало)"
            )
            ctx.log(f"   [Симуляция] Реестр {key} → {action}", Level.CMD)
            restored += 1
            continue
        try:
            if exists:
                write_reg_value(hive, path, name, entry["value"], entry["type"])
                ctx.log(f"   Реестр восстановлен: {key} = {entry['value']}", Level.OK)
            else:
                if delete_reg_value(hive, path, name):
                    ctx.log(f"   Реестр удалён (исходно отсутствовал): {key}", Level.OK)
                else:
                    raise OSError("Не удалось удалить значение реестра")
            restored += 1
        except Exception as exc:
            failures += 1
            ctx.log(f"   Ошибка отката {key}: {exc}", Level.WARN)

    # 2. Службы
    for _, entry in backup.data.get("services", {}).items():
        if ctx.cancelled:
            break
        svc_name = entry.get("name", "")
        if not entry.get("exists") or entry.get("start_type") == NOT_EXIST:
            ctx.log(f"   Служба {svc_name}: исходно отсутствовала, пропуск.", Level.DEBUG)
            continue
        orig_start = entry.get("start_type", "Manual")
        orig_status = entry.get("status", "Stopped")
        should_start = orig_status.lower() == "running"
        if ctx.dry_run:
            extra = " и запустить" if should_start else ""
            ctx.log(f"   [Симуляция] Служба {svc_name} → {orig_start}{extra}", Level.CMD)
            restored += 1
            continue
        ok, msg = set_service_state(svc_name, orig_start, start=should_start)
        if ok:
            restored += 1
            ctx.log(f"   Служба {svc_name} восстановлена ({orig_start}, {orig_status}).", Level.OK)
        else:
            failures += 1
            ctx.log(f"   Ошибка отката службы {svc_name}: {msg}", Level.WARN)

    # 3. Схема питания
    scheme = backup.data.get("power_scheme")
    if scheme and scheme.get("guid") and not ctx.cancelled:
        guid = scheme["guid"]
        sname = scheme.get("name", "")
        if ctx.dry_run:
            ctx.log(f"   [Симуляция] Схема питания → {sname or guid} ({guid})", Level.CMD)
            restored += 1
        else:
            ok, msg = set_active_power_scheme(guid)
            if ok:
                restored += 1
                ctx.log(f"   Активная схема питания восстановлена: {sname or guid}", Level.OK)
            else:
                failures += 1
                ctx.log(f"   Не удалось восстановить схему питания {guid}: {msg}", Level.WARN)

    # 4. Параметры powercfg (PCIe ASPM, USB Selective Suspend)
    for key, entry in backup.data.get("power_settings", {}).items():
        if ctx.cancelled:
            break
        sg, st = entry["subgroup"], entry["setting"]
        ac, dc = entry.get("ac", 0), entry.get("dc")
        if ctx.dry_run:
            ctx.log(f"   [Симуляция] Параметр питания {key} → AC={ac}, DC={dc}", Level.CMD)
            restored += 1
            continue
        ok, msg = set_power_setting_index(sg, st, ac, dc)
        if ok:
            restored += 1
            ctx.log(f"   Параметр питания восстановлен: {key} (AC={ac}, DC={dc})", Level.OK)
        else:
            failures += 1
            ctx.log(f"   Ошибка отката параметра питания {key}: {msg}", Level.WARN)

    # 5. Netsh TCP/IP
    orig_auto = backup.data.get("netsh", {}).get("autotuninglevel")
    if orig_auto and not ctx.cancelled:
        if ctx.dry_run:
            ctx.log(f"   [Симуляция] netsh autotuninglevel → {orig_auto}", Level.CMD)
            restored += 1
        else:
            ok, msg = set_tcp_autotuning(orig_auto)
            if ok:
                restored += 1
                ctx.log(f"   TCP/IP autotuninglevel восстановлен: {orig_auto}", Level.OK)
            else:
                failures += 1
                ctx.log(f"   Ошибка отката TCP/IP autotuninglevel: {msg}", Level.WARN)

    # 6. Системные флаги (MemoryCompression, DynamicTick, Hibernation, Teredo)
    flags = backup.data.get("system_flags", {})
    if "memory_compression" in flags and not ctx.cancelled:
        orig_mc = bool(flags["memory_compression"])
        if ctx.dry_run:
            ctx.log(f"   [Симуляция] MemoryCompression → {orig_mc}", Level.CMD)
            restored += 1
        else:
            ok, msg = set_memory_compression_enabled(orig_mc)
            if ok:
                restored += 1
                ctx.log(f"   MemoryCompression восстановлено: {orig_mc}", Level.OK)
            else:
                failures += 1
                ctx.log(f"   Ошибка отката MemoryCompression: {msg}", Level.WARN)

    if "dynamic_tick_disabled" in flags and not ctx.cancelled:
        orig_dt = bool(flags["dynamic_tick_disabled"])
        if ctx.dry_run:
            ctx.log(f"   [Симуляция] bcdedit disabledynamictick → {orig_dt}", Level.CMD)
            restored += 1
        else:
            ok, msg = set_bcd_dynamic_tick_disabled(orig_dt)
            if ok:
                restored += 1
                ctx.log(f"   bcdedit disabledynamictick восстановлен: {orig_dt}", Level.OK)
            else:
                failures += 1
                ctx.log(f"   Ошибка отката disabledynamictick: {msg}", Level.WARN)

    if "hibernation" in flags and not ctx.cancelled:
        orig_hib = bool(flags["hibernation"])
        if ctx.dry_run:
            ctx.log(f"   [Симуляция] powercfg /h → {'on' if orig_hib else 'off'}", Level.CMD)
            restored += 1
        else:
            ok, msg = set_hibernation_enabled(orig_hib)
            if ok:
                restored += 1
                ctx.log(f"   Гибернация восстановлена: {'on' if orig_hib else 'off'}", Level.OK)
            else:
                failures += 1
                ctx.log(f"   Ошибка отката гибернации: {msg}", Level.WARN)

    if "teredo_disabled" in flags and not ctx.cancelled:
        orig_teredo = bool(flags["teredo_disabled"])
        if ctx.dry_run:
            ctx.log(f"   [Симуляция] Teredo disabled → {orig_teredo}", Level.CMD)
            restored += 1
        else:
            ok, msg = set_teredo_disabled(orig_teredo)
            if ok:
                restored += 1
                ctx.log("   Состояние Teredo восстановлено.", Level.OK)
            else:
                failures += 1
                ctx.log(f"   Ошибка отката Teredo: {msg}", Level.WARN)

    prefix = "[Симуляция] " if ctx.dry_run else ""
    summary = f"{prefix}Восстановлено параметров: {restored}" + (f", ошибок: {failures}" if failures else "")
    if not ctx.dry_run and failures == 0:
        summary += ". Для вступления всех системных изменений в силу перезагрузите ПК."
    return ModuleResult(success=failures == 0, message=summary)
