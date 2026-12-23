"""Реальные твики оптимизации быстродействия Windows с профилями и безопасным откатом."""

from __future__ import annotations

import ctypes
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from ..core.admin import IS_WINDOWS
from ..core.events import Level
from ..core.system import run, windows_tool
from ..core.tweaks_backup import (
    TweaksBackup,
    duplicate_power_scheme,
    get_active_power_scheme,
    get_power_setting_index,
    get_tcp_autotuning,
    list_active_tcp_interfaces,
    list_power_schemes,
    query_service_state,
    read_reg_value,
    restore_defaults as _restore_defaults,
    set_active_power_scheme,
    set_power_setting_index,
    set_service_state,
    set_tcp_autotuning,
    write_reg_value,
)
from .base import BaseModule, Context, ModuleResult

# GUID встроенных схем и параметров питания Windows
ULTIMATE_PERF_GUID = "e9a42b02-d5df-448d-aa00-03f14749eb61"
SUB_PCIEXPRESS = "501a4d13-42af-4429-9fd1-a8218c268e20"
SET_PCIE_ASPM = "ee12f906-d277-404b-b6da-e5fa1a576df5"
SUB_USB = "2a737441-1930-4402-8d77-b2bebba308a3"
SET_USB_SUSPEND = "48e6b7a6-50f5-4782-a5d4-53bb8f07e226"

LEVEL_SAFE = "safe"
LEVEL_MODERATE = "moderate"
LEVEL_AGGRESSIVE = "aggressive"

LEVEL_META: dict[str, dict[str, str]] = {
    LEVEL_SAFE: {"label": "Безопасно", "color": "#22c55e"},
    LEVEL_MODERATE: {"label": "Умеренно", "color": "#f59e0b"},
    LEVEL_AGGRESSIVE: {"label": "Агрессивно", "color": "#ef4444"},
}

CATEGORIES: tuple[tuple[str, str], ...] = (
    ("cpu_kernel", "CPU & Kernel"),
    ("gpu_gaming", "GPU & Gaming"),
    ("memory_storage", "Memory & Storage"),
    ("input_ui", "Input & UI"),
    ("network", "Network"),
)

STATUS_LABELS: dict[str, str] = {
    "applied": "Применено",
    "default": "По умолчанию",
    "partial": "Частично",
    "unknown": "Не проверено",
}

STATUS_COLORS: dict[str, str] = {
    "applied": "#22c55e",
    "default": "#8b93a7",
    "partial": "#f59e0b",
    "unknown": "#6b7280",
}


def get_total_ram_kb() -> int:
    """Возвращает общий объём ОЗУ в килобайтах через GlobalMemoryStatusEx."""
    if not IS_WINDOWS:
        return 16 * 1024 * 1024

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    stat = _MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
        return int(stat.ullTotalPhys // 1024)
    return 16 * 1024 * 1024


def purge_standby_list() -> tuple[bool, str]:
    """Сбрасывает Standby-список памяти через WinAPI NtSetSystemInformation."""
    if not IS_WINDOWS:
        return False, "Не Windows"
    try:
        # SystemMemoryListInformation = 80, MemoryPurgeStandbyList = 4
        ntdll = ctypes.windll.ntdll  # type: ignore[attr-defined]
        cmd = ctypes.c_int(4)
        status = ntdll.NtSetSystemInformation(80, ctypes.byref(cmd), ctypes.sizeof(cmd))
        if status == 0:
            return True, "Standby-память очищена"
        return False, f"NTSTATUS: 0x{status & 0xFFFFFFFF:08x}"
    except Exception as exc:
        return False, str(exc)


def shader_cache_dirs() -> list[str]:
    la = os.environ.get("LOCALAPPDATA") or ""
    if not la:
        return []
    return [
        os.path.join(la, "D3DSCache"),
        os.path.join(la, "NVIDIA", "DXCache"),
        os.path.join(la, "NVIDIA", "GLCache"),
        os.path.join(la, "AMD", "DxCache"),
        os.path.join(la, "AMD", "DxcCache"),
        os.path.join(la, "AMD", "GLCache"),
    ]


@dataclass(frozen=True)
class RegChange:
    hive: str
    path: str
    name: str
    value: Any
    type_name: str  # REG_DWORD | REG_SZ | ...


@dataclass(frozen=True)
class TweakSpec:
    id: str
    category: str
    title: str
    description: str
    risk: str  # safe | moderate | aggressive
    requires_reboot: bool = False
    registry: tuple[RegChange, ...] = ()
    services: tuple[str, ...] = ()
    special: Optional[str] = None

    @property
    def level(self) -> str:
        """Алиас для совместимости с GUI."""
        return self.risk

    def is_applied(self) -> bool:
        return check_tweak_status(self) == "applied"


TWEAKS: tuple[TweakSpec, ...] = (
    # ===================================================== 1. CPU & Kernel
    TweakSpec(
        id="power_ultimate",
        category="cpu_kernel",
        title="Схема питания «Максимальная производительность»",
        description=(
            f"Активирует схему Ultimate Performance (GUID {ULTIMATE_PERF_GUID}). "
            "Убирает задержки при повышении частот CPU и накопителей под нагрузкой."
        ),
        risk=LEVEL_MODERATE,
        special="power_ultimate",
    ),
    TweakSpec(
        id="cpu_core_unpark",
        category="cpu_kernel",
        title="Отключение парковки ядер CPU (ValueMax=0, ValueMin=100)",
        description=(
            "Устанавливает ValueMax=0 для 0cc5b647-c1df-4637-891a-dec35c318583 и "
            "ValueMin=100 для 893dee8e-2bef-41e0-89c6-b55d0929964c. "
            "Держит все ядра активными на 100% минимуме для стабильного 1% low FPS."
        ),
        risk=LEVEL_AGGRESSIVE,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\Power\PowerSettings"
                r"\54533251-82be-4824-96c1-47b60b740d00"
                r"\0cc5b647-c1df-4637-891a-dec35c318583",
                "ValueMax",
                0,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\Power\PowerSettings"
                r"\54533251-82be-4824-96c1-47b60b740d00"
                r"\893dee8e-2bef-41e0-89c6-b55d0929964c",
                "ValueMin",
                100,
                "REG_DWORD",
            ),
        ),
    ),
    TweakSpec(
        id="cpu_power_throttling_off",
        category="cpu_kernel",
        title="Отключение троттлинга питания (PowerThrottlingOff=1)",
        description="Запрещает Windows ограничивать частоту CPU для фоновых и ресурсоёмких задач.",
        risk=LEVEL_MODERATE,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\Power\PowerThrottling",
                "PowerThrottlingOff",
                1,
                "REG_DWORD",
            ),
        ),
    ),
    TweakSpec(
        id="win32_priority_separation",
        category="cpu_kernel",
        title="Приоритет переднего плана (Win32PrioritySeparation=0x26)",
        description=(
            "Устанавливает Win32PrioritySeparation = 0x26 (38) в PriorityControl. "
            "Короткие кванты с высоким приоритетом активного окна для отзывчивости игр."
        ),
        risk=LEVEL_MODERATE,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\PriorityControl",
                "Win32PrioritySeparation",
                0x26,
                "REG_DWORD",
            ),
        ),
    ),
    TweakSpec(
        id="pcie_aspm_off",
        category="cpu_kernel",
        title="Отключение энергосбережения PCI Express (ASPM)",
        description="Переводит PCIe Link State Power Management в Off через powercfg (AC и DC).",
        risk=LEVEL_AGGRESSIVE,
        special="pcie_aspm",
    ),
    TweakSpec(
        id="usb_selective_suspend_off",
        category="cpu_kernel",
        title="Отключение USB Selective Suspend",
        description="Запрещает выборочное отключение USB-портов через powercfg для стабильной периферии.",
        risk=LEVEL_AGGRESSIVE,
        special="usb_suspend",
    ),
    # ===================================================== 2. GPU & Gaming
    TweakSpec(
        id="mmcss_games_priority",
        category="gpu_gaming",
        title="Приоритет планировщика игр (MMCSS / Tasks\\Games)",
        description=(
            "SystemResponsiveness=0, NetworkThrottlingIndex=0xffffffff, "
            "Tasks\\Games: GPU Priority=8, Priority=6, Scheduling Category=High, SFIO Priority=High."
        ),
        risk=LEVEL_MODERATE,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile",
                "SystemResponsiveness",
                0,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile",
                "NetworkThrottlingIndex",
                0xFFFFFFFF,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile\Tasks\Games",
                "GPU Priority",
                8,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile\Tasks\Games",
                "Priority",
                6,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile\Tasks\Games",
                "Scheduling Category",
                "High",
                "REG_SZ",
            ),
            RegChange(
                "HKLM",
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile\Tasks\Games",
                "SFIO Priority",
                "High",
                "REG_SZ",
            ),
        ),
    ),
    TweakSpec(
        id="gpu_hags",
        category="gpu_gaming",
        title="Аппаратное ускорение планирования GPU (HAGS)",
        description="HwSchMode=2 в Control\\GraphicsDrivers. Требуется перезагрузка ПК.",
        risk=LEVEL_MODERATE,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers",
                "HwSchMode",
                2,
                "REG_DWORD",
            ),
        ),
    ),
    TweakSpec(
        id="game_mode_on_dvr_off",
        category="gpu_gaming",
        title="Game Mode ON + Game DVR OFF",
        description=(
            "Включает игровой режим Windows (AllowAutoGameMode=1, AutoGameModeEnabled=1) "
            "и отключает фоновую запись Game DVR (AppCaptureEnabled=0, AllowGameDVR=0)."
        ),
        risk=LEVEL_SAFE,
        registry=(
            RegChange("HKCU", r"Software\Microsoft\GameBar", "AllowAutoGameMode", 1, "REG_DWORD"),
            RegChange("HKCU", r"Software\Microsoft\GameBar", "AutoGameModeEnabled", 1, "REG_DWORD"),
            RegChange("HKCU", r"System\GameConfigStore", "AppCaptureEnabled", 0, "REG_DWORD"),
            RegChange("HKLM", r"SOFTWARE\Policies\Microsoft\Windows\GameDVR", "AllowGameDVR", 0, "REG_DWORD"),
        ),
    ),
    TweakSpec(
        id="fso_mpo_off",
        category="gpu_gaming",
        title="Отключение FSO и MPO (OverlayTestMode=5)",
        description=(
            "Глобально отключает полноэкранные оптимизации (GameDVR_FSEBehaviorMode=2, "
            "GameDVR_HonorUserFSEBehaviorMode=1, GameDVR_DXGIHonorFSEWindowsCompatible=1) "
            "и Multi-Plane Overlay (OverlayTestMode=5 в Dwm)."
        ),
        risk=LEVEL_AGGRESSIVE,
        requires_reboot=True,
        registry=(
            RegChange("HKCU", r"System\GameConfigStore", "GameDVR_FSEBehaviorMode", 2, "REG_DWORD"),
            RegChange("HKCU", r"System\GameConfigStore", "GameDVR_HonorUserFSEBehaviorMode", 1, "REG_DWORD"),
            RegChange("HKCU", r"System\GameConfigStore", "GameDVR_DXGIHonorFSEWindowsCompatible", 1, "REG_DWORD"),
            RegChange("HKLM", r"SOFTWARE\Microsoft\Windows\Dwm", "OverlayTestMode", 5, "REG_DWORD"),
        ),
    ),
    TweakSpec(
        id="shader_cache_clean",
        category="gpu_gaming",
        title="Очистка кэша шейдеров (DirectX / NVIDIA / AMD)",
        description="Удаляет временные файлы кэша шейдеров в %LocalAppData% (D3DSCache, NVIDIA, AMD).",
        risk=LEVEL_SAFE,
        special="shader_cache_clean",
    ),
    # ===================================================== 3. Memory & Storage
    TweakSpec(
        id="memory_management_tweaks",
        category="memory_storage",
        title="Оптимизация Memory Management (DisablePagingExecutive=1, LargeSystemCache=0)",
        description=(
            "Удерживает ядро и драйверы в физической памяти (DisablePagingExecutive=1) "
            "и отключает раздувание системного кэша (LargeSystemCache=0)."
        ),
        risk=LEVEL_MODERATE,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management",
                "DisablePagingExecutive",
                1,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management",
                "LargeSystemCache",
                0,
                "REG_DWORD",
            ),
        ),
    ),
    TweakSpec(
        id="svchost_split_threshold",
        category="memory_storage",
        title="Расчёт SvcHostSplitThresholdInKB по объёму ОЗУ",
        description=(
            "Устанавливает SvcHostSplitThresholdInKB равным объёму физической памяти (GlobalMemoryStatusEx). "
            "Объединяет процессы svchost.exe, уменьшая расход ОЗУ и накладные расходы планировщика."
        ),
        risk=LEVEL_MODERATE,
        requires_reboot=True,
        special="svchost_split",
    ),
    TweakSpec(
        id="purge_standby_ram",
        category="memory_storage",
        title="Сброс Standby-памяти (NtSetSystemInformation)",
        description="Очищает кэшированный список ожидания ОЗУ через WinAPI для высвобождения памяти перед игрой.",
        risk=LEVEL_SAFE,
        special="purge_standby",
    ),
    TweakSpec(
        id="fsutil_disable_last_access",
        category="memory_storage",
        title="Отключение метки последнего доступа NTFS (DisableLastAccess=1)",
        description="Выполняет fsutil behavior set DisableLastAccess 1, снижая лишние операции записи на SSD.",
        risk=LEVEL_SAFE,
        special="disable_last_access",
    ),
    TweakSpec(
        id="sysmain_wsearch_off",
        category="memory_storage",
        title="Отключение SysMain и Windows Search (для SSD)",
        description="Останавливает и отключает службы SysMain (Superfetch) и WSearch.",
        risk=LEVEL_AGGRESSIVE,
        services=("SysMain", "WSearch"),
    ),
    # ===================================================== 4. Input & UI
    TweakSpec(
        id="input_data_queues",
        category="input_ui",
        title="Буферы ввода (MouseDataQueueSize=20, KeyboardDataQueueSize=20)",
        description=(
            "Уменьшает размер очередей драйверов мыши (mouclass) и клавиатуры (kbdclass) до 20 "
            "для снижения задержки ввода."
        ),
        risk=LEVEL_AGGRESSIVE,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Services\mouclass\Parameters",
                "MouseDataQueueSize",
                20,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Services\kbdclass\Parameters",
                "KeyboardDataQueueSize",
                20,
                "REG_DWORD",
            ),
        ),
    ),
    TweakSpec(
        id="uwp_background_off",
        category="input_ui",
        title="Отключение фоновых UWP-приложений (GlobalUserDisabled=1)",
        description="Запрещает приложениям из Microsoft Store работать в фоновом режиме.",
        risk=LEVEL_SAFE,
        registry=(
            RegChange(
                "HKCU",
                r"Software\Microsoft\Windows\CurrentVersion\BackgroundAccessApplications",
                "GlobalUserDisabled",
                1,
                "REG_DWORD",
            ),
        ),
    ),
    TweakSpec(
        id="ui_responsiveness",
        category="input_ui",
        title="Ускорение UI (MenuShowDelay=0, MinAnimate=0, AutoEndTasks=1)",
        description=(
            "Отключает задержку показа меню, анимацию сворачивания окон и включает "
            "автоматическое завершение зависших задач."
        ),
        risk=LEVEL_SAFE,
        registry=(
            RegChange("HKCU", r"Control Panel\Desktop", "MenuShowDelay", "0", "REG_SZ"),
            RegChange("HKCU", r"Control Panel\Desktop\WindowMetrics", "MinAnimate", "0", "REG_SZ"),
            RegChange("HKCU", r"Control Panel\Desktop", "AutoEndTasks", "1", "REG_SZ"),
        ),
    ),
    TweakSpec(
        id="telemetry_services_off",
        category="input_ui",
        title="Отключение служб телеметрии и диагностики",
        description="Останавливает и отключает DiagTrack, dmwappushservice, MapsBroker, WerSvc.",
        risk=LEVEL_SAFE,
        services=("DiagTrack", "dmwappushservice", "MapsBroker", "WerSvc"),
    ),
    # ===================================================== 5. Network
    TweakSpec(
        id="tcp_nagle_off",
        category="network",
        title="Отключение алгоритма Нейгла (TCPNoDelay=1, TcpAckFrequency=1, TcpDelAckTicks=0)",
        description=(
            "Применяется ко всем активным сетевым интерфейсам в реестре для снижения пинга в онлайн-играх."
        ),
        risk=LEVEL_MODERATE,
        requires_reboot=True,
        special="tcp_nagle",
    ),
    TweakSpec(
        id="netsh_tcp_optimize",
        category="network",
        title="Оптимизация стека TCP/IP (netsh int tcp)",
        description=(
            "Устанавливает autotuninglevel=normal, ecncapability=disabled, "
            "timestamps=disabled, rss=enabled."
        ),
        risk=LEVEL_MODERATE,
        special="netsh_tcp",
    ),
    TweakSpec(
        id="delivery_opt_p2p_off",
        category="network",
        title="Отключение P2P-обновлений (DODownloadMode=0)",
        description="Запрещает Delivery Optimization использовать интернет-канал для фоновой P2P-раздачи обновлений.",
        risk=LEVEL_SAFE,
        registry=(
            RegChange(
                "HKLM",
                r"SOFTWARE\Policies\Microsoft\Windows\DeliveryOptimization",
                "DODownloadMode",
                0,
                "REG_DWORD",
            ),
        ),
    ),
)

TWEAKS_BY_ID: dict[str, TweakSpec] = {t.id: t for t in TWEAKS}

PRESET_LIGHT = "Лёгкий"
PRESET_BALANCED = "Сбалансированный"
PRESET_MAX = "Максимальный"
PRESET_CUSTOM = "Свой"
PRESET_NAMES: tuple[str, ...] = (PRESET_LIGHT, PRESET_BALANCED, PRESET_MAX, PRESET_CUSTOM)

PRESET_DESCRIPTIONS: dict[str, str] = {
    PRESET_LIGHT: "Только безопасные твики (safe).",
    PRESET_BALANCED: "Игры + работа (safe + moderate).",
    PRESET_MAX: "Макс. FPS (все твики, включая aggressive).",
    PRESET_CUSTOM: "Пользовательский набор параметров (изменён вручную).",
}

PROFILES: dict[str, frozenset[str]] = {
    "light": frozenset(t.id for t in TWEAKS if t.risk == LEVEL_SAFE),
    "balanced": frozenset(t.id for t in TWEAKS if t.risk in (LEVEL_SAFE, LEVEL_MODERATE)),
    "maximum": frozenset(t.id for t in TWEAKS),
}

PRESETS: dict[str, frozenset[str]] = {
    PRESET_LIGHT: PROFILES["light"],
    PRESET_BALANCED: PROFILES["balanced"],
    PRESET_MAX: PROFILES["maximum"],
}


def preset_for_selection(selected_ids: set[str] | frozenset[str]) -> str:
    frozen = frozenset(selected_ids)
    for name in (PRESET_LIGHT, PRESET_BALANCED, PRESET_MAX):
        if frozen == PRESETS[name]:
            return name
    return PRESET_CUSTOM


# ==================================================================== status check
def _values_equal(actual: Any, expected: Any, type_name: str) -> bool:
    if type_name == "REG_DWORD":
        try:
            return (int(actual) & 0xFFFFFFFF) == (int(expected) & 0xFFFFFFFF)
        except (TypeError, ValueError):
            return False
    if type_name == "REG_SZ":
        return str(actual).strip().lower() == str(expected).strip().lower()
    return actual == expected


def _find_ultimate_scheme() -> Optional[dict[str, Any]]:
    for scheme in list_power_schemes():
        name_low = scheme.get("name", "").lower()
        if ("ultimate performance" in name_low
                or "максимальная производительность" in name_low
                or scheme.get("guid") == ULTIMATE_PERF_GUID):
            return scheme
    return None


def check_tweak_status(tweak: TweakSpec) -> str:
    """Проверяет текущее состояние твика: 'applied' | 'default' | 'partial' | 'unknown'."""
    checks: list[bool] = []

    for rc in tweak.registry:
        exists, val, _ = read_reg_value(rc.hive, rc.path, rc.name)
        checks.append(exists and _values_equal(val, rc.value, rc.type_name))

    for svc in tweak.services:
        state = query_service_state(svc)
        if not state.get("exists"):
            checks.append(True)
        else:
            checks.append(state.get("start_type", "").lower() == "disabled")

    if tweak.special == "power_ultimate":
        active = get_active_power_scheme()
        if active is None:
            return "unknown"
        name_low = active.get("name", "").lower()
        checks.append(
            "ultimate performance" in name_low
            or "максимальная производительность" in name_low
            or active.get("guid") == ULTIMATE_PERF_GUID
        )
    elif tweak.special == "pcie_aspm":
        idx = get_power_setting_index(SUB_PCIEXPRESS, SET_PCIE_ASPM)
        if idx is None:
            return "unknown"
        checks.append(idx["ac"] == 0)
    elif tweak.special == "usb_suspend":
        idx = get_power_setting_index(SUB_USB, SET_USB_SUSPEND)
        if idx is None:
            return "unknown"
        checks.append(idx["ac"] == 0)
    elif tweak.special == "svchost_split":
        ram_kb = get_total_ram_kb()
        ex, val, _ = read_reg_value("HKLM", r"SYSTEM\CurrentControlSet\Control", "SvcHostSplitThresholdInKB")
        checks.append(ex and _values_equal(val, ram_kb, "REG_DWORD"))
    elif tweak.special == "disable_last_access":
        if not IS_WINDOWS:
            return "unknown"
        rc, out = run([windows_tool("fsutil.exe"), "behavior", "query", "DisableLastAccess"], timeout=15)
        if rc != 0:
            return "unknown"
        checks.append("= 1" in out or "=1" in out)
    elif tweak.special == "tcp_nagle":
        ifaces = list_active_tcp_interfaces()
        if not ifaces:
            return "unknown"
        for sub_path in ifaces:
            ex1, v1, _ = read_reg_value("HKLM", sub_path, "TCPNoDelay")
            ex2, v2, _ = read_reg_value("HKLM", sub_path, "TcpAckFrequency")
            ex3, v3, _ = read_reg_value("HKLM", sub_path, "TcpDelAckTicks")
            checks.append(ex1 and _values_equal(v1, 1, "REG_DWORD"))
            checks.append(ex2 and _values_equal(v2, 1, "REG_DWORD"))
            checks.append(ex3 and _values_equal(v3, 0, "REG_DWORD"))
    elif tweak.special == "netsh_tcp":
        level = get_tcp_autotuning()
        if level is None:
            return "unknown"
        checks.append(level == "normal")
    elif tweak.special in ("shader_cache_clean", "purge_standby"):
        return "unknown"

    if not checks:
        return "unknown"
    if all(checks):
        return "applied"
    if any(checks):
        return "partial"
    return "default"


def analyze_tweaks(ctx: Context, tweak_ids: Optional[list[str]] = None) -> dict[str, str]:
    targets = [TWEAKS_BY_ID[tid] for tid in tweak_ids if tid in TWEAKS_BY_ID] if tweak_ids else list(TWEAKS)
    statuses: dict[str, str] = {}
    total = max(1, len(targets))
    ctx.log(f"Анализ текущего состояния твиков ({len(targets)} шт.)…", Level.HEAD)
    for i, tweak in enumerate(targets):
        if ctx.cancelled:
            ctx.log("Анализ прерван пользователем.", Level.WARN)
            break
        ctx.sub_progress(i / total, f"Проверка: {tweak.title}")
        status = check_tweak_status(tweak)
        statuses[tweak.id] = status
        label = STATUS_LABELS.get(status, status)
        lvl = Level.OK if status == "applied" else (Level.WARN if status == "partial" else Level.INFO)
        ctx.log(f"   [{label}] {tweak.title}", lvl)
    applied_n = sum(1 for s in statuses.values() if s == "applied")
    ctx.sub_progress(1.0, "Анализ завершён")
    ctx.log(f"Итого: применено {applied_n} из {len(statuses)}.", Level.OK)
    return statuses


# ==================================================================== apply
def _apply_registry_changes(changes: tuple[RegChange, ...], backup: TweaksBackup, ctx: Context) -> tuple[int, int]:
    ok_count = 0
    fail_count = 0
    for rc in changes:
        key_str = f"{rc.hive}\\{rc.path}\\{rc.name}"
        if ctx.dry_run:
            ctx.log(f"   [Симуляция] Реестр {key_str} = {rc.value} ({rc.type_name})", Level.CMD)
            ok_count += 1
            continue
        backup.record_registry(rc.hive, rc.path, rc.name)
        backup.save()
        try:
            write_reg_value(rc.hive, rc.path, rc.name, rc.value, rc.type_name)
            ctx.log(f"   Реестр: {key_str} = {rc.value}", Level.OK)
            ok_count += 1
        except Exception as exc:
            fail_count += 1
            ctx.log(f"   Ошибка записи {key_str}: {exc}", Level.WARN)
    return ok_count, fail_count


def _apply_services(services: tuple[str, ...], backup: TweaksBackup, ctx: Context) -> tuple[int, int]:
    ok_count = 0
    fail_count = 0
    for svc in services:
        if ctx.dry_run:
            ctx.log(f"   [Симуляция] Служба {svc} → остановить и отключить (Disabled)", Level.CMD)
            ok_count += 1
            continue
        backup.record_service(svc)
        backup.save()
        ok, msg = set_service_state(svc, "Disabled", stop=True)
        if ok:
            ctx.log(f"   Служба {svc}: остановлена и отключена.", Level.OK)
            ok_count += 1
        elif msg == "MISSING":
            ctx.log(f"   Служба {svc}: отсутствует в системе.", Level.DEBUG)
            ok_count += 1
        else:
            fail_count += 1
            ctx.log(f"   Ошибка службы {svc}: {msg}", Level.WARN)
    return ok_count, fail_count


def _apply_special(tweak: TweakSpec, backup: TweaksBackup, ctx: Context) -> tuple[int, int]:
    if tweak.special == "power_ultimate":
        if ctx.dry_run:
            ctx.log(
                f"   [Симуляция] powercfg -duplicatescheme {ULTIMATE_PERF_GUID} && powercfg /setactive <GUID>",
                Level.CMD,
            )
            return 1, 0
        backup.record_power_scheme()
        backup.save()
        existing = _find_ultimate_scheme()
        if existing:
            guid = existing["guid"]
        else:
            guid, out = duplicate_power_scheme(ULTIMATE_PERF_GUID)
            if not guid:
                ctx.log(f"   Не удалось создать схему Ultimate Performance: {out}", Level.WARN)
                return 0, 1
        ok, msg = set_active_power_scheme(guid)
        if ok:
            ctx.log(f"   Активирована схема питания: {guid}", Level.OK)
            return 1, 0
        ctx.log(f"   Не удалось активировать схему {guid}: {msg}", Level.WARN)
        return 0, 1

    if tweak.special == "pcie_aspm":
        if ctx.dry_run:
            ctx.log(
                f"   [Симуляция] powercfg /setacvalueindex SCHEME_CURRENT {SUB_PCIEXPRESS} {SET_PCIE_ASPM} 0",
                Level.CMD,
            )
            return 1, 0
        backup.record_power_setting(SUB_PCIEXPRESS, SET_PCIE_ASPM)
        backup.save()
        ok, msg = set_power_setting_index(SUB_PCIEXPRESS, SET_PCIE_ASPM, 0, 0)
        if ok:
            ctx.log("   PCI Express Link State Power Management: Off.", Level.OK)
            return 1, 0
        ctx.log(f"   Ошибка настройки PCIe ASPM: {msg}", Level.WARN)
        return 0, 1

    if tweak.special == "usb_suspend":
        if ctx.dry_run:
            ctx.log(
                f"   [Симуляция] powercfg /setacvalueindex SCHEME_CURRENT {SUB_USB} {SET_USB_SUSPEND} 0",
                Level.CMD,
            )
            return 1, 0
        backup.record_power_setting(SUB_USB, SET_USB_SUSPEND)
        backup.save()
        ok, msg = set_power_setting_index(SUB_USB, SET_USB_SUSPEND, 0, 0)
        if ok:
            ctx.log("   USB Selective Suspend: Disabled.", Level.OK)
            return 1, 0
        ctx.log(f"   Ошибка настройки USB Selective Suspend: {msg}", Level.WARN)
        return 0, 1

    if tweak.special == "shader_cache_clean":
        dirs = shader_cache_dirs()
        if ctx.dry_run:
            ctx.log(f"   [Симуляция] Очистка папок кэша шейдеров ({len(dirs)} шт.)", Level.CMD)
            return 1, 0
        for d in dirs:
            if os.path.isdir(d):
                try:
                    for entry in os.scandir(d):
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                shutil.rmtree(entry.path, ignore_errors=True)
                            else:
                                os.unlink(entry.path)
                        except OSError:
                            pass
                    ctx.log(f"   Очищен кэш шейдеров: {d}", Level.OK)
                except OSError as exc:
                    ctx.log(f"   Пропущен {d}: {exc}", Level.WARN)
        return 1, 0

    if tweak.special == "svchost_split":
        ram_kb = get_total_ram_kb()
        return _apply_registry_changes(
            (RegChange("HKLM", r"SYSTEM\CurrentControlSet\Control", "SvcHostSplitThresholdInKB", ram_kb, "REG_DWORD"),),
            backup,
            ctx,
        )

    if tweak.special == "purge_standby":
        if ctx.dry_run:
            ctx.log("   [Симуляция] NtSetSystemInformation(MemoryPurgeStandbyList)", Level.CMD)
            return 1, 0
        ok, msg = purge_standby_list()
        ctx.log(f"   {msg}", Level.OK if ok else Level.WARN)
        return (1, 0) if ok else (0, 1)

    if tweak.special == "disable_last_access":
        if ctx.dry_run:
            ctx.log("   [Симуляция] fsutil behavior set DisableLastAccess 1", Level.CMD)
            return 1, 0
        rc, out = run([windows_tool("fsutil.exe"), "behavior", "set", "DisableLastAccess", "1"], timeout=20)
        if rc == 0:
            ctx.log("   fsutil: DisableLastAccess = 1", Level.OK)
            return 1, 0
        ctx.log(f"   Ошибка fsutil: {out.strip()}", Level.WARN)
        return 0, 1

    if tweak.special == "tcp_nagle":
        ifaces = list_active_tcp_interfaces()
        if not ifaces:
            if ctx.dry_run:
                ctx.log("   [Симуляция] TCPNoDelay=1, TcpAckFrequency=1, TcpDelAckTicks=0 для активных интерфейсов", Level.CMD)
                return 1, 0
            ctx.log("   Активные сетевые интерфейсы с IP не найдены.", Level.WARN)
            return 0, 1
        changes = tuple(
            reg
            for sub_path in ifaces
            for reg in (
                RegChange("HKLM", sub_path, "TCPNoDelay", 1, "REG_DWORD"),
                RegChange("HKLM", sub_path, "TcpAckFrequency", 1, "REG_DWORD"),
                RegChange("HKLM", sub_path, "TcpDelAckTicks", 0, "REG_DWORD"),
            )
        )
        return _apply_registry_changes(changes, backup, ctx)

    if tweak.special == "netsh_tcp":
        cmds = (
            ("autotuninglevel", "normal"),
            ("ecncapability", "disabled"),
            ("timestamps", "disabled"),
            ("rss", "enabled"),
        )
        if ctx.dry_run:
            for k, v in cmds:
                ctx.log(f"   [Симуляция] netsh int tcp set global {k}={v}", Level.CMD)
            return 1, 0
        backup.record_netsh_autotuning()
        backup.save()
        netsh = windows_tool("netsh.exe")
        fails = 0
        for k, v in cmds:
            rc, out = run([netsh, "int", "tcp", "set", "global", f"{k}={v}"], timeout=20)
            if rc == 0:
                ctx.log(f"   netsh int tcp: {k}={v}", Level.OK)
            else:
                fails += 1
                ctx.log(f"   Ошибка netsh ({k}={v}): {out.strip()}", Level.WARN)
        return (1, 0) if fails == 0 else (0, fails)

    return 0, 0


def apply_tweaks(
    selected_ids: list[str] | set[str],
    ctx: Context,
    *,
    backup_path: Optional[Path | str] = None,
) -> ModuleResult:
    tweaks = [t for t in TWEAKS if t.id in selected_ids]
    if not tweaks:
        return ModuleResult(success=True, message="Не выбрано ни одного твика.")

    backup = TweaksBackup(backup_path)
    applied = 0
    failed_tweaks = 0
    reboot_needed = False
    total = len(tweaks)

    for idx, tweak in enumerate(tweaks):
        if ctx.cancelled:
            ctx.log("Применение твиков прервано пользователем.", Level.WARN)
            break
        ctx.sub_progress(idx / max(1, total), f"[{idx + 1}/{total}] {tweak.title}")
        ctx.log(f"[{idx + 1}/{total}] {tweak.title}", Level.HEAD)

        t_fail = 0
        if tweak.registry:
            _, f = _apply_registry_changes(tweak.registry, backup, ctx)
            t_fail += f
        if tweak.services:
            _, f = _apply_services(tweak.services, backup, ctx)
            t_fail += f
        if tweak.special:
            _, f = _apply_special(tweak, backup, ctx)
            t_fail += f

        if t_fail == 0:
            applied += 1
            if tweak.requires_reboot:
                reboot_needed = True
        else:
            failed_tweaks += 1

    ctx.sub_progress(1.0, "Готово")
    prefix = "[Симуляция] " if ctx.dry_run else ""
    msg = f"{prefix}Применено твиков: {applied} из {total}"
    if failed_tweaks:
        msg += f", с ошибками: {failed_tweaks}"
    if reboot_needed and not ctx.dry_run:
        msg += ". Для полного эффекта перезагрузите ПК."
    return ModuleResult(success=failed_tweaks == 0, message=msg)


def restore_defaults(ctx: Context, backup_path: Optional[Path | str] = None) -> ModuleResult:
    return _restore_defaults(ctx, backup_path=backup_path)


class PerformanceTweaksModule(BaseModule):
    key = "perf_tweaks"
    group = "deep"
    title = "Центр оптимизации быстродействия (твики)"
    description = "Гибкое применение твиков CPU, GPU, памяти, ОС и сети с эталонным бэкапом и откатом."
    analyzable = False
    modifies_system = True

    def execute(self, ctx: Context) -> ModuleResult:
        selected = ctx.option("tweak_ids", list(PROFILES["balanced"]))
        return apply_tweaks(selected, ctx)
