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
    get_bcd_dynamic_tick_disabled,
    get_hibernation_enabled,
    get_memory_compression_enabled,
    get_power_setting_index,
    get_tcp_autotuning,
    get_teredo_disabled,
    list_active_tcp_interfaces,
    list_class_subkeys,
    list_pci_high_speed_devices,
    list_power_schemes,
    query_service_state,
    read_reg_value,
    restore_defaults as _restore_defaults,
    set_active_power_scheme,
    set_bcd_dynamic_tick_disabled,
    set_hibernation_enabled,
    set_memory_compression_enabled,
    set_power_setting_index,
    set_service_state,
    set_tcp_autotuning,
    set_teredo_disabled,
    write_reg_value,
)
from .base import BaseModule, Context, ModuleResult

ULTIMATE_PERF_GUID = "e9a42b02-d5df-448d-aa00-03f14749eb61"
SUB_PCIEXPRESS = "501a4d13-42af-4429-9fd1-a8218c268e20"
SET_PCIE_ASPM = "ee12f906-d277-404b-b6da-e5fa1a576df5"
SUB_USB = "2a737441-1930-4402-8d77-b2bebba308a3"
SET_USB_SUSPEND = "48e6b7a6-50f5-4782-a5d4-53bb8f07e226"

GPU_CLASS_GUID = "{4d36e968-e325-11ce-bfc1-08002be10318}"
NET_CLASS_GUID = "{4d36e972-e325-11ce-bfc1-08002be10318}"

LEVEL_SAFE = "safe"
LEVEL_MODERATE = "moderate"
LEVEL_AGGRESSIVE = "aggressive"
LEVEL_EXTREME = "extreme"

LEVEL_META: dict[str, dict[str, str]] = {
    LEVEL_SAFE: {"label": "Безопасно", "color": "#10B981"},
    LEVEL_MODERATE: {"label": "Умеренно", "color": "#F59E0B"},
    LEVEL_AGGRESSIVE: {"label": "Агрессивно", "color": "#F97316"},
    LEVEL_EXTREME: {"label": "Экстремально", "color": "#F43F5E"},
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
    "applied": "#10B981",
    "default": "#9A92B8",
    "partial": "#F59E0B",
    "unknown": "#6D658A",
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
    risk: str  # safe | moderate | aggressive | extreme
    requires_reboot: bool = False
    registry: tuple[RegChange, ...] = ()
    services: tuple[str, ...] = ()
    special: Optional[str] = None

    @property
    def level(self) -> str:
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
            "Включает скрытый профиль питания Windows «Максимальная производительность», который "
            "снимает микрозадержки при переходе процессора и дисков в рабочий режим. "
            "Эффект: более стабильный FPS, меньше микрофризов и мгновенный отклик системы под нагрузкой. "
            "Примечание: увеличивает энергопотребление и нагрев, на ноутбуках лучше использовать от сети."
        ),
        risk=LEVEL_MODERATE,
        special="power_ultimate",
    ),
    TweakSpec(
        id="cpu_core_unpark",
        category="cpu_kernel",
        title="Отключение парковки ядер CPU (ValueMax=0, ValueMin=100)",
        description=(
            "Запрещает Windows «усыплять» (парковать) свободные ядра процессора и удерживает их "
            "в постоянной готовности к работе. "
            "Эффект: заметно меньше просадок 1% low FPS и резких фризов в динамичных играх. "
            "Примечание: повышает энергопотребление в простое; требуется перезагрузка ПК."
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
        description=(
            "Отключает встроенный механизм Windows, который искусственно снижает частоту процессора "
            "для экономии энергии у фоновых и части активных приложений. "
            "Эффект: программы, стриминг и игры работают на полной скорости без неожиданных тормозов. "
            "Примечание: немного увеличивает расход энергии; требуется перезагрузка ПК."
        ),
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
            "Настраивает планировщик процессора так, чтобы активное окно получало короткие "
            "и приоритетные циклы обработки перед фоновыми программами. "
            "Эффект: более отзывчивое управление, плавнее кадры и быстрее отклик в играх. "
            "Примечание: безопасно для системы; изменения вступят в силу после перезагрузки."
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
        description=(
            "Отключает режим энергосбережения шины PCI Express, через которую подключены "
            "видеокарта и быстрые NVMe-накопители. "
            "Эффект: убирает микролаги и задержки при резких скачках нагрузки на видеокарту и SSD. "
            "Примечание: увеличивает энергопотребление на ноутбуках при работе от батареи."
        ),
        risk=LEVEL_AGGRESSIVE,
        special="pcie_aspm",
    ),
    TweakSpec(
        id="usb_selective_suspend_off",
        category="cpu_kernel",
        title="Отключение USB Selective Suspend",
        description=(
            "Запрещает Windows временно отключать питание неактивных USB-портов ради экономии энергии. "
            "Эффект: игровые мыши, клавиатуры, гарнитуры и контроллеры работают стабильно без случайных "
            "отключений и задержек пробуждения. "
            "Примечание: незначительно повышает расход заряда батареи на ноутбуках."
        ),
        risk=LEVEL_AGGRESSIVE,
        special="usb_suspend",
    ),
    TweakSpec(
        id="msi_mode_gpu_nvme",
        category="cpu_kernel",
        title="[EXTREME] MSI-режим прерываний + High Priority для GPU и NVMe",
        description=(
            "Переключает видеокарту и скоростные накопители на современный прямой способ передачи "
            "сигналов процессору с повышенным приоритетом вместо устаревших общих очередей. "
            "Эффект: снижает системные задержки (DPC-латентность), уменьшает статтеры и улучшает отклик. "
            "Примечание: экстремальный параметр оборудования; требуется перезагрузка ПК."
        ),
        risk=LEVEL_EXTREME,
        requires_reboot=True,
        special="msi_mode",
    ),
    TweakSpec(
        id="kernel_timer_dynamictick_off",
        category="cpu_kernel",
        title="[EXTREME] Таймер ядра 0.5 мс + отключение Dynamic Tick",
        description=(
            "Фиксирует максимально точный системный таймер (0.5 мс) и отключает его автоматическое "
            "замедление во время простоя процессора. "
            "Эффект: более ровный график времени кадра (фреймтайм) и минимальная задержка ввода в шутерах. "
            "Примечание: повышает энергопотребление в простое; требуется перезагрузка ПК."
        ),
        risk=LEVEL_EXTREME,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\Session Manager\kernel",
                "GlobalTimerResolutionRequests",
                1,
                "REG_DWORD",
            ),
        ),
        special="dynamic_tick",
    ),
    TweakSpec(
        id="cpu_mitigations_off",
        category="cpu_kernel",
        title="[EXTREME] Отключение митигаций Spectre/Meltdown CPU",
        description=(
            "Отключает программные заплатки Windows против аппаратных уязвимостей процессора "
            "Spectre и Meltdown, которые замедляют обработку системных операций. "
            "Эффект: прирост производительности процессора и скорости работы дисков в тяжёлых задачах. "
            "Примечание: снижает защиту от редких атак на уровне CPU; требуется перезагрузка ПК."
        ),
        risk=LEVEL_EXTREME,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management",
                "FeatureSettingsOverride",
                3,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management",
                "FeatureSettingsOverrideMask",
                3,
                "REG_DWORD",
            ),
        ),
    ),
    # ===================================================== 2. GPU & Gaming
    TweakSpec(
        id="mmcss_games_priority",
        category="gpu_gaming",
        title="Приоритет планировщика игр (MMCSS / Tasks\\Games)",
        description=(
            "Выделяет играм максимальный приоритет в планировщике мультимедиа Windows и снимает "
            "искусственное ограничение сетевого трафика во время мультимедийных задач. "
            "Эффект: выше стабильность FPS, меньше микрофризов и быстрее обработка игровых пакетов. "
            "Примечание: изменения применяются после перезагрузки ПК."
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
        description=(
            "Передаёт управление очередью видеопамяти от процессора напрямую выделенному планировщику "
            "современной видеокарты. "
            "Эффект: снижает нагрузку на процессор, уменьшает задержку вывода кадров и открывает "
            "поддержку генерации кадров (DLSS Frame Generation). "
            "Примечание: требуется перезагрузка ПК."
        ),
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
            "Включает встроенный Игровой режим Windows для приоритета игр и полностью отключает "
            "фоновую запись экрана (Game DVR), которая постоянно нагружает видеокарту и диск. "
            "Эффект: рост FPS, меньше фризов и экономия ресурсов видеокарты. "
            "Примечание: безопасный твик; если вы пользовались встроенной записью Xbox Game Bar, "
            "её можно вернуть откатом."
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
            "Отключает принудительную прослойку Windows поверх полноэкранных игр и многослойное "
            "наложение окон (MPO), часто вызывающее мерцание и подвисания на видеокартах NVIDIA/AMD. "
            "Эффект: ниже задержка ввода (input lag), нет чёрных экранов и подёргиваний при Alt+Tab. "
            "Примечание: требуется перезагрузка ПК."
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
        id="gpu_pstate_power_saving_off",
        category="gpu_gaming",
        title="[EXTREME] Отключение энергосбережения GPU и P-State задержек",
        description=(
            "Запрещает видеокарте NVIDIA или AMD сбрасывать рабочие частоты в энергосберегающий "
            "режим во время перерывов между тяжёлыми кадрами. "
            "Эффект: устраняет резкие просадки FPS в лёгких сценах и меню, делает фреймтайм ровнее. "
            "Примечание: повышает нагрев и энергопотребление видеокарты в простое; нужна перезагрузка."
        ),
        risk=LEVEL_EXTREME,
        requires_reboot=True,
        special="gpu_pstate",
    ),
    TweakSpec(
        id="csrss_dwm_realtime_priority",
        category="gpu_gaming",
        title="[EXTREME] Высокий приоритет ввода/окон (csrss.exe / dwm.exe)",
        description=(
            "Повышает приоритет системных процессов Windows, отвечающих за обработку ввода с мыши "
            "и клавиатуры, а также за отрисовку рабочего стола и окон. "
            "Эффект: более резкий и предсказуемый отклик управления и интерфейса под высокой нагрузкой. "
            "Примечание: экстремальная настройка приоритетов; требуется перезагрузка ПК."
        ),
        risk=LEVEL_EXTREME,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options\csrss.exe\PerfOptions",
                "CpuPriorityClass",
                3,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options\csrss.exe\PerfOptions",
                "IoPriority",
                3,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options\dwm.exe\PerfOptions",
                "CpuPriorityClass",
                3,
                "REG_DWORD",
            ),
        ),
    ),
    TweakSpec(
        id="shader_cache_clean",
        category="gpu_gaming",
        title="Очистка кэша шейдеров (DirectX / NVIDIA / AMD)",
        description=(
            "Удаляет накопленные и устаревшие временные файлы графических шейдеров DirectX, "
            "NVIDIA и AMD, которые со временем могут повреждаться после обновлений драйверов. "
            "Эффект: убирает графические статтеры и освобождает место на системном диске. "
            "Примечание: полностью безопасно; при первом запуске игры кэш создастся заново."
        ),
        risk=LEVEL_SAFE,
        special="shader_cache_clean",
    ),
    # ===================================================== 3. Memory & Storage
    TweakSpec(
        id="memory_management_tweaks",
        category="memory_storage",
        title="Оптимизация Memory Management (DisablePagingExecutive=1, LargeSystemCache=0)",
        description=(
            "Запрещает Windows выгружать ядро системы и драйверы из быстрой оперативной памяти "
            "на медленный диск и ограничивает чрезмерное раздувание файлового кэша. "
            "Эффект: система и игры реже обращаются к файлу подкачки, уменьшаются фризы и ускоряется отклик. "
            "Примечание: рекомендуется при 8+ ГБ ОЗУ; требуется перезагрузка ПК."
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
            "Автоматически подбирает оптимальный порог объединения системных служб Windows "
            "под реальный объём вашей оперативной памяти вместо разделения на десятки мелких процессов. "
            "Эффект: меньше фоновых процессов, ниже расход ОЗУ и меньше нагрузки на планировщик CPU. "
            "Примечание: безопасно; изменения вступят в силу после перезагрузки ПК."
        ),
        risk=LEVEL_MODERATE,
        requires_reboot=True,
        special="svchost_split",
    ),
    TweakSpec(
        id="purge_standby_ram",
        category="memory_storage",
        title="Сброс Standby-памяти (NtSetSystemInformation)",
        description=(
            "Мгновенно очищает кэш ожидания (Standby) в оперативной памяти, в котором Windows "
            "хранит данные давно закрытых программ. "
            "Эффект: освобождает гигабайты доступной ОЗУ и убирает подвисания в требовательных играх. "
            "Примечание: полностью безопасно и работает сразу без перезагрузки."
        ),
        risk=LEVEL_SAFE,
        special="purge_standby",
    ),
    TweakSpec(
        id="fsutil_disable_last_access",
        category="memory_storage",
        title="Отключение метки последнего доступа NTFS (DisableLastAccess=1)",
        description=(
            "Отключает постоянное обновление даты последнего открытия каждого файла при простом чтении "
            "на дисках NTFS. "
            "Эффект: снижает лишние операции записи, ускоряет работу с большим числом файлов и продлевает "
            "ресурс SSD. "
            "Примечание: полностью безопасно и не мешает работе обычных программ."
        ),
        risk=LEVEL_SAFE,
        special="disable_last_access",
    ),
    TweakSpec(
        id="sysmain_wsearch_off",
        category="memory_storage",
        title="Отключение SysMain и Windows Search (для SSD)",
        description=(
            "Отключает фоновые службы упреждающей предзагрузки (SysMain) и постоянного индексирования "
            "файлов (Windows Search), которые периодически нагружают диск и процессор. "
            "Эффект: убирает внезапные скачки нагрузки диска до 100%, снижает фризы и бережёт ресурс SSD. "
            "Примечание: поиск файлов в Проводнике продолжит работать, но может искать чуть медленнее."
        ),
        risk=LEVEL_AGGRESSIVE,
        services=("SysMain", "WSearch"),
    ),
    TweakSpec(
        id="memory_compression_off",
        category="memory_storage",
        title="[EXTREME] Отключение сжатия памяти Windows (Memory Compression)",
        description=(
            "Отключает фоновое сжатие страниц оперативной памяти, на которое Windows постоянно "
            "тратит вычислительные ресурсы процессора. "
            "Эффект: освобождает процессор для игр и убирает микролаги, связанные с распаковкой памяти. "
            "Примечание: рекомендуется только при 16 ГБ ОЗУ и выше; требуется перезагрузка ПК."
        ),
        risk=LEVEL_EXTREME,
        requires_reboot=True,
        special="memory_compression",
    ),
    TweakSpec(
        id="prefetcher_superfetch_off",
        category="memory_storage",
        title="[EXTREME] Отключение Prefetcher & Superfetch в ядре",
        description=(
            "Полностью отключает системный механизм предзагрузки программ в ядре Windows, "
            "созданный ещё для медленных жёстких дисков (HDD). "
            "Эффект: убирает лишнюю фоновую активность диска на быстрых NVMe SSD и уменьшает фризы. "
            "Примечание: предназначено для SSD; требуется перезагрузка ПК."
        ),
        risk=LEVEL_EXTREME,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management\PrefetchParameters",
                "EnablePrefetcher",
                0,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management\PrefetchParameters",
                "EnableSuperfetch",
                0,
                "REG_DWORD",
            ),
        ),
    ),
    TweakSpec(
        id="hibernation_off",
        category="memory_storage",
        title="[EXTREME] Отключение гибернации и файла hiberfil.sys",
        description=(
            "Отключает режим гибернации Windows и удаляет крупный скрытый системный файл сна "
            "с диска C:, а также выключает «быстрый запуск» с накоплением старых ошибок ядра. "
            "Эффект: мгновенно освобождает 6–16 ГБ на диске C: и делает каждую загрузку системы чистой. "
            "Примечание: режим «Гибернация» исчезнет из меню питания (обычный «Сон» сохранится)."
        ),
        risk=LEVEL_EXTREME,
        special="hibernation",
    ),
    # ===================================================== 4. Input & UI
    TweakSpec(
        id="input_data_queues",
        category="input_ui",
        title="Буферы ввода (MouseDataQueueSize=20, KeyboardDataQueueSize=20)",
        description=(
            "Сокращает размер внутренней очереди буферизации сигналов драйверов мыши и клавиатуры "
            "с избыточных 100 событий до компактных 20. "
            "Эффект: снижает задержку ввода и делает движения курсора и нажатия клавиш более чёткими. "
            "Примечание: требуется перезагрузка ПК; при редких пропусках на старых ПК легко откатить."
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
        description=(
            "Запрещает встроенным приложениям Windows и программам из Microsoft Store скрытно "
            "работать в фоне, расходуя процессор, память и интернет-трафик. "
            "Эффект: меньше фоновой нагрузки, ниже расход ОЗУ и стабильнее FPS в играх. "
            "Примечание: безопасно; нужные приложения будут запускаться как обычно при открытии."
        ),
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
            "Убирает искусственную паузу перед открытием выпадающих меню, отключает лишнюю анимацию "
            "сворачивания окон и ускоряет автоматическое закрытие зависших программ при выключении ПК. "
            "Эффект: интерфейс Windows ощущается заметно быстрее и отзывчивее. "
            "Примечание: полностью безопасный визуальный твик."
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
        description=(
            "Останавливает и отключает фоновые службы сбора диагностических данных, телеметрии, "
            "отчётов об ошибках и фоновой загрузки карт Windows. "
            "Эффект: меньше фоновых обращений к процессору, диску и сети, выше приватность. "
            "Примечание: безопасно для игр и повседневных приложений."
        ),
        risk=LEVEL_SAFE,
        services=("DiagTrack", "dmwappushservice", "MapsBroker", "WerSvc"),
    ),
    TweakSpec(
        id="vbs_hvci_off",
        category="input_ui",
        title="[EXTREME] Отключение VBS и HVCI (Изоляция ядра / Целостность памяти)",
        description=(
            "Отключает виртуализацию безопасности и проверку целостности памяти (Изоляцию ядра), "
            "которые запускают Windows внутри защитного гипервизора. "
            "Эффект: возвращает от 5% до 15% потерянного FPS и снижает задержки в Windows 11. "
            "Примечание: снижает уровень защиты ядра и может требоваться включить обратно для "
            "античитов FACEIT или Vanguard; требуется перезагрузка ПК."
        ),
        risk=LEVEL_EXTREME,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\DeviceGuard",
                "EnableVirtualizationBasedSecurity",
                0,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SYSTEM\CurrentControlSet\Control\DeviceGuard\Scenarios\HypervisorEnforcedCodeIntegrity",
                "Enabled",
                0,
                "REG_DWORD",
            ),
        ),
    ),
    TweakSpec(
        id="mouse_raw_1to1_off_accel",
        category="input_ui",
        title="[EXTREME] Честный 1:1 Raw-ввод мыши (отключение акселерации)",
        description=(
            "Полностью отключает программное ускорение курсора мыши («повышенную точность указателя»), "
            "обеспечивая строго линейное 1:1 перемещение без искажений от скорости руки. "
            "Эффект: максимальная точность прицеливания и стабильная мышечная память в шутерах. "
            "Примечание: в обычной работе курсор может ощущаться непривычно резким первые пару часов."
        ),
        risk=LEVEL_EXTREME,
        registry=(
            RegChange("HKCU", r"Control Panel\Mouse", "MouseSpeed", "0", "REG_SZ"),
            RegChange("HKCU", r"Control Panel\Mouse", "MouseThreshold1", "0", "REG_SZ"),
            RegChange("HKCU", r"Control Panel\Mouse", "MouseThreshold2", "0", "REG_SZ"),
        ),
    ),
    # ===================================================== 5. Network
    TweakSpec(
        id="tcp_nagle_off",
        category="network",
        title="Отключение алгоритма Нейгла (TCPNoDelay=1, TcpAckFrequency=1, TcpDelAckTicks=0)",
        description=(
            "Отключает задержку объединения мелких сетевых пакетов (алгоритм Нейгла) на всех активных "
            "сетевых адаптерах, заставляя систему отправлять каждый пакет мгновенно. "
            "Эффект: снижает пинг и задержку регистрации попаданий в онлайн-играх. "
            "Примечание: безопасно; требуется перезагрузка ПК."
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
            "Оптимизирует параметры сетевого стека Windows: включает многопоточную обработку трафика "
            "(RSS), нормальное автонастраивание буферов и убирает устаревшие опции, вызывающие задержки. "
            "Эффект: более стабильный пинг, меньше потерь пакетов и выше скорость на гигабитных каналах. "
            "Примечание: применяется сразу и не требует перезагрузки."
        ),
        risk=LEVEL_MODERATE,
        special="netsh_tcp",
    ),
    TweakSpec(
        id="delivery_opt_p2p_off",
        category="network",
        title="Отключение P2P-обновлений (DODownloadMode=0)",
        description=(
            "Запрещает Windows использовать ваш интернет-канал для скрытой раздачи обновлений "
            "другим компьютерам в сети по принципу торрента (P2P). "
            "Эффект: устраняет внезапные скачки пинга во время онлайн-игр и экономит исходящий трафик. "
            "Примечание: полностью безопасно; сами обновления Windows продолжат приходить как обычно."
        ),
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
    TweakSpec(
        id="qos_nic_powersave_teredo_off",
        category="network",
        title="[EXTREME] Снятие резерва QoS + отключение энергосбережения NIC и Teredo",
        description=(
            "Снимает системный резерв пропускной способности сети (QoS), отключает энергосбережение "
            "сетевой карты (EEE / Green Ethernet) и лишние сетевые протоколы Teredo и LLMNR. "
            "Эффект: минимальный джиттер (разброс пинга) и максимально стабильное сетевое соединение. "
            "Примечание: немного повышает энергопотребление сетевого адаптера; требуется перезагрузка ПК."
        ),
        risk=LEVEL_EXTREME,
        requires_reboot=True,
        registry=(
            RegChange(
                "HKLM",
                r"SOFTWARE\Policies\Microsoft\Windows\Psched",
                "NonBestEffortLimit",
                0,
                "REG_DWORD",
            ),
            RegChange(
                "HKLM",
                r"SOFTWARE\Policies\Microsoft\Windows NT\DNSClient",
                "EnableMulticast",
                0,
                "REG_DWORD",
            ),
        ),
        special="nic_extreme",
    ),
)

TWEAKS_BY_ID: dict[str, TweakSpec] = {t.id: t for t in TWEAKS}

PRESET_LIGHT = "Лёгкий"
PRESET_BALANCED = "Сбалансированный"
PRESET_MAX = "Максимальный"
PRESET_EXTREME = "Экстремальный"
PRESET_CUSTOM = "Свой"
PRESET_NAMES: tuple[str, ...] = (PRESET_LIGHT, PRESET_BALANCED, PRESET_MAX, PRESET_EXTREME, PRESET_CUSTOM)

PRESET_DESCRIPTIONS: dict[str, str] = {
    PRESET_LIGHT: "Только безопасные твики (safe).",
    PRESET_BALANCED: "Игры + работа (safe + moderate).",
    PRESET_MAX: "Макс. FPS без отключения защиты ядра (safe + moderate + aggressive).",
    PRESET_EXTREME: "Ультра-режим: все 34 твика, MSI-режим, отключение VBS/HVCI, Spectre/Meltdown и энергосбережения.",
    PRESET_CUSTOM: "Пользовательский набор параметров (изменён вручную).",
}

PROFILES: dict[str, frozenset[str]] = {
    "light": frozenset(t.id for t in TWEAKS if t.risk == LEVEL_SAFE),
    "balanced": frozenset(t.id for t in TWEAKS if t.risk in (LEVEL_SAFE, LEVEL_MODERATE)),
    "maximum": frozenset(t.id for t in TWEAKS if t.risk in (LEVEL_SAFE, LEVEL_MODERATE, LEVEL_AGGRESSIVE)),
    "extreme": frozenset(t.id for t in TWEAKS),
}

PRESETS: dict[str, frozenset[str]] = {
    PRESET_LIGHT: PROFILES["light"],
    PRESET_BALANCED: PROFILES["balanced"],
    PRESET_MAX: PROFILES["maximum"],
    PRESET_EXTREME: PROFILES["extreme"],
}


def preset_for_selection(selected_ids: set[str] | frozenset[str]) -> str:
    frozen = frozenset(selected_ids)
    for name in (PRESET_LIGHT, PRESET_BALANCED, PRESET_MAX, PRESET_EXTREME):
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
        if (
            "ultimate performance" in name_low
            or "максимальная производительность" in name_low
            or scheme.get("guid") == ULTIMATE_PERF_GUID
        ):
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
    elif tweak.special == "msi_mode":
        devs = list_pci_high_speed_devices()
        if not devs:
            return "unknown"
        for d in devs:
            msi_path = f"{d}\\Device Parameters\\Interrupt Management\\MessageSignaledInterruptProperties"
            ex, val, _ = read_reg_value("HKLM", msi_path, "MSISupported")
            checks.append(ex and _values_equal(val, 1, "REG_DWORD"))
    elif tweak.special == "dynamic_tick":
        dt = get_bcd_dynamic_tick_disabled()
        if dt is None:
            return "unknown"
        checks.append(dt)
    elif tweak.special == "gpu_pstate":
        gpus = list_class_subkeys(GPU_CLASS_GUID)
        if not gpus:
            return "unknown"
        for g in gpus:
            ex1, v1, _ = read_reg_value("HKLM", g, "DisableDynamicPstate")
            ex2, v2, _ = read_reg_value("HKLM", g, "EnableUlps")
            checks.append((ex1 and _values_equal(v1, 1, "REG_DWORD")) or (ex2 and _values_equal(v2, 0, "REG_DWORD")))
    elif tweak.special == "memory_compression":
        mc = get_memory_compression_enabled()
        if mc is None:
            return "unknown"
        checks.append(not mc)
    elif tweak.special == "hibernation":
        hib = get_hibernation_enabled()
        if hib is None:
            return "unknown"
        checks.append(not hib)
    elif tweak.special == "nic_extreme":
        teredo_off = get_teredo_disabled()
        if teredo_off is not None:
            checks.append(teredo_off)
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
                ctx.log(
                    "   [Симуляция] TCPNoDelay=1, TcpAckFrequency=1, TcpDelAckTicks=0 для активных интерфейсов",
                    Level.CMD,
                )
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

    if tweak.special == "msi_mode":
        devs = list_pci_high_speed_devices()
        if not devs:
            if ctx.dry_run:
                ctx.log("   [Симуляция] Включение MSISupported=1 и DevicePriority=3 для GPU/NVMe PCI", Level.CMD)
                return 1, 0
            ctx.log("   PCI-устройства GPU/NVMe не обнаружены.", Level.WARN)
            return 0, 1
        changes = tuple(
            reg
            for d in devs
            for reg in (
                RegChange(
                    "HKLM",
                    f"{d}\\Device Parameters\\Interrupt Management\\MessageSignaledInterruptProperties",
                    "MSISupported",
                    1,
                    "REG_DWORD",
                ),
                RegChange(
                    "HKLM",
                    f"{d}\\Device Parameters\\Interrupt Management\\Affinity Policy",
                    "DevicePriority",
                    3,
                    "REG_DWORD",
                ),
            )
        )
        return _apply_registry_changes(changes, backup, ctx)

    if tweak.special == "dynamic_tick":
        if ctx.dry_run:
            ctx.log("   [Симуляция] bcdedit /set disabledynamictick yes", Level.CMD)
            return 1, 0
        orig = get_bcd_dynamic_tick_disabled()
        if orig is not None:
            backup.record_system_flag("dynamic_tick_disabled", orig)
            backup.save()
        ok, msg = set_bcd_dynamic_tick_disabled(True)
        if ok:
            ctx.log("   bcdedit: disabledynamictick = yes", Level.OK)
            return 1, 0
        ctx.log(f"   Ошибка bcdedit: {msg}", Level.WARN)
        return 0, 1

    if tweak.special == "gpu_pstate":
        gpus = list_class_subkeys(GPU_CLASS_GUID)
        if not gpus:
            if ctx.dry_run:
                ctx.log("   [Симуляция] DisableDynamicPstate=1, EnableUlps=0 в классе видеоадаптеров", Level.CMD)
                return 1, 0
            ctx.log("   Подразделы видеоадаптеров не найдены.", Level.WARN)
            return 0, 1
        changes = tuple(
            reg
            for g in gpus
            for reg in (
                RegChange("HKLM", g, "DisableDynamicPstate", 1, "REG_DWORD"),
                RegChange("HKLM", g, "EnableUlps", 0, "REG_DWORD"),
            )
        )
        return _apply_registry_changes(changes, backup, ctx)

    if tweak.special == "memory_compression":
        if ctx.dry_run:
            ctx.log("   [Симуляция] Disable-MMAgent -MemoryCompression", Level.CMD)
            return 1, 0
        orig = get_memory_compression_enabled()
        if orig is not None:
            backup.record_system_flag("memory_compression", orig)
            backup.save()
        ok, msg = set_memory_compression_enabled(False)
        if ok:
            ctx.log("   Сжатие памяти (MemoryCompression) отключено.", Level.OK)
            return 1, 0
        ctx.log(f"   Ошибка Disable-MMAgent: {msg}", Level.WARN)
        return 0, 1

    if tweak.special == "hibernation":
        if ctx.dry_run:
            ctx.log("   [Симуляция] powercfg /h off", Level.CMD)
            return 1, 0
        orig = get_hibernation_enabled()
        if orig is not None:
            backup.record_system_flag("hibernation", orig)
            backup.save()
        ok, msg = set_hibernation_enabled(False)
        if ok:
            ctx.log("   Гибернация отключена (hiberfil.sys удалён).", Level.OK)
            return 1, 0
        ctx.log(f"   Ошибка powercfg /h off: {msg}", Level.WARN)
        return 0, 1

    if tweak.special == "nic_extreme":
        nics = list_class_subkeys(NET_CLASS_GUID)
        nic_changes: list[RegChange] = []
        for n in nics:
            for prop in ("*EEE", "EEELinkAdvertisement", "GreenEthernet", "PowerSavingMode"):
                exists, _, _ = read_reg_value("HKLM", n, prop)
                if exists:
                    nic_changes.append(RegChange("HKLM", n, prop, "0", "REG_SZ"))
        if nic_changes:
            _apply_registry_changes(tuple(nic_changes), backup, ctx)

        if ctx.dry_run:
            ctx.log("   [Симуляция] netsh interface teredo set state disabled", Level.CMD)
            return 1, 0
        orig_teredo = get_teredo_disabled()
        if orig_teredo is not None:
            backup.record_system_flag("teredo_disabled", orig_teredo)
            backup.save()
        ok, msg = set_teredo_disabled(True)
        if ok:
            ctx.log("   Туннелирование Teredo отключено.", Level.OK)
            return 1, 0
        ctx.log(f"   Предупреждение Teredo: {msg}", Level.WARN)
        return 1, 0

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
