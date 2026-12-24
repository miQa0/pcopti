"""Главное окно PC Optimizer (CustomTkinter, стиль macOS System Monitor / CleanMyMac).

GUI работает только в главном потоке. Все тяжёлые операции выполняет
Engine в фоновом потоке, а сюда приходят события через EventBus.queue,
которые забираются методом _poll_events() каждые 100 мс.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Optional

import customtkinter as ctk

try:
    from PIL import Image, ImageDraw, ImageTk

    _HAS_PIL = True
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageTk = None  # type: ignore[assignment]
    _HAS_PIL = False

from . import theme
from .. import __app_name__, __version__
from ..core import startup as startup_mod
from ..core.admin import IS_WINDOWS, relaunch_as_admin
from ..core.engine import Engine, RunOptions
from ..core.events import EventBus, Level
from ..core.fs import format_size
from ..core.restore import create_restore_point
from ..core.tweaks_backup import TweaksBackup
from ..core.updater import APP_VERSION, check_for_updates, download_and_apply_update
from ..modules import BaseModule, all_modules
from ..modules.base import Context
from ..modules.custom_remover import (
    PathInspection,
    inspect_paths,
    is_blacklisted,
    remove_paths,
)
from ..modules.disk_cleaner import DiskCleanConfig, get_logical_disks
from ..modules.tweaks import (
    CATEGORIES as TWEAK_CATEGORIES,
    LEVEL_META as TWEAK_LEVEL_META,
    PRESET_BALANCED,
    PRESET_CUSTOM,
    PRESET_DESCRIPTIONS,
    PRESET_EXTREME,
    PRESET_LIGHT,
    PRESET_MAX,
    PRESET_NAMES,
    PRESETS as TWEAK_PRESETS,
    STATUS_LABELS as TWEAK_STATUS_LABELS,
    TWEAKS as PERF_TWEAKS,
    TWEAKS_BY_ID as PERF_TWEAKS_BY_ID,
    analyze_tweaks,
    apply_tweaks,
    preset_for_selection,
    restore_defaults as restore_tweak_defaults,
)
from ..modules.uninstaller import (
    InstalledProgram,
    find_leftovers,
    list_installed_programs,
    remove_leftovers,
    uninstall_program,
)

# ============================================================================
# Палитра и типографика (macOS Sequoia / Sonoma Dark через theme.py)
# ============================================================================

C = {
    "bg": theme.BG_ROOT,
    "sidebar": theme.BG_SIDEBAR,
    "divider": theme.SIDEBAR_DIVIDER,
    "panel": theme.BG_CARD,
    "card": theme.BG_CARD,
    "card_hover": theme.BG_CARD_HOVER,
    "elevated": theme.BG_ELEVATED,
    "surface_alt": theme.BG_SURFACE_ALT,
    "border": theme.BORDER_SUBTLE,
    "glow": theme.BORDER_GLOW,
    "text": theme.TEXT_PRIMARY,
    "secondary": theme.TEXT_SECONDARY,
    "muted": theme.TEXT_SECONDARY,
    "dim": theme.TEXT_MUTED,
    "tech": theme.TEXT_TECH,
    "accent": theme.ACCENT_PRIMARY,
    "accent_hover": theme.ACCENT_HOVER,
    "accent_soft": theme.ACCENT_SOFT,
    "select": theme.SELECT_BG,
    "ok": theme.SUCCESS,
    "warn": theme.WARNING,
    "err": theme.DANGER,
    "err_hover": "#DC2626",
    "extreme": theme.EXTREME,
    "deep": theme.ACCENT_PRIMARY,
    "deep_hover": theme.ACCENT_HOVER,
    "skip": theme.TEXT_MUTED,
    "cmd": theme.TEXT_TECH,
    "debug": theme.TEXT_MUTED,
    "term_bg": theme.BG_INPUT,
}

LOG_COLORS = {
    Level.INFO: C["text"],
    Level.OK: C["ok"],
    Level.WARN: C["warn"],
    Level.ERROR: C["err"],
    Level.SKIP: C["skip"],
    Level.CMD: C["cmd"],
    Level.DEBUG: C["debug"],
    Level.HEAD: C["tech"],
}

TAB_DASHBOARD = "dashboard"
TAB_STANDARD = "standard"
TAB_DEEP = "deep"
TAB_DISK_CLEAN = "disk_clean"
TAB_CUSTOM_REMOVE = "custom_remove"
TAB_UNINSTALLER = "uninstaller"
TAB_STARTUP = "startup"

TAB_META: dict[str, tuple[str, str, str]] = {
    TAB_DASHBOARD: (
        "Обзор / Монитор",
        "◉",
        "Системный мониторинг в реальном времени, состояние оптимизации и быстрые действия",
    ),
    TAB_STANDARD: (
        "Очистка",
        "✦",
        "Безопасная очистка временных файлов Windows, кэша браузеров, обновлений и корзины",
    ),
    TAB_DEEP: (
        "Оптимизация",
        "⚡",
        "34 системных твика производительности с 5 профилями, бэкапом и откатом + обслуживание DISM",
    ),
    TAB_DISK_CLEAN: (
        "Диски",
        "⛁",
        "Глубокий поиск и выборочная очистка временных файлов, кэша и логов по логическим дискам",
    ),
    TAB_CUSTOM_REMOVE: (
        "Файлы",
        "◫",
        "Выборочное удаление пользовательских файлов и папок с защитой системных путей",
    ),
    TAB_UNINSTALLER: (
        "Программы",
        "◩",
        "Удаление установленных программ с поиском и очисткой остаточных папок",
    ),
    TAB_STARTUP: (
        "Автозагрузка",
        "⚙",
        "Управление элементами автозагрузки Windows (StartupApproved) без удаления записей",
    ),
}

PRESET_COLORS: dict[str, str] = {
    PRESET_LIGHT: "#10B981",
    PRESET_BALANCED: "#3B82F6",
    PRESET_MAX: "#F97316",
    PRESET_EXTREME: "#F43F5E",
    PRESET_CUSTOM: theme.TEXT_TECH,
}

MAX_LOG_LINES = 6000
FONT_FAMILY = theme.FONT_FAMILY
MONO_FAMILY = theme.MONO_FAMILY


def font(size: int = 13, weight: str = "normal") -> ctk.CTkFont:
    return theme.font(size=size, weight=weight)


def mono_font(size: int = 12, weight: str = "normal") -> ctk.CTkFont:
    return theme.mono_font(size=size, weight=weight)


def _apply_windows_frame(window: tk.Misc) -> None:
    """Перекрашивает системный заголовок и рамку окна Windows 11 в macOS Dark (#141418)."""
    if not IS_WINDOWS:
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        dwmapi = ctypes.windll.dwmapi
        # COLORREF формат: 0x00BBGGRR
        caption_color = ctypes.c_int(0x00181414)  # #141418
        border_color = ctypes.c_int(0x003B2F2F)   # #2F2F3B
        text_color = ctypes.c_int(0x00F7F5F5)     # #F5F5F7
        dark_mode = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_mode), ctypes.sizeof(dark_mode))
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption_color), ctypes.sizeof(caption_color))
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border_color), ctypes.sizeof(border_color))
        dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(text_color), ctypes.sizeof(text_color))
    except Exception:
        pass


# ============================================================================
# Системная телеметрия и очистка Standby-памяти (WinAPI без внешних зависимостей)
# ============================================================================

class _SystemTelemetry:
    """Лёгкий считыватель CPU, RAM, частоты CPU и диска C: через WinAPI / stdlib."""

    def __init__(self) -> None:
        self._prev_idle: Optional[int] = None
        self._prev_total: Optional[int] = None
        self.cpu_cores: int = os.cpu_count() or 0
        self.cpu_mhz: Optional[int] = self._read_cpu_mhz()

    @staticmethod
    def _read_cpu_mhz() -> Optional[int]:
        if not IS_WINDOWS:
            return None
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                mhz, _ = winreg.QueryValueEx(key, "~MHz")
                return int(mhz)
        except Exception:
            return None

    def cpu_subtitle(self) -> str:
        parts: list[str] = []
        if self.cpu_mhz:
            parts.append(f"{self.cpu_mhz / 1000.0:.2f} ГГц")
        if self.cpu_cores:
            parts.append(f"{self.cpu_cores} потоков")
        return " • ".join(parts) if parts else "Процессор"

    def sample(self) -> dict[str, Any]:
        cpu_pct: Optional[int] = None
        ram_pct: Optional[int] = None
        ram_used_gb: Optional[float] = None
        ram_total_gb: Optional[float] = None
        ram_avail_gb: Optional[float] = None

        if IS_WINDOWS:
            try:
                idle_ft = wintypes.FILETIME()
                kernel_ft = wintypes.FILETIME()
                user_ft = wintypes.FILETIME()
                if ctypes.windll.kernel32.GetSystemTimes(
                    ctypes.byref(idle_ft), ctypes.byref(kernel_ft), ctypes.byref(user_ft)
                ):
                    idle = (idle_ft.dwHighDateTime << 32) | idle_ft.dwLowDateTime
                    kernel = (kernel_ft.dwHighDateTime << 32) | kernel_ft.dwLowDateTime
                    user = (user_ft.dwHighDateTime << 32) | user_ft.dwLowDateTime
                    total = kernel + user
                    if self._prev_idle is not None and self._prev_total is not None:
                        d_total = total - self._prev_total
                        d_idle = idle - self._prev_idle
                        if d_total > 0:
                            busy = max(0.0, min(100.0, (1.0 - (d_idle / d_total)) * 100.0))
                            cpu_pct = int(round(busy))
                    self._prev_idle = idle
                    self._prev_total = total
            except Exception:
                pass

            try:
                class MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [
                        ("dwLength", wintypes.DWORD),
                        ("dwMemoryLoad", wintypes.DWORD),
                        ("ullTotalPhys", ctypes.c_uint64),
                        ("ullAvailPhys", ctypes.c_uint64),
                        ("ullTotalPageFile", ctypes.c_uint64),
                        ("ullAvailPageFile", ctypes.c_uint64),
                        ("ullTotalVirtual", ctypes.c_uint64),
                        ("ullAvailVirtual", ctypes.c_uint64),
                        ("ullAvailExtendedVirtual", ctypes.c_uint64),
                    ]

                stat = MEMORYSTATUSEX()
                stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
                if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                    ram_pct = int(stat.dwMemoryLoad)
                    gb = 1024.0 ** 3
                    ram_total_gb = stat.ullTotalPhys / gb
                    ram_avail_gb = stat.ullAvailPhys / gb
                    ram_used_gb = max(0.0, ram_total_gb - ram_avail_gb)
            except Exception:
                pass

        return {
            "cpu_pct": cpu_pct,
            "ram_pct": ram_pct,
            "ram_used_gb": ram_used_gb,
            "ram_total_gb": ram_total_gb,
            "ram_avail_gb": ram_avail_gb,
        }

    @staticmethod
    def list_local_disks() -> list[str]:
        """Возвращает список доступных локальных дисков (например ['C:', 'D:', 'E:'])."""
        if not IS_WINDOWS:
            return ["/"]
        drives: list[str] = []
        seen: set[str] = set()
        try:
            import psutil  # type: ignore[import-not-found]

            for part in psutil.disk_partitions(all=False):
                label = part.device.rstrip("\\").upper()
                if label and label not in seen:
                    try:
                        if shutil.disk_usage(part.mountpoint).total > 0:
                            seen.add(label)
                            drives.append(label)
                    except OSError:
                        continue
        except Exception:
            pass
        if not drives:
            try:
                for d in get_logical_disks():
                    label = d.letter.rstrip("\\").upper()
                    if label and label not in seen:
                        seen.add(label)
                        drives.append(label)
            except Exception:
                pass
        if not drives and hasattr(os, "listdrives"):
            try:
                for raw in os.listdrives():
                    label = raw.rstrip("\\").upper()
                    if label and label not in seen:
                        try:
                            usage = shutil.disk_usage(raw)
                            if usage.total > 0:
                                seen.add(label)
                                drives.append(label)
                        except OSError:
                            continue
            except Exception:
                pass
        if not drives:
            sys_drive = os.environ.get("SystemDrive", "C:").rstrip("\\").upper()
            drives = [sys_drive or "C:"]
        return drives

    @staticmethod
    def sample_disk(drive: Optional[str] = None) -> dict[str, Any]:
        if IS_WINDOWS:
            drv = (drive or os.environ.get("SystemDrive", "C:")).rstrip("\\").upper()
            if not drv.endswith(":"):
                drv += ":"
            target = drv + "\\"
        else:
            drv = "/"
            target = "/"
        try:
            usage = shutil.disk_usage(target)
            used = usage.total - usage.free
            pct = (used / usage.total * 100.0) if usage.total > 0 else 0.0
            return {
                "drive": drv,
                "pct": pct,
                "free": usage.free,
                "used": used,
                "total": usage.total,
            }
        except OSError:
            return {"drive": drv, "pct": None, "free": 0, "used": 0, "total": 0}


def _purge_standby_memory(dry_run: bool) -> tuple[bool, str]:
    """Очистка Standby-списка оперативной памяти Windows через NtSetSystemInformation."""
    if dry_run:
        return True, "[Симуляция] Очистка Standby-памяти выполнена в режиме симуляции (память не изменялась)."
    if not IS_WINDOWS:
        return False, "Очистка Standby-памяти доступна только в Windows."

    try:
        # 1. Включаем привилегию SeProfileSingleProcessPrivilege для текущего токена
        TOKEN_ADJUST_PRIVILEGES = 0x0020
        TOKEN_QUERY = 0x0008
        SE_PRIVILEGE_ENABLED = 0x00000002

        class LUID(ctypes.Structure):
            _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

        class LUID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Luid", LUID), ("Attributes", wintypes.DWORD)]

        class TOKEN_PRIVILEGES(ctypes.Structure):
            _fields_ = [("PrivilegeCount", wintypes.DWORD), ("Privileges", LUID_AND_ATTRIBUTES * 1)]

        advapi32 = ctypes.windll.advapi32
        kernel32 = ctypes.windll.kernel32
        ntdll = ctypes.windll.ntdll

        h_token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(),
            TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
            ctypes.byref(h_token),
        ):
            return False, "Не удалось открыть токен процесса (требуются права администратора)."

        try:
            luid = LUID()
            if not advapi32.LookupPrivilegeValueW(None, "SeProfileSingleProcessPrivilege", ctypes.byref(luid)):
                return False, "Не удалось получить привилегию SeProfileSingleProcessPrivilege."
            tp = TOKEN_PRIVILEGES()
            tp.PrivilegeCount = 1
            tp.Privileges[0].Luid = luid
            tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
            advapi32.AdjustTokenPrivileges(h_token, False, ctypes.byref(tp), 0, None, None)
        finally:
            kernel32.CloseHandle(h_token)

        # 2. SystemMemoryListInformation (80), MemoryPurgeStandbyList (4)
        SystemMemoryListInformation = 80
        MemoryPurgeStandbyList = ctypes.c_int(4)
        status = ntdll.NtSetSystemInformation(
            SystemMemoryListInformation,
            ctypes.byref(MemoryPurgeStandbyList),
            ctypes.sizeof(MemoryPurgeStandbyList),
        )
        # 3. Также аккуратно сжимаем рабочий набор текущего процесса
        try:
            kernel32.SetProcessWorkingSetSize(kernel32.GetCurrentProcess(), ctypes.c_size_t(-1), ctypes.c_size_t(-1))
        except Exception:
            pass

        if status == 0:
            return True, "Кэш Standby-памяти успешно очищен."
        return False, f"NtSetSystemInformation вернул статус 0x{status & 0xFFFFFFFF:08X} (проверьте права администратора)."
    except Exception as exc:
        return False, f"Ошибка очистки Standby-памяти: {exc}"


def _debounce_scrollable(widget: ctk.CTkScrollableFrame, delay_ms: int = 120) -> None:
    """Дебаунс пересчёта scrollregion при <Configure>, чтобы окно не лагало при перетаскивании."""
    inner = getattr(widget, "_parent_frame", None)
    canvas = getattr(widget, "_parent_canvas", None)
    if inner is None or canvas is None:
        return
    job: list[Optional[str]] = [None]
    last_size: list[tuple[int, int]] = [(-1, -1)]

    def _apply() -> None:
        job[0] = None
        if inner.winfo_exists() and canvas.winfo_exists():
            canvas.configure(scrollregion=canvas.bbox("all"))

    def _on_configure(event: Any = None) -> None:
        if event is not None:
            size = (getattr(event, "width", -1), getattr(event, "height", -1))
            if size == last_size[0]:
                return
            last_size[0] = size
        if job[0] is not None:
            widget.after_cancel(job[0])
        job[0] = widget.after(delay_ms, _apply)

    inner.bind("<Configure>", _on_configure)


# ============================================================================
# Виджеты интерфейса (macOS карточки, живой график CPU/RAM)
# ============================================================================

class ModuleRow(ctk.CTkFrame):
    """macOS-карточка модуля очистки: чекбокс, описание, объём."""

    def __init__(self, master: Any, module: BaseModule, accent: str, hover: str) -> None:
        super().__init__(
            master,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        self.module = module
        self.var = tk.BooleanVar(value=module.default_enabled)
        self.grid_columnconfigure(0, weight=1)

        self.check = ctk.CTkCheckBox(
            self,
            text=module.title,
            variable=self.var,
            font=font(13, "bold"),
            fg_color=accent,
            hover_color=hover,
            border_color=C["border"],
            checkbox_width=20,
            checkbox_height=20,
            corner_radius=6,
            text_color=C["text"],
        )
        self.check.grid(row=0, column=0, sticky="w", padx=16, pady=(12, 3))

        self.size_label = ctk.CTkLabel(
            self,
            text="—" if module.analyzable else "без анализа",
            font=mono_font(12, "bold"),
            text_color=C["tech"] if module.analyzable else C["dim"],
            width=150,
            anchor="e",
        )
        self.size_label.grid(row=0, column=1, sticky="e", padx=16, pady=(12, 3))

        text = module.description
        if module.warning:
            text += f"\n⚠ {module.warning}"
        self.desc = ctk.CTkLabel(
            self,
            text=text,
            font=font(11),
            text_color=C["secondary"],
            anchor="w",
            justify="left",
            wraplength=760,
        )
        self.desc.grid(row=1, column=0, columnspan=2, sticky="w", padx=(46, 16), pady=(0, 12))

    @property
    def selected(self) -> bool:
        return bool(self.var.get())

    def set_state(self, enabled: bool) -> None:
        self.check.configure(state="normal" if enabled else "disabled")

    def set_size(self, text: str, color: Optional[str] = None) -> None:
        self.size_label.configure(text=text, text_color=color or C["text"])


class LiveHistoryChart(ctk.CTkFrame):
    """Живой 60-секундный график нагрузки CPU и RAM в стиле iStat Menus на tk.Canvas."""

    def __init__(self, master: Any, max_points: int = 60, **kwargs: Any) -> None:
        kwargs.setdefault("fg_color", C["card"])
        kwargs.setdefault("corner_radius", theme.RADIUS_CARD)
        kwargs.setdefault("border_width", 1)
        kwargs.setdefault("border_color", C["border"])
        super().__init__(master, **kwargs)

        self._max_points = max_points
        self._cpu_history: list[float] = []
        self._ram_history: list[float] = []
        self._photo: Optional[Any] = None

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        head = ctk.CTkFrame(self, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 6))
        head.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            head,
            text="Нагрузка CPU / RAM за 60 секунд",
            font=font(13, "bold"),
            text_color=C["text"],
            anchor="w",
        ).grid(row=0, column=0, sticky="w")

        legend = ctk.CTkFrame(head, fg_color="transparent")
        legend.grid(row=0, column=1, sticky="e")

        self._cpu_legend = ctk.CTkLabel(
            legend,
            text="● CPU --%",
            font=mono_font(11, "bold"),
            text_color=theme.ACCENT_PRIMARY,
        )
        self._cpu_legend.grid(row=0, column=0, padx=(0, 14))

        self._ram_legend = ctk.CTkLabel(
            legend,
            text="● RAM --%",
            font=mono_font(11, "bold"),
            text_color=theme.SUCCESS,
        )
        self._ram_legend.grid(row=0, column=1)

        self._canvas = tk.Canvas(
            self,
            height=138,
            bg=C["card"],
            highlightthickness=0,
            bd=0,
        )
        self._canvas.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))
        self._canvas.bind("<Configure>", lambda _e: self._render_chart())

    def push_sample(self, cpu_pct: Optional[float], ram_pct: Optional[float]) -> None:
        if cpu_pct is not None:
            self._cpu_history.append(max(0.0, min(100.0, float(cpu_pct))))
            if len(self._cpu_history) > self._max_points:
                self._cpu_history = self._cpu_history[-self._max_points :]
            self._cpu_legend.configure(text=f"● CPU {int(round(cpu_pct)):02d}%")
        if ram_pct is not None:
            self._ram_history.append(max(0.0, min(100.0, float(ram_pct))))
            if len(self._ram_history) > self._max_points:
                self._ram_history = self._ram_history[-self._max_points :]
            self._ram_legend.configure(text=f"● RAM {int(round(ram_pct)):02d}%")
        self._render_chart()

    @staticmethod
    def _catmull_rom_points(points: list[tuple[float, float]], steps: int = 8) -> list[tuple[float, float]]:
        """Интерполирует ломаную в плавную кривую Catmull-Rom."""
        n = len(points)
        if n < 3:
            return list(points)
        result: list[tuple[float, float]] = []
        for i in range(n - 1):
            p0 = points[max(0, i - 1)]
            p1 = points[i]
            p2 = points[i + 1]
            p3 = points[min(n - 1, i + 2)]
            for s in range(steps):
                t = s / float(steps)
                t2 = t * t
                t3 = t2 * t
                x = 0.5 * (
                    (2 * p1[0])
                    + (-p0[0] + p2[0]) * t
                    + (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2
                    + (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3
                )
                y = 0.5 * (
                    (2 * p1[1])
                    + (-p0[1] + p2[1]) * t
                    + (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2
                    + (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3
                )
                result.append((x, y))
        result.append(points[-1])
        return result

    def _render_chart(self) -> None:
        c = self._canvas
        if not c.winfo_exists():
            return
        c.delete("all")
        w = max(c.winfo_width(), 240)
        h = max(c.winfo_height(), 110)

        pad_l = 36
        pad_r = 12
        pad_t = 10
        pad_b = 20
        plot_w = max(40, w - pad_l - pad_r)
        plot_h = max(40, h - pad_t - pad_b)

        if _HAS_PIL:
            ss = 3  # 3x суперсэмплинг + LANCZOS для сглаженных кривых и заливки
            w_ss, h_ss = w * ss, h * ss
            pl, pt, pw, ph = pad_l * ss, pad_t * ss, plot_w * ss, plot_h * ss
            base_y = pt + ph

            bg_rgb = theme._hex_to_rgb(C["card"])
            img = Image.new("RGBA", (w_ss, h_ss), (*bg_rgb, 255))
            draw = ImageDraw.Draw(img, "RGBA")

            # Мягкая горизонтальная сетка (0%, 25%, 50%, 75%, 100%)
            for pct in (0, 25, 50, 75, 100):
                y = int(round(pt + ph - (pct / 100.0) * ph))
                grid_col = (44, 44, 56, 255) if pct in (0, 100) else (38, 38, 49, 255)
                if pct in (0, 100):
                    draw.line((pl, y, pl + pw, y), fill=grid_col, width=ss)
                else:
                    dash_len = 5 * ss
                    gap_len = 7 * ss
                    x_cur = pl
                    while x_cur < pl + pw:
                        draw.line((x_cur, y, min(pl + pw, x_cur + dash_len), y), fill=grid_col, width=max(1, ss - 1))
                        x_cur += dash_len + gap_len

            def draw_series_pil(data: list[float], hex_color: str, fill_alpha: int) -> None:
                if len(data) < 2:
                    return
                step_x = pw / max(1, self._max_points - 1)
                offset = self._max_points - len(data)
                raw_pts: list[tuple[float, float]] = []
                for idx, val in enumerate(data):
                    x = pl + (offset + idx) * step_x
                    y = pt + ph - (val / 100.0) * ph
                    raw_pts.append((x, y))

                smooth_pts = self._catmull_rom_points(raw_pts, steps=8)
                clamped_pts = [(x, max(float(pt), min(float(base_y), y))) for x, y in smooth_pts]

                r, g, b = theme._hex_to_rgb(hex_color)
                # Мягкая полупрозрачная заливка под кривой
                poly = [(clamped_pts[0][0], float(base_y))] + clamped_pts + [(clamped_pts[-1][0], float(base_y))]
                draw.polygon(poly, fill=(r, g, b, fill_alpha))

                # Плавная сглаженная кривая
                draw.line(clamped_pts, fill=(r, g, b, 255), width=int(round(2.2 * ss)), joint="curve")

                # Аккуратная точка последнего значения
                lx, ly = clamped_pts[-1]
                r_outer = 4.2 * ss
                r_inner = 2.8 * ss
                draw.ellipse((lx - r_outer, ly - r_outer, lx + r_outer, ly + r_outer), fill=(*bg_rgb, 255))
                draw.ellipse((lx - r_inner, ly - r_inner, lx + r_inner, ly + r_inner), fill=(r, g, b, 255))

            draw_series_pil(self._ram_history, theme.SUCCESS, fill_alpha=36)
            draw_series_pil(self._cpu_history, theme.ACCENT_PRIMARY, fill_alpha=46)

            img_aa = img.resize((w, h), Image.Resampling.LANCZOS)
            self._photo = ImageTk.PhotoImage(img_aa)
            c.create_image(0, 0, anchor="nw", image=self._photo)
        else:
            for pct in (0, 25, 50, 75, 100):
                y = pad_t + plot_h - (pct / 100.0) * plot_h
                c.create_line(
                    pad_l,
                    y,
                    pad_l + plot_w,
                    y,
                    fill="#2A2A35" if pct in (0, 100) else "#252530",
                    dash=(2, 4) if pct not in (0, 100) else (),
                    width=1,
                )

            def draw_series_tk(data: list[float], color: str) -> None:
                if len(data) < 2:
                    return
                step_x = plot_w / max(1, self._max_points - 1)
                offset = self._max_points - len(data)
                pts: list[float] = []
                for idx, val in enumerate(data):
                    x = pad_l + (offset + idx) * step_x
                    y = pad_t + plot_h - (val / 100.0) * plot_h
                    pts.extend((x, y))
                c.create_line(*pts, fill=color, width=2.2, smooth=True)
                lx, ly = pts[-2], pts[-1]
                c.create_oval(lx - 3.5, ly - 3.5, lx + 3.5, ly + 3.5, fill=color, outline=C["card"], width=1.5)

            draw_series_tk(self._ram_history, theme.SUCCESS)
            draw_series_tk(self._cpu_history, theme.ACCENT_PRIMARY)

        # Чёткие текстовые подписи осей поверх сглаженного графика
        for pct in (0, 50, 100):
            y = pad_t + plot_h - (pct / 100.0) * plot_h
            c.create_text(
                pad_l - 6,
                y,
                text=f"{pct}%",
                fill=theme.TEXT_MUTED,
                font=(MONO_FAMILY, 8),
                anchor="e",
            )
        for label, frac in (("-60с", 0.0), ("-30с", 0.5), ("сейчас", 1.0)):
            x = pad_l + plot_w * frac
            anchor = "w" if frac == 0.0 else ("e" if frac == 1.0 else "center")
            c.create_text(
                x,
                h - 6,
                text=label,
                fill=theme.TEXT_MUTED,
                font=(MONO_FAMILY, 8),
                anchor=anchor,
            )


# ============================================================================
# Главное приложение
# ============================================================================

class App(ctk.CTk):
    def __init__(self, admin: bool) -> None:
        super().__init__()
        self.admin = admin
        self.bus = EventBus()
        self.modules = all_modules()
        self.engine = Engine(self.bus, self.modules)
        self.rows: dict[str, ModuleRow] = {}

        # Состояние навигации и скрываемой консоли
        self._current_tab: str = TAB_DASHBOARD
        self._tab_frames: dict[str, ctk.CTkFrame] = {}
        self._sidebar_btns: dict[str, theme.SidebarButton] = {}
        self.log_visible: bool = False

        # Состояние операций
        self._busy = False
        self._restore_locked = False
        self._restore_user_choice = True
        self._hidden_skips = 0
        self._analysis_group = "standard"
        self._last_junk_bytes: Optional[int] = None

        # Автозагрузка
        self._startup_items: list[startup_mod.StartupItem] = []
        self._startup_vars: dict[str, tk.BooleanVar] = {}
        self._startup_by_iid: dict[str, startup_mod.StartupItem] = {}
        self._startup_switches: list[ctk.CTkSwitch] = []

        # Пользовательское удаление файлов
        self._custom_paths: list[str] = []
        self._custom_inspections: dict[str, PathInspection] = {}
        self._custom_selected_path: Optional[str] = None
        self._custom_by_iid: dict[str, str] = {}
        self._custom_row_frames: dict[str, ctk.CTkFrame] = {}
        self._custom_cancel = threading.Event()

        # Деинсталлятор программ
        self._uninst_programs: list[InstalledProgram] = []
        self._uninst_filtered: list[InstalledProgram] = []
        self._uninst_selected: Optional[InstalledProgram] = None
        self._uninst_by_iid: dict[str, InstalledProgram] = {}
        self._uninst_row_frames: list[ctk.CTkFrame] = []
        self._uninst_cancel = threading.Event()

        # Твики оптимизации
        self._tweak_selected: set[str] = set(TWEAK_PRESETS[PRESET_BALANCED])
        self._tweak_statuses: dict[str, str] = {t.id: "unknown" for t in PERF_TWEAKS}
        self._tweak_by_iid: dict[str, str] = {}
        self._tweak_active_id: Optional[str] = PERF_TWEAKS[0].id if PERF_TWEAKS else None
        self._tweak_cancel = threading.Event()
        self._deep_view_mode = "tweaks"
        self._dash_tweak_running: bool = False
        self._dash_tweak_total: int = 0
        self._dash_opt_indeterminate: bool = False
        self._tweak_tooltip = theme.HoverTooltip(self, wraplength=360)
        self._tweak_hover_iid: Optional[str] = None

        # Блокируемые виджеты, дебаунс перетаскивания и телеметрия
        self._lockable: list[Any] = []
        self._last_win_size: tuple[int, int] = (-1, -1)
        self._last_win_pos: tuple[int, int] = (-1, -1)
        self._move_defer_until: float = 0.0
        self._telemetry = _SystemTelemetry()
        self._dash_disks: list[str] = self._telemetry.list_local_disks()
        self._selected_dash_disk: str = self._dash_disks[0]
        self._telemetry_tick: int = 0
        self._indeterminate: bool = False
        self._update_info: Optional[dict[str, str]] = None

        theme.style_treeview()

        self.title(f"{__app_name__} {APP_VERSION}" + ("" if admin else "  —  ограниченный режим"))
        self.geometry("1420x860")
        self.minsize(1180, 720)
        self.configure(fg_color=C["bg"])

        # Двухколоночная корневая сетка:
        # col 0 = Sidebar (224px), col 1 = Divider (1px), col 2 = Main Workspace (weight=1)
        self.grid_columnconfigure(0, weight=0, minsize=224)
        self.grid_columnconfigure(1, weight=0, minsize=1)
        self.grid_columnconfigure(2, weight=1)
        self.grid_rowconfigure(0, weight=1)

        _apply_windows_frame(self)

        self._build_sidebar()
        self._build_workspace()

        self._reload_startup()
        self._reload_uninstaller()
        self._select_tab(TAB_DASHBOARD)
        self._on_dry_toggle()
        self._update_dashboard_cards()
        self._intro()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_events)
        self.after(400, self._update_telemetry)
        self.after(2000, self._check_updates_async)

    def _update_dimensions_event(self, event: Any = None) -> None:
        """Игнорируем <Configure>, если изменилась только позиция (x, y) окна."""
        if event is not None and event.widget is not self:
            return
        if event is not None:
            size = (event.width, event.height)
            pos = (event.x, event.y)
            if size == self._last_win_size:
                if pos != self._last_win_pos:
                    self._last_win_pos = pos
                    self._move_defer_until = time.monotonic() + 0.15
                return
            self._last_win_size = size
            self._last_win_pos = pos
        super()._update_dimensions_event(event)

    def _update_telemetry(self) -> None:
        if not self.winfo_exists():
            return
        if time.monotonic() >= self._move_defer_until:
            sample = self._telemetry.sample()
            cpu_pct = sample["cpu_pct"]
            ram_pct = sample["ram_pct"]
            ram_used = sample["ram_used_gb"]
            ram_total = sample["ram_total_gb"]

            # Обновляем круговые индикаторы и график на Дашборде
            if cpu_pct is not None:
                self.dash_cpu_gauge.set_value(cpu_pct, subtext=self._telemetry.cpu_subtitle())
            if ram_pct is not None:
                ram_sub = (
                    f"{ram_used:.1f} / {ram_total:.1f} ГБ"
                    if (ram_used is not None and ram_total is not None)
                    else "Оперативная память"
                )
                self.dash_ram_gauge.set_value(ram_pct, subtext=ram_sub)

            self.dash_history_chart.push_sample(cpu_pct, ram_pct)

            # Выбранный локальный диск обновляем при первом тике и далее каждые 10 секунд
            if self._telemetry_tick % 10 == 0:
                self._refresh_dash_disk(animate=(self._telemetry_tick > 0))
            self._telemetry_tick += 1

        self.after(1000, self._update_telemetry)

    # ================================================================ layout: Sidebar
    def _build_sidebar(self) -> None:
        sidebar = ctk.CTkFrame(
            self,
            width=224,
            fg_color=C["sidebar"],
            corner_radius=0,
        )
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.grid_propagate(False)
        sidebar.grid_columnconfigure(0, weight=1)
        sidebar.grid_rowconfigure(2, weight=1)

        # Вертикальная разделительная линия 1px (#2A2A34)
        divider = tk.Frame(self, width=1, bg=C["divider"], highlightthickness=0, bd=0)
        divider.grid(row=0, column=1, sticky="ns")

        # Логотип приложения вверху сайдбара
        brand = ctk.CTkFrame(sidebar, fg_color="transparent")
        brand.grid(row=0, column=0, sticky="ew", padx=16, pady=(20, 14))
        brand.grid_columnconfigure(1, weight=1)

        logo_icon = ctk.CTkLabel(
            brand,
            text="◈",
            width=36,
            height=36,
            corner_radius=10,
            fg_color=C["accent"],
            text_color="#FFFFFF",
            font=font(18, "bold"),
        )
        logo_icon.grid(row=0, column=0, rowspan=2, padx=(0, 10), sticky="w")

        ctk.CTkLabel(
            brand,
            text=__app_name__,
            font=font(15, "bold"),
            text_color=C["text"],
            anchor="w",
        ).grid(row=0, column=1, sticky="sw")

        ctk.CTkLabel(
            brand,
            text=f"v{APP_VERSION} • Pro Utility",
            font=mono_font(10),
            text_color=C["secondary"],
            anchor="w",
        ).grid(row=1, column=1, sticky="nw")

        # Разделитель под логотипом
        tk.Frame(sidebar, height=1, bg=C["divider"]).grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 10))

        # Навигация (вертикальный список SidebarButton)
        nav = ctk.CTkFrame(sidebar, fg_color="transparent")
        nav.grid(row=2, column=0, sticky="nsew", padx=10, pady=2)
        nav.grid_columnconfigure(0, weight=1)

        nav_order = [
            (TAB_DASHBOARD, None, C["accent"]),
            (TAB_STANDARD, None, C["accent"]),
            (TAB_DEEP, str(len(PERF_TWEAKS)), C["accent"]),
            (TAB_DISK_CLEAN, None, C["accent"]),
            (TAB_CUSTOM_REMOVE, None, C["accent"]),
            (TAB_UNINSTALLER, None, C["accent"]),
            (TAB_STARTUP, None, C["accent"]),
        ]
        for idx, (key, badge, accent_col) in enumerate(nav_order):
            title, icon, _desc = TAB_META[key]
            btn = theme.SidebarButton(
                nav,
                text=title,
                icon=icon,
                badge=badge,
                badge_color="#2D3347",
                badge_text_color=C["tech"],
                accent_color=accent_col,
                active=(key == TAB_DASHBOARD),
                command=lambda k=key: self._select_tab(k),
            )
            btn.grid(row=idx, column=0, sticky="ew", pady=2)
            self._sidebar_btns[key] = btn

        # Нижний блок сайдбара: права администратора + переключатель Dry-Run
        footer = ctk.CTkFrame(sidebar, fg_color="transparent")
        footer.grid(row=3, column=0, sticky="ew", padx=12, pady=(8, 16))
        footer.grid_columnconfigure(0, weight=1)

        tk.Frame(footer, height=1, bg=C["divider"]).grid(row=0, column=0, sticky="ew", pady=(0, 12))

        # Индикатор прав администратора
        admin_bg = "#172A20" if self.admin else "#2D191B"
        admin_col = C["ok"] if self.admin else C["err"]
        admin_txt = "● Администратор" if self.admin else "● Обычный режим"
        role_card = ctk.CTkFrame(
            footer,
            fg_color=admin_bg,
            border_width=1,
            border_color=admin_col,
            corner_radius=theme.RADIUS_BUTTON,
        )
        role_card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        role_card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            role_card,
            text=admin_txt,
            font=mono_font(11, "bold"),
            text_color=admin_col,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=10, pady=7)

        # Компактный переключатель Симуляция (Dry-Run)
        dry_card = ctk.CTkFrame(
            footer,
            fg_color=C["card"],
            border_width=1,
            border_color=C["border"],
            corner_radius=theme.RADIUS_BUTTON,
        )
        dry_card.grid(row=2, column=0, sticky="ew")
        dry_card.grid_columnconfigure(0, weight=1)

        self.dry_var = tk.BooleanVar(value=not self.admin)
        self.dry_switch = ctk.CTkSwitch(
            dry_card,
            text="Симуляция (Dry-Run)",
            variable=self.dry_var,
            command=self._on_dry_toggle,
            font=font(11, "bold"),
            fg_color="#323240",
            button_color="#F5F5F7",
            button_hover_color="#FFFFFF",
            progress_color=C["warn"],
            text_color=C["text"],
            switch_width=36,
            switch_height=18,
        )
        self.dry_switch.grid(row=0, column=0, sticky="ew", padx=10, pady=9)
        self._lockable.append(self.dry_switch)

    # ================================================================ layout: Workspace
    def _build_workspace(self) -> None:
        self._workspace = ctk.CTkFrame(self, fg_color=C["bg"], corner_radius=0)
        self._workspace.grid(row=0, column=2, sticky="nsew")
        self._workspace.grid_columnconfigure(0, weight=1)
        self._workspace.grid_rowconfigure(2, weight=1)

        # 0. Верхняя полоса заголовка текущей вкладки
        self._build_topbar()

        # 1. Опциональный баннер прав администратора
        self._build_admin_banner()

        # 2. Основная область (слева контент 100% ширины, справа скрываемая консоль)
        self._body = ctk.CTkFrame(self._workspace, fg_color="transparent")
        self._body.grid(row=2, column=0, sticky="nsew", padx=20, pady=(8, 8))
        self._body.grid_columnconfigure(0, weight=1)
        self._body.grid_columnconfigure(1, weight=0, minsize=0)
        self._body.grid_rowconfigure(0, weight=1)

        # Левая колонка тела (вкладки + карточка точки восстановления)
        self._main_col = ctk.CTkFrame(self._body, fg_color="transparent")
        self._main_col.grid(row=0, column=0, sticky="nsew")
        self._main_col.grid_columnconfigure(0, weight=1)
        self._main_col.grid_rowconfigure(0, weight=1)

        self._tab_container = ctk.CTkFrame(self._main_col, fg_color="transparent")
        self._tab_container.grid(row=0, column=0, sticky="nsew")
        self._tab_container.grid_columnconfigure(0, weight=1)
        self._tab_container.grid_rowconfigure(0, weight=1)

        # Создаём все 7 вкладок
        for key in (
            TAB_DASHBOARD,
            TAB_STANDARD,
            TAB_DEEP,
            TAB_DISK_CLEAN,
            TAB_CUSTOM_REMOVE,
            TAB_UNINSTALLER,
            TAB_STARTUP,
        ):
            frame = ctk.CTkFrame(self._tab_container, fg_color="transparent")
            frame.grid(row=0, column=0, sticky="nsew")
            frame.grid_remove()
            self._tab_frames[key] = frame

        self._build_dashboard_tab(self._tab_frames[TAB_DASHBOARD])
        self._build_standard_tab(self._tab_frames[TAB_STANDARD])
        self._build_deep_tab(self._tab_frames[TAB_DEEP])
        self._build_disk_clean_tab(self._tab_frames[TAB_DISK_CLEAN])
        self._build_custom_remove_tab(self._tab_frames[TAB_CUSTOM_REMOVE])
        self._build_uninstaller_tab(self._tab_frames[TAB_UNINSTALLER])
        self._build_startup_tab(self._tab_frames[TAB_STARTUP])

        # Карточка точки восстановления (показывается на рабочих вкладках, скрыта на Дашборде)
        self._build_restore_card()

        # Правая скрываемая панель консоли логов (по умолчанию скрыта: self.log_visible = False)
        self._build_log_panel()

        # 3. Компактная нижняя панель статуса
        self._build_status_bar()

    def _build_topbar(self) -> None:
        topbar = ctk.CTkFrame(self._workspace, fg_color="transparent")
        topbar.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 4))
        topbar.grid_columnconfigure(0, weight=1)

        title_wrap = ctk.CTkFrame(topbar, fg_color="transparent")
        title_wrap.grid(row=0, column=0, sticky="w")

        self.page_title_label = ctk.CTkLabel(
            title_wrap,
            text="Обзор / Монитор",
            font=font(21, "bold"),
            text_color=C["text"],
            anchor="w",
        )
        self.page_title_label.grid(row=0, column=0, sticky="w")

        self.page_subtitle_label = ctk.CTkLabel(
            title_wrap,
            text="",
            font=font(12),
            text_color=C["secondary"],
            anchor="w",
        )
        self.page_subtitle_label.grid(row=1, column=0, sticky="w", pady=(1, 0))

        right_controls = ctk.CTkFrame(topbar, fg_color="transparent")
        right_controls.grid(row=0, column=1, sticky="e")

        self.dry_badge = ctk.CTkLabel(
            right_controls,
            text="",
            font=mono_font(11, "bold"),
            text_color=C["warn"],
        )
        self.dry_badge.grid(row=0, column=0, padx=(0, 12))

        self.update_btn = ctk.CTkButton(
            right_controls,
            text="↑ Доступно обновление",
            height=34,
            corner_radius=theme.RADIUS_PILL,
            font=mono_font(11, "bold"),
            fg_color="#173324",
            hover_color="#1F4732",
            border_width=1,
            border_color=theme.SUCCESS,
            text_color=theme.SUCCESS,
            command=self._show_update_modal,
        )
        self.update_btn.grid(row=0, column=1, padx=(0, 10))
        self.update_btn.grid_remove()

        self.log_toggle_top_btn = ctk.CTkButton(
            right_controls,
            text=">_ Консоль логов: ВЫКЛ",
            height=34,
            corner_radius=theme.RADIUS_BUTTON,
            font=mono_font(11, "bold"),
            fg_color=C["card"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["secondary"],
            command=self._toggle_log_panel,
        )
        self.log_toggle_top_btn.grid(row=0, column=2)

    def _build_admin_banner(self) -> None:
        if self.admin:
            return
        banner = ctk.CTkFrame(
            self._workspace,
            fg_color="#2B161A",
            border_color=C["err"],
            border_width=1,
            corner_radius=theme.RADIUS_CARD,
        )
        banner.grid(row=1, column=0, sticky="ew", padx=20, pady=(6, 2))
        banner.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            banner,
            font=font(12),
            text_color=C["text"],
            justify="left",
            anchor="w",
            text=(
                "Программа запущена без прав администратора. Доступны только анализ и режим симуляции: "
                "очистка системных папок, DISM, точка восстановления и изменения автозагрузки требуют повышения прав."
            ),
            wraplength=760,
        ).grid(row=0, column=0, sticky="w", padx=16, pady=10)
        ctk.CTkButton(
            banner,
            text="Перезапустить от имени администратора",
            height=34,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12, "bold"),
            fg_color=C["err"],
            hover_color=C["err_hover"],
            command=self._restart_as_admin,
        ).grid(row=0, column=1, padx=14, pady=10)

    def _build_restore_card(self) -> None:
        self._safety_card = ctk.CTkFrame(
            self._main_col,
            fg_color=C["card"],
            border_width=1,
            border_color=C["border"],
            corner_radius=theme.RADIUS_CARD,
        )
        self._safety_card.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        self._safety_card.grid_columnconfigure(0, weight=1)

        self.restore_var = tk.BooleanVar(value=True)
        self.restore_cb = ctk.CTkCheckBox(
            self._safety_card,
            text="Создать точку восстановления перед запуском",
            variable=self.restore_var,
            font=font(12, "bold"),
            fg_color=C["ok"],
            hover_color=C["ok"],
            border_color=C["border"],
            corner_radius=6,
            text_color=C["text"],
            text_color_disabled=C["text"],
        )
        self.restore_cb.grid(row=0, column=0, sticky="w", padx=16, pady=(10, 2))

        self.restore_note = ctk.CTkLabel(
            self._safety_card,
            text="",
            font=font(11),
            text_color=C["warn"],
            anchor="w",
            justify="left",
            wraplength=820,
        )
        self.restore_note.grid(row=1, column=0, sticky="w", padx=46)

        self.bypass_var = tk.BooleanVar(value=True)
        self.bypass_cb = ctk.CTkCheckBox(
            self._safety_card,
            variable=self.bypass_var,
            font=font(11),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["border"],
            corner_radius=6,
            text_color=C["secondary"],
            text="Временно снять лимит Windows «1 точка в 24 ч» (параметр реестра затем восстанавливается)",
        )
        self.bypass_cb.grid(row=2, column=0, sticky="w", padx=16, pady=(3, 10))
        self._lockable.append(self.bypass_cb)

    def _build_log_panel(self) -> None:
        self._log_panel = ctk.CTkFrame(
            self._body,
            width=430,
            fg_color=C["card"],
            border_width=1,
            border_color=C["border"],
            corner_radius=theme.RADIUS_CARD,
        )
        self._log_panel.grid(row=0, column=1, sticky="nsew", padx=(14, 0))
        self._log_panel.grid_propagate(False)
        self._log_panel.grid_columnconfigure(0, weight=1)
        self._log_panel.grid_rowconfigure(1, weight=1)

        head = ctk.CTkFrame(self._log_panel, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))
        head.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            head,
            text=">_ Консоль событий",
            font=mono_font(12, "bold"),
            text_color=C["text"],
            anchor="w",
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkButton(
            head,
            text="✕",
            width=28,
            height=26,
            corner_radius=8,
            font=font(12, "bold"),
            fg_color="transparent",
            hover_color=C["card_hover"],
            text_color=C["secondary"],
            command=self._toggle_log_panel,
        ).grid(row=0, column=1, sticky="e")

        self.log_box = ctk.CTkTextbox(
            self._log_panel,
            font=mono_font(11),
            fg_color=C["term_bg"],
            text_color=C["text"],
            wrap="word",
            corner_radius=theme.RADIUS_BUTTON,
            border_width=1,
            border_color=C["border"],
            scrollbar_button_color="#3A3A48",
            scrollbar_button_hover_color=C["accent"],
        )
        self.log_box.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 8))
        for level, color in LOG_COLORS.items():
            self.log_box.tag_config(level, foreground=color)
        self.log_box.tag_config("time", foreground=theme.TEXT_MUTED)
        self.log_box.configure(state="disabled")

        tools = ctk.CTkFrame(self._log_panel, fg_color="transparent")
        tools.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 8))
        tools.grid_columnconfigure(0, weight=1)

        self.show_skips_var = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            tools,
            text="Показывать пропуски",
            variable=self.show_skips_var,
            font=font(11),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["border"],
            text_color=C["secondary"],
            checkbox_width=16,
            checkbox_height=16,
            corner_radius=5,
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkButton(
            tools,
            text="Очистить лог",
            width=96,
            height=28,
            corner_radius=8,
            font=font(11),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=self._clear_log,
        ).grid(row=0, column=1, padx=(6, 4))

        ctk.CTkButton(
            tools,
            text="Файл лога",
            width=86,
            height=28,
            corner_radius=8,
            font=font(11),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=self._open_log_file,
        ).grid(row=0, column=2)

        self.summary_sub = ctk.CTkLabel(
            self._log_panel,
            text="Совет: начните с «Анализ» или включите симуляцию.",
            font=font(11),
            text_color=C["secondary"],
            anchor="w",
            justify="left",
            wraplength=390,
        )
        self.summary_sub.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 12))

        # По умолчанию консоль скрыта с главного экрана
        self._log_panel.grid_remove()

    def _build_status_bar(self) -> None:
        bar = ctk.CTkFrame(
            self._workspace,
            fg_color=C["sidebar"],
            border_width=1,
            border_color=C["divider"],
            corner_radius=0,
            height=46,
        )
        bar.grid(row=3, column=0, sticky="ew")
        bar.grid_columnconfigure(2, weight=1)

        self.status_label = ctk.CTkLabel(
            bar,
            text="▸ Готово к работе",
            font=mono_font(11, "bold"),
            text_color=C["text"],
            anchor="w",
        )
        self.status_label.grid(row=0, column=0, sticky="w", padx=(18, 12), pady=10)

        self.progress = ctk.CTkProgressBar(
            bar,
            width=180,
            height=7,
            corner_radius=theme.RADIUS_PILL,
            fg_color="#2C2C38",
            progress_color=C["accent"],
            mode="determinate",
        )
        self.progress.grid(row=0, column=1, padx=(0, 14), pady=10)
        self.progress.set(0)

        self.summary_label = ctk.CTkLabel(
            bar,
            text="Освобождено: 0 Б  •  Модулей: 0",
            font=mono_font(11),
            text_color=C["secondary"],
            anchor="w",
        )
        self.summary_label.grid(row=0, column=2, sticky="w", padx=(0, 10), pady=10)

        self.stop_btn = ctk.CTkButton(
            bar,
            text="Стоп",
            width=74,
            height=28,
            corner_radius=8,
            font=font(11, "bold"),
            fg_color=C["card"],
            hover_color=C["err_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["secondary"],
            state="disabled",
            command=self._stop,
        )
        self.stop_btn.grid(row=0, column=3, padx=(0, 16), pady=8)

    def _toggle_log_panel(self) -> None:
        self.log_visible = not self.log_visible
        if self.log_visible:
            self._body.grid_columnconfigure(1, weight=0, minsize=430)
            self._log_panel.grid(row=0, column=1, sticky="nsew", padx=(14, 0))
            label = ">_ Консоль логов: ВКЛ"
            fg = C["accent_soft"]
            border = C["accent"]
            txt = C["text"]
        else:
            self._log_panel.grid_remove()
            self._body.grid_columnconfigure(1, weight=0, minsize=0)
            label = ">_ Консоль логов: ВЫКЛ"
            fg = C["card"]
            border = C["border"]
            txt = C["secondary"]

        self.log_toggle_top_btn.configure(text=label, fg_color=fg, border_color=border, text_color=txt)

    def _select_tab(self, key: str) -> None:
        self._current_tab = key
        for tab_key, frame in self._tab_frames.items():
            if tab_key == key:
                frame.grid()
            else:
                frame.grid_remove()
        for tab_key, btn in self._sidebar_btns.items():
            btn.set_active(tab_key == key)

        title, _icon, subtitle = TAB_META[key]
        self.page_title_label.configure(text=title)
        self.page_subtitle_label.configure(text=subtitle)

        # На Дашборде скрываем карточку точки восстановления для чистоты мониторинга
        if key == TAB_DASHBOARD:
            self._safety_card.grid_remove()
        else:
            self._safety_card.grid(row=1, column=0, sticky="ew", pady=(10, 0))

        self._on_tab_change()

    # ================================================================ TAB 0: Dashboard
    def _build_dashboard_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)

        scroll = ctk.CTkScrollableFrame(
            tab,
            fg_color="transparent",
            corner_radius=0,
            scrollbar_button_color="#3A3A48",
            scrollbar_button_hover_color=C["accent"],
        )
        scroll.grid(row=0, column=0, sticky="nsew")
        scroll.grid_columnconfigure(0, weight=1)
        _debounce_scrollable(scroll)

        # ---- Верхний ряд: 3 крупных CircularGauge (CPU, RAM + Standby, Disk C:) ----
        gauges_row = ctk.CTkFrame(scroll, fg_color="transparent")
        gauges_row.grid(row=0, column=0, sticky="ew", pady=(0, 14))
        for col in range(3):
            gauges_row.grid_columnconfigure(col, weight=1, uniform="dash_top")

        # 1. CPU Gauge
        self.dash_cpu_gauge = theme.CircularGauge(
            gauges_row,
            label="CPU",
            value=0,
            subtext=self._telemetry.cpu_subtitle(),
            size=142,
            ring_width=11,
        )
        self.dash_cpu_gauge.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        # 2. RAM Gauge + кнопка быстрой очистки Standby-памяти
        ram_wrap = ctk.CTkFrame(
            gauges_row,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        ram_wrap.grid(row=0, column=1, sticky="nsew", padx=4)
        ram_wrap.grid_columnconfigure(0, weight=1)

        self.dash_ram_gauge = theme.CircularGauge(
            ram_wrap,
            label="RAM",
            value=0,
            subtext="Оперативная память",
            size=132,
            ring_width=11,
            fg_color=C["card"],
            border_width=0,
            corner_radius=0,
            hover_enabled=False,
        )
        self.dash_ram_gauge.grid(row=0, column=0, sticky="ew", padx=6, pady=(2, 0))

        self.dash_standby_btn = ctk.CTkButton(
            ram_wrap,
            text="Очистить Standby-память",
            height=30,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(11, "bold"),
            fg_color=C["accent_soft"],
            hover_color=C["accent"],
            border_width=1,
            border_color=C["accent"],
            text_color=C["text"],
            command=self._start_standby_clean,
        )
        self.dash_standby_btn.grid(row=1, column=0, sticky="ew", padx=18, pady=(0, 12))
        self._lockable.append(self.dash_standby_btn)

        # 3. Локальный диск с компактным селектором разделов в правом верхнем углу карточки
        disk_wrap = ctk.CTkFrame(
            gauges_row,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        disk_wrap.grid(row=0, column=2, sticky="nsew", padx=(8, 0))
        disk_wrap.grid_columnconfigure(0, weight=1)

        disk_top = ctk.CTkFrame(disk_wrap, fg_color="transparent")
        disk_top.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 0))
        disk_top.grid_columnconfigure(0, weight=1)

        self.dash_disk_selector: Any
        if len(self._dash_disks) <= 4:
            self.dash_disk_selector = ctk.CTkSegmentedButton(
                disk_top,
                values=list(self._dash_disks),
                command=self._on_dash_disk_change,
                height=24,
                corner_radius=8,
                font=mono_font(10, "bold"),
                fg_color=C["surface_alt"],
                unselected_color=C["surface_alt"],
                unselected_hover_color=C["card_hover"],
                selected_color=C["accent"],
                selected_hover_color=C["accent_hover"],
                text_color=C["text"],
            )
            self.dash_disk_selector.set(self._selected_dash_disk)
            self.dash_disk_selector.grid(row=0, column=1, sticky="e")
        else:
            self.dash_disk_selector = ctk.CTkOptionMenu(
                disk_top,
                values=list(self._dash_disks),
                command=self._on_dash_disk_change,
                height=24,
                width=78,
                corner_radius=8,
                font=mono_font(10, "bold"),
                fg_color=C["surface_alt"],
                button_color=C["accent"],
                button_hover_color=C["accent_hover"],
                dropdown_fg_color=C["card"],
                dropdown_hover_color=C["card_hover"],
                text_color=C["text"],
            )
            self.dash_disk_selector.set(self._selected_dash_disk)
            self.dash_disk_selector.grid(row=0, column=1, sticky="e")

        self.dash_disk_gauge = theme.CircularGauge(
            disk_wrap,
            label=f"DISK {self._selected_dash_disk}",
            value=0,
            subtext="Локальный том",
            size=132,
            ring_width=11,
            fg_color=C["card"],
            border_width=0,
            corner_radius=0,
            hover_enabled=False,
        )
        self.dash_disk_gauge.grid(row=1, column=0, sticky="ew", padx=6, pady=(0, 6))

        # ---- Средний ряд: 3 карточки быстрого состояния ----
        mid_row = ctk.CTkFrame(scroll, fg_color="transparent")
        mid_row.grid(row=1, column=0, sticky="ew", pady=(0, 14))
        for col in range(3):
            mid_row.grid_columnconfigure(col, weight=1, uniform="dash_mid")

        # Карточка 1: Статус оптимизации и селектор профиля
        opt_card = ctk.CTkFrame(
            mid_row,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        opt_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        opt_card.grid_columnconfigure(0, weight=1)

        opt_head = ctk.CTkFrame(opt_card, fg_color="transparent")
        opt_head.grid(row=0, column=0, sticky="ew", padx=14, pady=(14, 6))
        opt_head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            opt_head,
            text="⚡ Статус оптимизации",
            font=font(12, "bold"),
            text_color=C["secondary"],
            anchor="w",
        ).grid(row=0, column=0, sticky="w")

        self.dash_opt_profile_menu = theme.PresetDropdown(
            opt_head,
            values=[PRESET_LIGHT, PRESET_BALANCED, PRESET_MAX, PRESET_EXTREME],
            initial=PRESET_BALANCED,
            colors=PRESET_COLORS,
            command=self._on_dash_profile_change,
            width=152,
            height=26,
            font_size=10,
        )
        self.dash_opt_profile_menu.grid(row=0, column=1, sticky="e")
        self._lockable.append(self.dash_opt_profile_menu)

        self.dash_opt_val = ctk.CTkLabel(
            opt_card,
            text=f"{len(self._tweak_selected)} / {len(PERF_TWEAKS)}",
            font=mono_font(22, "bold"),
            text_color=C["text"],
            anchor="w",
        )
        self.dash_opt_val.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 2))

        self.dash_opt_sub = ctk.CTkLabel(
            opt_card,
            text="Выбрано твиков • статус не проверен",
            font=font(11),
            text_color=C["dim"],
            anchor="w",
        )
        self.dash_opt_sub.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 8))

        # Встроенный прогресс-бар оптимизации внутри карточки (скрыт в покое)
        self.dash_opt_progress_wrap = ctk.CTkFrame(opt_card, fg_color="transparent")
        self.dash_opt_progress_wrap.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 8))
        self.dash_opt_progress_wrap.grid_columnconfigure(0, weight=1)

        self.dash_opt_progress_label = ctk.CTkLabel(
            self.dash_opt_progress_wrap,
            text="Применение: 0/0…",
            font=mono_font(10, "bold"),
            text_color=C["tech"],
            anchor="w",
        )
        self.dash_opt_progress_label.grid(row=0, column=0, sticky="ew", pady=(0, 3))

        self.dash_opt_progress_bar = ctk.CTkProgressBar(
            self.dash_opt_progress_wrap,
            height=6,
            corner_radius=theme.RADIUS_PILL,
            fg_color="#2C2C38",
            progress_color=C["accent"],
            mode="determinate",
        )
        self.dash_opt_progress_bar.set(0.0)
        self.dash_opt_progress_bar.grid(row=1, column=0, sticky="ew")
        self.dash_opt_progress_wrap.grid_remove()

        opt_btns = ctk.CTkFrame(opt_card, fg_color="transparent")
        opt_btns.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 14))
        opt_btns.grid_columnconfigure(0, weight=3)
        opt_btns.grid_columnconfigure(1, weight=2)

        self.dash_opt_run_btn = ctk.CTkButton(
            opt_btns,
            text="Оптимизировать",
            height=30,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(11, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            text_color="#FFFFFF",
            command=self._on_dash_optimize_click,
        )
        self.dash_opt_run_btn.grid(row=0, column=0, sticky="ew", padx=(0, 6))

        self.dash_open_opt_btn = ctk.CTkButton(
            opt_btns,
            text="Настроить →",
            height=30,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(11, "bold"),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=lambda: self._select_tab(TAB_DEEP),
        )
        self.dash_open_opt_btn.grid(row=0, column=1, sticky="ew")
        self._lockable.append(self.dash_opt_run_btn)

        # Карточка 2: Найдено мусора + Быстрое сканирование
        junk_card = ctk.CTkFrame(
            mid_row,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        junk_card.grid(row=0, column=1, sticky="nsew", padx=4)
        junk_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            junk_card,
            text="✦ Найдено мусора",
            font=font(12, "bold"),
            text_color=C["secondary"],
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(14, 6))

        self.dash_junk_val = ctk.CTkLabel(
            junk_card,
            text="Не сканировалось",
            font=mono_font(20, "bold"),
            text_color=C["text"],
            anchor="w",
        )
        self.dash_junk_val.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 2))

        self.dash_junk_sub = ctk.CTkLabel(
            junk_card,
            text="Временные файлы, кэш и корзина",
            font=font(11),
            text_color=C["dim"],
            anchor="w",
        )
        self.dash_junk_sub.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 10))

        junk_btns = ctk.CTkFrame(junk_card, fg_color="transparent")
        junk_btns.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 14))
        junk_btns.grid_columnconfigure(0, weight=1)
        junk_btns.grid_columnconfigure(1, weight=1)

        self.dash_scan_btn = ctk.CTkButton(
            junk_btns,
            text="Быстрое сканирование",
            height=30,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(11, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            text_color="#FFFFFF",
            command=lambda: self._start_analysis("standard"),
        )
        self.dash_scan_btn.grid(row=0, column=0, columnspan=2, sticky="ew")

        self.dash_clean_btn = ctk.CTkButton(
            junk_btns,
            text="Очистить",
            height=30,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(11, "bold"),
            fg_color=theme.SUCCESS,
            hover_color="#24B448",
            text_color="#0B1F11",
            command=lambda: self._start_execute("standard"),
        )
        self.dash_clean_btn.grid(row=0, column=1, sticky="ew", padx=(6, 0))
        self.dash_clean_btn.grid_remove()
        self._lockable += [self.dash_scan_btn, self.dash_clean_btn]

        # Карточка 3: Активных элементов автозагрузки (StatCard)
        self.dash_startup_card = theme.StatCard(
            mid_row,
            title="Автозагрузка",
            value="—",
            subtitle="Загрузка списка…",
            icon="⚙",
            accent=theme.SUCCESS,
            mode="progress",
            progress=0.0,
        )
        self.dash_startup_card.grid(row=0, column=2, sticky="nsew", padx=(8, 0))
        self.dash_startup_btn = ctk.CTkButton(
            self.dash_startup_card,
            text="Управлять автозагрузкой →",
            height=30,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(11, "bold"),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=lambda: self._select_tab(TAB_STARTUP),
        )
        self.dash_startup_btn.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 12))

        # ---- Нижний ряд: живой график 60с + быстрая панель оптимизации ----
        bot_row = ctk.CTkFrame(scroll, fg_color="transparent")
        bot_row.grid(row=2, column=0, sticky="ew")
        bot_row.grid_columnconfigure(0, weight=7)
        bot_row.grid_columnconfigure(1, weight=4)

        self.dash_history_chart = LiveHistoryChart(bot_row, max_points=60)
        self.dash_history_chart.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        quick_card = ctk.CTkFrame(
            bot_row,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        quick_card.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        quick_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            quick_card,
            text="Быстрая оптимизация",
            font=font(13, "bold"),
            text_color=C["text"],
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=16, pady=(14, 4))

        ctk.CTkLabel(
            quick_card,
            text="Выберите готовый профиль твиков Windows:",
            font=font(11),
            text_color=C["secondary"],
            anchor="w",
        ).grid(row=1, column=0, sticky="w", padx=16, pady=(0, 10))

        self.dash_profile_menu = theme.PresetDropdown(
            quick_card,
            values=[PRESET_LIGHT, PRESET_BALANCED, PRESET_MAX, PRESET_EXTREME],
            initial=PRESET_BALANCED,
            colors=PRESET_COLORS,
            command=self._on_dash_profile_change,
            width=220,
            height=34,
            font_size=12,
        )
        self.dash_profile_menu.grid(row=2, column=0, sticky="ew", padx=16, pady=(0, 8))
        self._lockable.append(self.dash_profile_menu)

        self.dash_profile_desc = ctk.CTkLabel(
            quick_card,
            text=PRESET_DESCRIPTIONS.get(PRESET_BALANCED, ""),
            font=font(11),
            text_color=C["dim"],
            anchor="w",
            justify="left",
            wraplength=290,
        )
        self.dash_profile_desc.grid(row=3, column=0, sticky="ew", padx=16, pady=(0, 12))

        self.dash_optimize_btn = ctk.CTkButton(
            quick_card,
            text="⚡ Оптимизировать",
            height=40,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(13, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            text_color="#FFFFFF",
            command=self._on_dash_optimize_click,
        )
        self.dash_optimize_btn.grid(row=4, column=0, sticky="ew", padx=16, pady=(0, 14))
        self._lockable.append(self.dash_optimize_btn)

    def _on_dash_optimize_click(self) -> None:
        """Запуск оптимизации с Дашборда с обязательным macOS-предупреждением для тяжёлых профилей/твиков."""
        preset = self.tweak_preset_var.get()
        has_heavy = any(
            t.level in ("aggressive", "extreme")
            for t in PERF_TWEAKS
            if t.id in self._tweak_selected
        )
        if preset in (PRESET_MAX, PRESET_EXTREME) or has_heavy:
            self._show_heavy_preset_modal(preset)
            return
        self._start_tweak_apply(skip_confirm=False, from_dashboard=True)

    def _show_heavy_preset_modal(self, preset: str) -> None:
        """Кастомное модальное окно в стиле macOS с предупреждением о серьёзных системных изменениях."""
        dlg = ctk.CTkToplevel(self)
        dlg.title(f"Предупреждение: профиль «{preset}»")
        dlg.configure(fg_color=C["card"])
        dlg.resizable(False, False)
        dlg.transient(self)
        dlg.grab_set()
        _apply_windows_frame(dlg)

        width, height = 520, 328
        self.update_idletasks()
        px = self.winfo_rootx() + max(20, (self.winfo_width() - width) // 2)
        py = self.winfo_rooty() + max(20, (self.winfo_height() - height) // 2)
        dlg.geometry(f"{width}x{height}+{px}+{py}")

        shell = ctk.CTkFrame(
            dlg,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        shell.pack(fill="both", expand=True, padx=10, pady=10)
        shell.grid_columnconfigure(0, weight=1)

        accent_col = theme.EXTREME if preset == PRESET_EXTREME else theme.WARNING
        dry_suffix = " • Dry-Run" if self.dry_var.get() else ""
        ctk.CTkLabel(
            shell,
            text=f"⚠ Профиль «{preset}» ({len(self._tweak_selected)} твиков){dry_suffix}",
            font=font(16, "bold"),
            text_color=accent_col,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=20, pady=(18, 8))

        body_text = (
            "Выбранный набор включает агрессивные/экстремальные системные изменения Windows:\n"
            "• Отключение изоляции ядра (VBS / HVCI) и аппаратных митигаций Spectre/Meltdown\n"
            "• Отключение энергосбережения GPU, PCIe, USB и сетевых адаптеров (NIC)\n"
            "• Глубокая настройка планировщика, служб Windows и параметров реестра\n\n"
            "Перед применением будет создана точка восстановления системы и сохранён "
            "бэкап optimization_backup.json для полного отката."
        )
        ctk.CTkLabel(
            shell,
            text=body_text,
            font=font(12),
            text_color=C["text"],
            justify="left",
            anchor="w",
            wraplength=460,
        ).grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 16))

        btn_row = ctk.CTkFrame(shell, fg_color="transparent")
        btn_row.grid(row=2, column=0, sticky="ew", padx=20, pady=(4, 18))
        btn_row.grid_columnconfigure(0, weight=1)
        btn_row.grid_columnconfigure(1, weight=1)

        def on_review() -> None:
            dlg.destroy()
            self._select_tab(TAB_DEEP)
            if preset in TWEAK_PRESETS:
                self.tweak_preset_var.set(preset)
                self._on_tweak_preset_change(preset)
            else:
                self._render_tweaks_tree()
                self._update_tweak_summary()

        def on_apply_now() -> None:
            dlg.destroy()
            self._start_tweak_apply(skip_confirm=True, from_dashboard=True)

        ctk.CTkButton(
            btn_row,
            text="Ознакомиться со списком",
            height=38,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12, "bold"),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=on_review,
        ).grid(row=0, column=0, sticky="ew", padx=(0, 8))

        ctk.CTkButton(
            btn_row,
            text="Применить сразу",
            height=38,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12, "bold"),
            fg_color=accent_col,
            hover_color=C["err_hover"],
            text_color="#FFFFFF",
            command=on_apply_now,
        ).grid(row=0, column=1, sticky="ew", padx=(8, 0))

    def _on_dash_disk_change(self, drive: str) -> None:
        self._selected_dash_disk = drive
        self._refresh_dash_disk(animate=True)

    def _refresh_dash_disk(self, animate: bool = True) -> None:
        disk = self._telemetry.sample_disk(self._selected_dash_disk)
        self.dash_disk_gauge.set_label(f"DISK {disk['drive']}")
        if disk["pct"] is not None:
            self.dash_disk_gauge.set_value(
                disk["pct"],
                subtext=f"Свободно {format_size(disk['free'])} / {format_size(disk['total'])}",
                animate=animate,
            )
        else:
            self.dash_disk_gauge.set_value(None, subtext="Диск недоступен", animate=False)

    def _on_dash_profile_change(self, value: str) -> None:
        if self._busy:
            return
        self.tweak_preset_var.set(value)
        self._on_tweak_preset_change(value)

    def _update_dashboard_cards(self) -> None:
        preset = self.tweak_preset_var.get()
        if preset in (PRESET_LIGHT, PRESET_BALANCED, PRESET_MAX, PRESET_EXTREME):
            self.dash_opt_profile_menu.set(preset)
            self.dash_profile_menu.set(preset)
        else:
            self.dash_opt_profile_menu.set(preset)
        self.dash_profile_desc.configure(text=PRESET_DESCRIPTIONS.get(preset, ""))

        applied_n = sum(1 for s in self._tweak_statuses.values() if s == "applied")
        known_n = sum(1 for s in self._tweak_statuses.values() if s != "unknown")
        self.dash_opt_val.configure(text=f"{len(self._tweak_selected)} / {len(PERF_TWEAKS)}")
        if known_n:
            self.dash_opt_sub.configure(text=f"Активно в системе: {applied_n} из {len(PERF_TWEAKS)}")
        else:
            self.dash_opt_sub.configure(text=f"Выбрано в профиле • всего {len(PERF_TWEAKS)} твиков")

        if self._last_junk_bytes is not None:
            has_junk = self._last_junk_bytes > 0
            self.dash_junk_val.configure(
                text=format_size(self._last_junk_bytes),
                text_color=C["warn"] if self._last_junk_bytes > 512 * 1024 * 1024 else C["ok"],
            )
            if has_junk:
                self.dash_junk_sub.configure(text="Готово к очистке прямо сейчас")
                dry = bool(self.dry_var.get())
                clean_lbl = (
                    f"Симулировать ({format_size(self._last_junk_bytes)})"
                    if dry
                    else f"Очистить ({format_size(self._last_junk_bytes)})"
                )
                self.dash_scan_btn.configure(
                    text="Сканировать",
                    fg_color=C["surface_alt"],
                    hover_color=C["card_hover"],
                    border_width=1,
                    border_color=C["border"],
                    text_color=C["text"],
                )
                self.dash_scan_btn.grid(row=0, column=0, columnspan=1, sticky="ew")
                self.dash_clean_btn.configure(text=clean_lbl)
                self.dash_clean_btn.grid(row=0, column=1, sticky="ew", padx=(6, 0))
            else:
                self.dash_junk_sub.configure(text="Система чиста — временный мусор не найден")
                self.dash_clean_btn.grid_remove()
                self.dash_scan_btn.configure(
                    text="Быстрое сканирование",
                    fg_color=C["accent"],
                    hover_color=C["accent_hover"],
                    border_width=0,
                    text_color="#FFFFFF",
                )
                self.dash_scan_btn.grid(row=0, column=0, columnspan=2, sticky="ew")

        total_st = len(self._startup_items)
        enabled_st = sum(1 for i in self._startup_items if i.enabled)
        high_st = sum(1 for i in self._startup_items if i.enabled and i.impact == "Высокое")
        ratio = (enabled_st / total_st) if total_st > 0 else 0.0
        st_color = C["err"] if high_st >= 3 else (C["warn"] if high_st > 0 else C["ok"])
        self.dash_startup_card.set_value(
            f"{enabled_st} из {total_st}",
            subtitle=f"Высокое влияние: {high_st}" if total_st else "Элементы автозагрузки не найдены",
            progress=ratio,
            accent=st_color,
        )
        if TAB_STARTUP in self._sidebar_btns:
            self._sidebar_btns[TAB_STARTUP].set_badge(str(enabled_st) if total_st else None)

    def _start_standby_clean(self) -> None:
        dry = bool(self.dry_var.get())
        if not dry and not self.admin:
            messagebox.showerror(
                __app_name__,
                "Для очистки Standby-памяти нужны права администратора.\n"
                "Перезапустите программу от имени администратора или включите симуляцию.",
            )
            return

        before = self._telemetry.sample()
        self._set_busy(True, "Симуляция очистки RAM…" if dry else "Очистка Standby-памяти…")
        self._set_progress(None, None)

        def worker() -> None:
            ok, msg = _purge_standby_memory(dry_run=dry)
            after = self._telemetry.sample()
            delta_txt = ""
            if ok and not dry and before["ram_avail_gb"] is not None and after["ram_avail_gb"] is not None:
                diff_mb = (after["ram_avail_gb"] - before["ram_avail_gb"]) * 1024.0
                if diff_mb > 1.0:
                    delta_txt = f" (освобождено ~{diff_mb:.0f} МБ)"
            full_msg = f"{msg}{delta_txt}"
            self.bus.log(full_msg, Level.OK if ok else Level.WARN)
            self.bus.queue.put(("standby_done", {"ok": ok, "message": full_msg}))

        threading.Thread(target=worker, daemon=True).start()

    # ================================================================ Helper bars & lists
    def _action_bar(self, parent: Any, row: int) -> ctk.CTkFrame:
        bar = ctk.CTkFrame(
            parent,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        bar.grid(row=row, column=0, sticky="ew", pady=(10, 0))
        bar.grid_columnconfigure(1, weight=1)
        return bar

    def _module_list(self, parent: Any, group: str, accent: str, hover: str, row: int) -> None:
        scroll = ctk.CTkScrollableFrame(
            parent,
            fg_color="transparent",
            corner_radius=0,
            scrollbar_button_color="#3A3A48",
            scrollbar_button_hover_color=C["accent"],
        )
        scroll.grid(row=row, column=0, sticky="nsew")
        scroll.grid_columnconfigure(0, weight=1)
        _debounce_scrollable(scroll)
        for module in (m for m in self.modules if m.group == group and m.key != "disk_cleaner"):
            card = ModuleRow(scroll, module, accent, hover)
            card.grid(sticky="ew", pady=5, padx=2)
            self.rows[module.key] = card

    # ================================================================ TAB 1: Очистка
    def _build_standard_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)
        self._module_list(tab, "standard", C["accent"], C["accent_hover"], 0)

        opt_card = ctk.CTkFrame(
            tab,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        opt_card.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self.temp_age_var = tk.BooleanVar(value=True)
        cb = ctk.CTkCheckBox(
            opt_card,
            variable=self.temp_age_var,
            font=font(12),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["border"],
            corner_radius=6,
            text_color=C["secondary"],
            text="Не трогать файлы TEMP моложе 24 ч (защита идущих установок)",
        )
        cb.grid(row=0, column=0, sticky="w", padx=16, pady=10)
        self._lockable.append(cb)

        bar = self._action_bar(tab, 2)
        self.std_total = ctk.CTkLabel(bar, text="Найдено: —", font=mono_font(12, "bold"), text_color=C["tech"])
        self.std_total.grid(row=0, column=0, sticky="w", padx=16, pady=12)
        b1 = ctk.CTkButton(
            bar,
            text="Анализ",
            width=130,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(13, "bold"),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=lambda: self._start_analysis("standard"),
        )
        b1.grid(row=0, column=2, padx=(6, 8), pady=10)
        self.std_run_btn = ctk.CTkButton(
            bar,
            text="Очистить",
            width=180,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(13, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            command=lambda: self._start_execute("standard"),
        )
        self.std_run_btn.grid(row=0, column=3, padx=(0, 14), pady=10)
        self._lockable += [b1, self.std_run_btn]

    # ================================================================ TAB 2: Оптимизация
    def _build_deep_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(
            tab,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        header.grid_columnconfigure(0, weight=1)

        self.tweak_preset_var = tk.StringVar(value=PRESET_BALANCED)
        self.tweak_preset_seg = ctk.CTkSegmentedButton(
            header,
            values=list(PRESET_NAMES),
            variable=self.tweak_preset_var,
            command=self._on_tweak_preset_change,
            font=font(12, "bold"),
            corner_radius=theme.RADIUS_BUTTON,
            fg_color=C["surface_alt"],
            unselected_color=C["surface_alt"],
            unselected_hover_color=C["card_hover"],
            selected_color=C["accent"],
            selected_hover_color=C["accent_hover"],
            text_color=C["text"],
        )
        self.tweak_preset_seg.grid(row=0, column=0, sticky="w", padx=14, pady=(12, 4))
        self._lockable.append(self.tweak_preset_seg)

        self.deep_mode_btn = ctk.CTkButton(
            header,
            text="DISM / Кэш →",
            width=130,
            height=32,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(11, "bold"),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["tech"],
            command=self._toggle_deep_view,
        )
        self.deep_mode_btn.grid(row=0, column=1, sticky="e", padx=14, pady=(12, 4))
        self._lockable.append(self.deep_mode_btn)

        self.tweak_summary_label = ctk.CTkLabel(
            header,
            text="",
            font=font(11),
            text_color=C["secondary"],
            anchor="w",
            justify="left",
            wraplength=860,
        )
        self.tweak_summary_label.grid(row=1, column=0, columnspan=2, sticky="w", padx=16, pady=(2, 12))

        # ---- Панель 1: Центр оптимизации быстродействия (34 твика) ----
        self._tweaks_panel = ctk.CTkFrame(tab, fg_color="transparent")
        self._tweaks_panel.grid(row=1, column=0, sticky="nsew")
        self._tweaks_panel.grid_columnconfigure(0, weight=1)
        self._tweaks_panel.grid_rowconfigure(0, weight=1)

        tree_card = ctk.CTkFrame(
            self._tweaks_panel,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        tree_card.grid(row=0, column=0, sticky="nsew")
        tree_card.grid_columnconfigure(0, weight=1)
        tree_card.grid_rowconfigure(0, weight=1)

        tree_wrap = tk.Frame(tree_card, bg=C["card"], highlightthickness=0, bd=0)
        tree_wrap.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)
        tree_wrap.grid_columnconfigure(0, weight=1)
        tree_wrap.grid_rowconfigure(0, weight=1)

        self.tweaks_tree = ttk.Treeview(
            tree_wrap,
            columns=("check", "title", "info", "level", "status"),
            show="headings",
            selectmode="browse",
            style="Dark.Treeview",
        )
        self.tweaks_tree.heading("check", text="Вкл", anchor="center")
        self.tweaks_tree.heading("title", text="Параметр оптимизации", anchor="w")
        self.tweaks_tree.heading("info", text="ⓘ", anchor="center")
        self.tweaks_tree.heading("level", text="Уровень", anchor="center")
        self.tweaks_tree.heading("status", text="Статус", anchor="center")
        self.tweaks_tree.column("check", width=50, minwidth=46, anchor="center", stretch=False)
        self.tweaks_tree.column("title", width=410, minwidth=200, anchor="w", stretch=True)
        self.tweaks_tree.column("info", width=36, minwidth=34, anchor="center", stretch=False)
        self.tweaks_tree.column("level", width=124, minwidth=95, anchor="center", stretch=False)
        self.tweaks_tree.column("status", width=136, minwidth=100, anchor="center", stretch=False)

        self.tweaks_tree.tag_configure(
            "category", background=C["sidebar"], foreground=C["tech"], font=(FONT_FAMILY, 10, "bold")
        )
        self.tweaks_tree.tag_configure("safe", foreground=theme.SUCCESS)
        self.tweaks_tree.tag_configure("moderate", foreground=theme.WARNING)
        self.tweaks_tree.tag_configure("aggressive", foreground=theme.DANGER)
        self.tweaks_tree.tag_configure("extreme", foreground=theme.EXTREME)

        self.tweaks_tree.bind("<<TreeviewSelect>>", self._on_tweak_select)
        self.tweaks_tree.bind("<ButtonRelease-1>", self._on_tweak_click)
        self.tweaks_tree.bind("<Double-Button-1>", self._on_tweak_double_click)
        self.tweaks_tree.bind("<space>", self._on_tweak_space_key)
        self.tweaks_tree.bind("<Motion>", self._on_tweak_motion)
        self.tweaks_tree.bind("<Leave>", self._on_tweak_leave)
        self.tweaks_tree.bind("<MouseWheel>", self._on_tweak_leave)

        tweaks_vsb = ttk.Scrollbar(
            tree_wrap, orient="vertical", command=self.tweaks_tree.yview, style="Dark.Vertical.TScrollbar"
        )
        self.tweaks_tree.configure(yscrollcommand=tweaks_vsb.set)
        self.tweaks_tree.grid(row=0, column=0, sticky="nsew")
        tweaks_vsb.grid(row=0, column=1, sticky="ns")

        # Карточка подробного описания выбранного твика
        detail = ctk.CTkFrame(
            self._tweaks_panel,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        detail.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        detail.grid_columnconfigure(0, weight=1)

        detail_head = ctk.CTkFrame(detail, fg_color="transparent")
        detail_head.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 3))
        detail_head.grid_columnconfigure(0, weight=1)

        self.tweak_detail_title = ctk.CTkLabel(
            detail_head, text="", font=font(13, "bold"), text_color=C["text"], anchor="w"
        )
        self.tweak_detail_title.grid(row=0, column=0, sticky="w")

        self.tweak_detail_meta = ctk.CTkLabel(
            detail_head, text="", font=mono_font(11, "bold"), text_color=C["secondary"], anchor="e"
        )
        self.tweak_detail_meta.grid(row=0, column=1, sticky="e", padx=(10, 0))

        self.tweak_detail_desc = ctk.CTkLabel(
            detail,
            text="",
            font=font(11),
            text_color=C["secondary"],
            anchor="w",
            justify="left",
            wraplength=840,
        )
        self.tweak_detail_desc.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 12))

        tweak_bar = self._action_bar(self._tweaks_panel, 2)

        self.tweak_analyze_btn = ctk.CTkButton(
            tweak_bar,
            text="Анализ статуса",
            width=160,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12, "bold"),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=self._start_tweak_analysis,
        )
        self.tweak_analyze_btn.grid(row=0, column=0, sticky="w", padx=14, pady=10)

        self.tweak_restore_btn = ctk.CTkButton(
            tweak_bar,
            text="Откатить изменения",
            width=170,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12, "bold"),
            fg_color="#2B161A",
            hover_color="#3E1D23",
            border_width=1,
            border_color=C["err"],
            text_color="#FCA5A5",
            command=self._start_tweak_restore,
        )
        self.tweak_restore_btn.grid(row=0, column=2, padx=(6, 8), pady=10)

        self.deep_run_btn = ctk.CTkButton(
            tweak_bar,
            text="Применить оптимизацию",
            width=220,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            command=self._start_tweak_apply,
        )
        self.deep_run_btn.grid(row=0, column=3, padx=(0, 14), pady=10)
        self._lockable += [self.tweak_analyze_btn, self.tweak_restore_btn, self.deep_run_btn]

        # ---- Панель 2: Классическое обслуживание (DISM, логи, кэш шейдеров, CompactOS, телеметрия) ----
        self._maint_panel = ctk.CTkFrame(tab, fg_color="transparent")
        self._maint_panel.grid_columnconfigure(0, weight=1)
        self._maint_panel.grid_rowconfigure(1, weight=1)

        warn = ctk.CTkFrame(
            self._maint_panel,
            fg_color="#2B2214",
            border_width=1,
            border_color=C["warn"],
            corner_radius=theme.RADIUS_CARD,
        )
        warn.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ctk.CTkLabel(
            warn,
            font=font(12),
            text_color="#FDE68A",
            justify="left",
            anchor="w",
            wraplength=840,
            text=(
                "⚠ Глубокое обслуживание может занять от 5 до 60+ минут (DISM и CompactOS особенно долгие). "
                "Не выключайте и не перезагружайте компьютер до завершения. "
                "Точка восстановления создаётся обязательно."
            ),
        ).grid(row=0, column=0, sticky="w", padx=16, pady=12)

        self._module_list(self._maint_panel, "deep", C["accent"], C["accent_hover"], 1)

        bar = self._action_bar(self._maint_panel, 2)
        self.deep_total = ctk.CTkLabel(bar, text="Найдено: —", font=mono_font(12, "bold"), text_color=C["tech"])
        self.deep_total.grid(row=0, column=0, sticky="w", padx=16, pady=12)
        b1 = ctk.CTkButton(
            bar,
            text="Анализ",
            width=130,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(13, "bold"),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=lambda: self._start_analysis("deep"),
        )
        b1.grid(row=0, column=2, padx=(6, 8), pady=10)
        self._maint_run_btn = ctk.CTkButton(
            bar,
            text="Запустить обслуживание",
            width=220,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(13, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            command=lambda: self._start_execute("deep"),
        )
        self._maint_run_btn.grid(row=0, column=3, padx=(0, 14), pady=10)
        self._lockable += [b1, self._maint_run_btn]

        self._render_tweaks_tree()
        self._update_tweak_summary()
        self._update_tweak_detail(self._tweak_active_id)

    # ================================================================ TAB 3: Диски
    def _build_disk_clean_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)

        scroll = ctk.CTkScrollableFrame(
            tab,
            fg_color="transparent",
            corner_radius=0,
            scrollbar_button_color="#3A3A48",
            scrollbar_button_hover_color=C["accent"],
        )
        scroll.grid(row=0, column=0, sticky="nsew")
        scroll.grid_columnconfigure(0, weight=1)
        _debounce_scrollable(scroll)

        drives_frame = ctk.CTkFrame(
            scroll,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        drives_frame.grid(row=0, column=0, sticky="ew", pady=(0, 12), padx=2)
        drives_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(drives_frame, text="Выбор логических дисков", font=font(13, "bold"), text_color=C["text"]).grid(
            row=0, column=0, sticky="w", padx=16, pady=(14, 8)
        )

        self.drive_vars: dict[str, tk.BooleanVar] = {}
        try:
            disks = get_logical_disks()
        except Exception:
            disks = []

        if not disks:
            ctk.CTkLabel(drives_frame, text="Диски не найдены.", font=font(12), text_color=C["secondary"]).grid(
                row=1, column=0, sticky="w", padx=16, pady=(0, 12)
            )
        else:
            for idx, disk in enumerate(disks):
                d_frame = ctk.CTkFrame(drives_frame, fg_color="transparent")
                d_frame.grid(
                    row=idx + 1,
                    column=0,
                    sticky="ew",
                    padx=16,
                    pady=(4, 12 if idx == len(disks) - 1 else 4),
                )
                d_frame.grid_columnconfigure(1, weight=1)

                var = tk.BooleanVar(value=disk.letter.upper().startswith("C"))
                self.drive_vars[disk.letter] = var

                cb = ctk.CTkCheckBox(
                    d_frame,
                    text=f"Диск {disk.letter} ({disk.label})" if disk.label else f"Диск {disk.letter}",
                    variable=var,
                    font=font(12, "bold"),
                    fg_color=C["accent"],
                    hover_color=C["accent_hover"],
                    border_color=C["border"],
                    corner_radius=6,
                    text_color=C["text"],
                )
                cb.grid(row=0, column=0, sticky="w")
                self._lockable.append(cb)

                used = disk.total - disk.free
                pct = (used / disk.total) if disk.total > 0 else 0
                space_text = f"Свободно: {format_size(disk.free)} из {format_size(disk.total)} ({pct * 100:.1f}%)"
                ctk.CTkLabel(d_frame, text=space_text, font=mono_font(11), text_color=C["secondary"]).grid(
                    row=0, column=1, sticky="e", padx=8
                )

        cat_frame = ctk.CTkFrame(
            scroll,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        cat_frame.grid(row=1, column=0, sticky="ew", pady=(0, 12), padx=2)
        cat_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            cat_frame, text="Категории файлов для очистки", font=font(13, "bold"), text_color=C["text"]
        ).grid(row=0, column=0, sticky="w", padx=16, pady=(14, 8))

        self.clean_temp_var = tk.BooleanVar(value=True)
        self.clean_cache_var = tk.BooleanVar(value=True)
        self.clean_logs_var = tk.BooleanVar(value=True)
        self.clean_empty_folders_var = tk.BooleanVar(value=True)
        self.clean_large_files_var = tk.BooleanVar(value=False)

        cat_items = [
            (self.clean_temp_var, "Временные файлы (.tmp, .temp, .bak, .old, папки Temp)"),
            (self.clean_cache_var, "Кэш (папки Cache, Caches, GPUCache, ShaderCache)"),
            (self.clean_logs_var, "Логи и дампы (.log, .etl, .dmp, папки Logs)"),
            (self.clean_empty_folders_var, "Удалять пустые папки после очистки"),
            (self.clean_large_files_var, "Крупные старые файлы"),
        ]
        for row_idx, (var, title) in enumerate(cat_items, start=1):
            cb = ctk.CTkCheckBox(
                cat_frame,
                text=title,
                variable=var,
                font=font(12),
                fg_color=C["accent"],
                hover_color=C["accent_hover"],
                border_color=C["border"],
                corner_radius=6,
                text_color=C["text"],
            )
            cb.grid(row=row_idx, column=0, sticky="w", padx=16, pady=4)
            self._lockable.append(cb)

        large_sub = ctk.CTkFrame(cat_frame, fg_color="transparent")
        large_sub.grid(row=6, column=0, sticky="ew", padx=42, pady=(4, 14))

        ctk.CTkLabel(large_sub, text="Мин. размер (МБ):", font=font(11), text_color=C["secondary"]).grid(
            row=0, column=0, sticky="w", padx=(0, 6)
        )
        self.large_size_entry = ctk.CTkEntry(
            large_sub,
            width=84,
            height=30,
            corner_radius=8,
            font=mono_font(12),
            fg_color=C["term_bg"],
            border_color=C["border"],
            text_color=C["text"],
        )
        self.large_size_entry.insert(0, "100")
        self.large_size_entry.grid(row=0, column=1, sticky="w", padx=(0, 18))
        self._lockable.append(self.large_size_entry)

        ctk.CTkLabel(large_sub, text="Мин. возраст (дней):", font=font(11), text_color=C["secondary"]).grid(
            row=0, column=2, sticky="w", padx=(0, 6)
        )
        self.large_age_entry = ctk.CTkEntry(
            large_sub,
            width=84,
            height=30,
            corner_radius=8,
            font=mono_font(12),
            fg_color=C["term_bg"],
            border_color=C["border"],
            text_color=C["text"],
        )
        self.large_age_entry.insert(0, "30")
        self.large_age_entry.grid(row=0, column=3, sticky="w")
        self._lockable.append(self.large_age_entry)

        ex_frame = ctk.CTkFrame(
            scroll,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        ex_frame.grid(row=2, column=0, sticky="ew", pady=(0, 6), padx=2)
        ex_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            ex_frame,
            text="Пользовательские исключения (по путям или маскам, по одной на строку)",
            font=font(12, "bold"),
            text_color=C["text"],
        ).grid(row=0, column=0, sticky="w", padx=16, pady=(14, 6))
        self.excludes_textbox = ctk.CTkTextbox(
            ex_frame,
            height=74,
            font=mono_font(11),
            fg_color=C["term_bg"],
            text_color=C["text"],
            corner_radius=theme.RADIUS_BUTTON,
            border_width=1,
            border_color=C["border"],
        )
        self.excludes_textbox.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 14))
        self._lockable.append(self.excludes_textbox)

        bar = self._action_bar(tab, 1)
        self.disk_clean_total = ctk.CTkLabel(bar, text="Найдено: —", font=mono_font(12, "bold"), text_color=C["tech"])
        self.disk_clean_total.grid(row=0, column=0, sticky="w", padx=16, pady=12)

        b1 = ctk.CTkButton(
            bar,
            text="Анализ",
            width=130,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(13, "bold"),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=self._start_disk_clean_analysis,
        )
        b1.grid(row=0, column=2, padx=(6, 8), pady=10)
        self.disk_clean_run_btn = ctk.CTkButton(
            bar,
            text="Очистить",
            width=180,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(13, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            command=self._start_disk_clean_execute,
        )
        self.disk_clean_run_btn.grid(row=0, column=3, padx=(0, 14), pady=10)
        self._lockable += [b1, self.disk_clean_run_btn]

    # ================================================================ TAB 4: Файлы
    def _build_custom_remove_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        top = ctk.CTkFrame(
            tab,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        top.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        top.grid_columnconfigure(4, weight=1)

        btn_files = ctk.CTkButton(
            top,
            text="Добавить файлы…",
            width=142,
            height=34,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            command=self._custom_add_files,
        )
        btn_files.grid(row=0, column=0, padx=(14, 8), pady=10)
        btn_dir = ctk.CTkButton(
            top,
            text="Добавить папку…",
            width=142,
            height=34,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12, "bold"),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=self._custom_add_dir,
        )
        btn_dir.grid(row=0, column=1, padx=(0, 8), pady=10)
        btn_rm = ctk.CTkButton(
            top,
            text="Убрать из списка",
            width=136,
            height=34,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["secondary"],
            command=self._custom_remove_selected,
        )
        btn_rm.grid(row=0, column=2, padx=(0, 8), pady=10)
        btn_clr = ctk.CTkButton(
            top,
            text="Очистить список",
            width=132,
            height=34,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["secondary"],
            command=self._custom_clear_list,
        )
        btn_clr.grid(row=0, column=3, pady=10)
        self._lockable += [btn_files, btn_dir, btn_rm, btn_clr]

        tree_card = ctk.CTkFrame(
            tab,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        tree_card.grid(row=1, column=0, sticky="nsew")
        tree_card.grid_columnconfigure(0, weight=1)
        tree_card.grid_rowconfigure(0, weight=1)

        tree_wrap = tk.Frame(tree_card, bg=C["card"], highlightthickness=0, bd=0)
        tree_wrap.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)
        tree_wrap.grid_columnconfigure(0, weight=1)
        tree_wrap.grid_rowconfigure(0, weight=1)

        self.custom_tree = ttk.Treeview(
            tree_wrap,
            columns=("path", "kind", "size"),
            show="headings",
            selectmode="browse",
            style="Dark.Treeview",
        )
        self.custom_tree.heading("path", text="Путь", anchor="w")
        self.custom_tree.heading("kind", text="Тип / статус", anchor="w")
        self.custom_tree.heading("size", text="Размер", anchor="e")
        self.custom_tree.column("path", width=460, minwidth=200, anchor="w", stretch=True)
        self.custom_tree.column("kind", width=160, minwidth=100, anchor="w", stretch=False)
        self.custom_tree.column("size", width=116, minwidth=85, anchor="e", stretch=False)
        self.custom_tree.tag_configure("blocked", foreground=C["err"])
        self.custom_tree.tag_configure("missing", foreground=C["warn"])
        self.custom_tree.tag_configure("normal", foreground=C["text"])
        self.custom_tree.bind("<<TreeviewSelect>>", self._on_custom_tree_select)

        custom_vsb = ttk.Scrollbar(
            tree_wrap, orient="vertical", command=self.custom_tree.yview, style="Dark.Vertical.TScrollbar"
        )
        self.custom_tree.configure(yscrollcommand=custom_vsb.set)
        self.custom_tree.grid(row=0, column=0, sticky="nsew")
        custom_vsb.grid(row=0, column=1, sticky="ns")

        mode_row = ctk.CTkFrame(
            tab,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        mode_row.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        ctk.CTkLabel(mode_row, text="Способ удаления:", font=font(12, "bold"), text_color=C["secondary"]).grid(
            row=0, column=0, sticky="w", padx=(16, 12), pady=10
        )
        self.custom_mode_var = tk.StringVar(value="В корзину")
        self.custom_mode_seg = ctk.CTkSegmentedButton(
            mode_row,
            values=["В корзину", "Безвозвратно"],
            variable=self.custom_mode_var,
            font=font(12, "bold"),
            corner_radius=theme.RADIUS_BUTTON,
            fg_color=C["surface_alt"],
            unselected_color=C["surface_alt"],
            unselected_hover_color=C["card_hover"],
            selected_color=C["accent"],
            selected_hover_color=C["accent_hover"],
        )
        self.custom_mode_seg.grid(row=0, column=1, sticky="w", pady=8)
        self._lockable.append(self.custom_mode_seg)

        bar = self._action_bar(tab, 3)
        self.custom_total = ctk.CTkLabel(bar, text="Выбрано: 0 (0 Б)", font=mono_font(12, "bold"), text_color=C["tech"])
        self.custom_total.grid(row=0, column=0, sticky="w", padx=16, pady=12)
        self.custom_run_btn = ctk.CTkButton(
            bar,
            text="Удалить выбранное",
            width=200,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(13, "bold"),
            fg_color=C["err"],
            hover_color=C["err_hover"],
            command=self._start_custom_remove,
        )
        self.custom_run_btn.grid(row=0, column=3, padx=(0, 14), pady=10)
        self._lockable.append(self.custom_run_btn)
        self._render_custom_list()

    # ================================================================ TAB 5: Программы
    def _build_uninstaller_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        top = ctk.CTkFrame(
            tab,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        top.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        top.grid_columnconfigure(0, weight=1)

        self.uninst_search_var = tk.StringVar(value="")
        self.uninst_search_var.trace_add("write", lambda *_: self._filter_uninstaller_list())
        search_entry = ctk.CTkEntry(
            top,
            textvariable=self.uninst_search_var,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12),
            fg_color=C["term_bg"],
            border_color=C["border"],
            text_color=C["text"],
            placeholder_text="Поиск по названию или издателю…",
            placeholder_text_color=C["dim"],
        )
        search_entry.grid(row=0, column=0, sticky="ew", padx=(14, 10), pady=10)
        btn_refresh = ctk.CTkButton(
            top,
            text="Обновить список",
            width=150,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12, "bold"),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=self._reload_uninstaller,
        )
        btn_refresh.grid(row=0, column=1, padx=(0, 14), pady=10)
        self._lockable += [search_entry, btn_refresh]

        list_card = ctk.CTkFrame(
            tab,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        list_card.grid(row=1, column=0, sticky="nsew")
        list_card.grid_columnconfigure(0, weight=1)
        list_card.grid_rowconfigure(0, weight=1)

        list_wrap = tk.Frame(list_card, bg=C["card"], highlightthickness=0, bd=0)
        list_wrap.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)
        list_wrap.grid_columnconfigure(0, weight=1)
        list_wrap.grid_rowconfigure(0, weight=1)

        self.uninst_tree = ttk.Treeview(
            list_wrap,
            columns=("name", "publisher", "version", "size"),
            show="headings",
            selectmode="browse",
            style="Dark.Treeview",
        )
        self.uninst_tree.heading("name", text="Название", anchor="w")
        self.uninst_tree.heading("publisher", text="Издатель", anchor="w")
        self.uninst_tree.heading("version", text="Версия", anchor="w")
        self.uninst_tree.heading("size", text="Размер", anchor="e")
        self.uninst_tree.column("name", width=320, minwidth=150, anchor="w", stretch=True)
        self.uninst_tree.column("publisher", width=210, minwidth=110, anchor="w", stretch=True)
        self.uninst_tree.column("version", width=110, minwidth=70, anchor="w", stretch=False)
        self.uninst_tree.column("size", width=100, minwidth=75, anchor="e", stretch=False)
        self.uninst_tree.bind("<<TreeviewSelect>>", self._on_uninst_tree_select)

        uninst_vsb = ttk.Scrollbar(
            list_wrap, orient="vertical", command=self.uninst_tree.yview, style="Dark.Vertical.TScrollbar"
        )
        self.uninst_tree.configure(yscrollcommand=uninst_vsb.set)
        self.uninst_tree.grid(row=0, column=0, sticky="nsew")
        uninst_vsb.grid(row=0, column=1, sticky="ns")

        opt_card = ctk.CTkFrame(
            tab,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        opt_card.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        self.uninst_quiet_var = tk.BooleanVar(value=False)
        quiet_cb = ctk.CTkCheckBox(
            opt_card,
            text="Тихое удаление (если поддерживается)",
            variable=self.uninst_quiet_var,
            font=font(12),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["border"],
            corner_radius=6,
            text_color=C["secondary"],
        )
        quiet_cb.grid(row=0, column=0, sticky="w", padx=16, pady=10)
        self._lockable.append(quiet_cb)

        bar = self._action_bar(tab, 3)
        self.uninst_info = ctk.CTkLabel(bar, text="Загрузка…", font=mono_font(12, "bold"), text_color=C["tech"])
        self.uninst_info.grid(row=0, column=0, sticky="w", padx=16, pady=12)
        self.uninst_run_btn = ctk.CTkButton(
            bar,
            text="Удалить программу",
            width=200,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(13, "bold"),
            fg_color=C["err"],
            hover_color=C["err_hover"],
            command=self._start_uninstall,
        )
        self.uninst_run_btn.grid(row=0, column=3, padx=(0, 14), pady=10)
        self._lockable.append(self.uninst_run_btn)

    # ================================================================ TAB 6: Автозагрузка
    def _build_startup_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        info_card = ctk.CTkFrame(
            tab,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        info_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ctk.CTkLabel(
            info_card,
            font=font(11),
            text_color=C["secondary"],
            justify="left",
            anchor="w",
            wraplength=840,
            text=(
                "Элементы автозагрузки из реестра (HKCU/HKLM ...\\Run). Отключение выполняется так же, как в "
                "Диспетчере задач (StartupApproved) — записи не удаляются и могут быть включены обратно. "
                "«Влияние» — оценка по размеру исполняемого файла."
            ),
        ).grid(row=0, column=0, sticky="w", padx=16, pady=12)

        startup_card = ctk.CTkFrame(
            tab,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        startup_card.grid(row=1, column=0, sticky="nsew")
        startup_card.grid_columnconfigure(0, weight=1)
        startup_card.grid_rowconfigure(0, weight=1)

        startup_wrap = tk.Frame(startup_card, bg=C["card"], highlightthickness=0, bd=0)
        startup_wrap.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)
        startup_wrap.grid_columnconfigure(0, weight=1)
        startup_wrap.grid_rowconfigure(0, weight=1)

        self.startup_tree = ttk.Treeview(
            startup_wrap,
            columns=("enabled", "name", "impact", "size", "location"),
            show="headings",
            selectmode="browse",
            style="Dark.Treeview",
        )
        self.startup_tree.heading("enabled", text="Вкл", anchor="center")
        self.startup_tree.heading("name", text="Имя", anchor="w")
        self.startup_tree.heading("impact", text="Влияние", anchor="w")
        self.startup_tree.heading("size", text="Размер", anchor="e")
        self.startup_tree.heading("location", text="Расположение / команда", anchor="w")
        self.startup_tree.column("enabled", width=50, minwidth=46, anchor="center", stretch=False)
        self.startup_tree.column("name", width=190, minwidth=120, anchor="w", stretch=False)
        self.startup_tree.column("impact", width=116, minwidth=85, anchor="w", stretch=False)
        self.startup_tree.column("size", width=92, minwidth=70, anchor="e", stretch=False)
        self.startup_tree.column("location", width=310, minwidth=140, anchor="w", stretch=True)
        self.startup_tree.tag_configure("Высокое", foreground=C["err"])
        self.startup_tree.tag_configure("Среднее", foreground=C["warn"])
        self.startup_tree.tag_configure("Низкое", foreground=C["ok"])
        self.startup_tree.tag_configure("Файл не найден", foreground=C["skip"])
        self.startup_tree.bind("<ButtonRelease-1>", self._on_startup_tree_click)
        self.startup_tree.bind("<space>", self._on_startup_tree_toggle_key)

        startup_vsb = ttk.Scrollbar(
            startup_wrap, orient="vertical", command=self.startup_tree.yview, style="Dark.Vertical.TScrollbar"
        )
        self.startup_tree.configure(yscrollcommand=startup_vsb.set)
        self.startup_tree.grid(row=0, column=0, sticky="nsew")
        startup_vsb.grid(row=0, column=1, sticky="ns")

        bar = self._action_bar(tab, 2)
        self.startup_info = ctk.CTkLabel(bar, text="", font=mono_font(12, "bold"), text_color=C["tech"])
        self.startup_info.grid(row=0, column=0, sticky="w", padx=16, pady=12)
        b1 = ctk.CTkButton(
            bar,
            text="Обновить",
            width=130,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(13, "bold"),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=self._reload_startup,
        )
        b1.grid(row=0, column=2, padx=(6, 8), pady=10)
        self.startup_apply_btn = ctk.CTkButton(
            bar,
            text="Применить изменения",
            width=200,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(13, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            command=self._apply_startup,
        )
        self.startup_apply_btn.grid(row=0, column=3, padx=(0, 14), pady=10)
        self._lockable += [b1, self.startup_apply_btn]

    # ================================================================ state
    def _intro(self) -> None:
        self.bus.log(
            f"{__app_name__} {APP_VERSION} [macOS Pro Utility UI]. Права администратора: {'да' if self.admin else 'нет'}.",
            Level.HEAD,
        )
        if not IS_WINDOWS:
            self.bus.log("Внимание: программа предназначена для Windows. Системные функции недоступны.", Level.WARN)
        if self.bus.log_file:
            self.bus.log(f"Подробный лог: {self.bus.log_file}", Level.DEBUG)

    def _check_updates_async(self) -> None:
        def worker() -> None:
            info = check_for_updates(APP_VERSION)
            if info:
                self.bus.queue.put(("update_available", info))

        threading.Thread(target=worker, daemon=True).start()

    def _show_update_modal(self) -> None:
        info = self._update_info
        if not info:
            return

        dlg = ctk.CTkToplevel(self)
        dlg.title(f"Обновление {__app_name__} v{info['version']}")
        dlg.configure(fg_color=C["card"])
        dlg.resizable(False, False)
        dlg.transient(self)
        dlg.grab_set()
        _apply_windows_frame(dlg)

        width, height = 500, 360
        self.update_idletasks()
        px = self.winfo_rootx() + max(20, (self.winfo_width() - width) // 2)
        py = self.winfo_rooty() + max(20, (self.winfo_height() - height) // 2)
        dlg.geometry(f"{width}x{height}+{px}+{py}")

        shell = ctk.CTkFrame(
            dlg,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
        )
        shell.pack(fill="both", expand=True, padx=10, pady=10)
        shell.grid_columnconfigure(0, weight=1)
        shell.grid_rowconfigure(2, weight=1)

        ctk.CTkLabel(
            shell,
            text=f"↑ Доступна новая версия v{info['version']}",
            font=font(16, "bold"),
            text_color=theme.SUCCESS,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=20, pady=(18, 2))

        ctk.CTkLabel(
            shell,
            text=f"Текущая версия: v{APP_VERSION}  →  Новая: v{info['version']}",
            font=mono_font(11),
            text_color=C["secondary"],
            anchor="w",
        ).grid(row=1, column=0, sticky="w", padx=20, pady=(0, 10))

        notes_box = ctk.CTkTextbox(
            shell,
            height=130,
            corner_radius=theme.RADIUS_BUTTON,
            fg_color=C["term_bg"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            font=font(11),
            wrap="word",
        )
        notes_box.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 10))
        notes_box.insert("1.0", info.get("notes") or "Улучшения стабильности и оптимизации.")
        notes_box.configure(state="disabled")

        prog_wrap = ctk.CTkFrame(shell, fg_color="transparent")
        prog_wrap.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 10))
        prog_wrap.grid_columnconfigure(0, weight=1)

        prog_label = ctk.CTkLabel(
            prog_wrap,
            text="Загрузка обновления…",
            font=mono_font(10, "bold"),
            text_color=C["tech"],
            anchor="w",
        )
        prog_label.grid(row=0, column=0, sticky="w", pady=(0, 4))

        prog_bar = ctk.CTkProgressBar(
            prog_wrap,
            height=7,
            corner_radius=theme.RADIUS_PILL,
            fg_color="#2C2C38",
            progress_color=theme.SUCCESS,
            mode="determinate",
        )
        prog_bar.set(0.0)
        prog_bar.grid(row=1, column=0, sticky="ew")
        prog_wrap.grid_remove()

        btn_row = ctk.CTkFrame(shell, fg_color="transparent")
        btn_row.grid(row=4, column=0, sticky="ew", padx=20, pady=(2, 16))
        btn_row.grid_columnconfigure(0, weight=1)
        btn_row.grid_columnconfigure(1, weight=2)

        later_btn = ctk.CTkButton(
            btn_row,
            text="Позже",
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12, "bold"),
            fg_color=C["surface_alt"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            text_color=C["text"],
            command=dlg.destroy,
        )
        later_btn.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        def on_update() -> None:
            update_now_btn.configure(state="disabled", text="Загрузка…")
            later_btn.configure(state="disabled")
            prog_wrap.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 10))

            def on_progress(frac: float) -> None:
                if dlg.winfo_exists():
                    pct = int(round(max(0.0, min(1.0, frac)) * 100))
                    dlg.after(0, lambda p=frac, pc=pct: (prog_bar.set(p), prog_label.configure(text=f"Загрузка: {pc}%")))

            def worker() -> None:
                try:
                    download_and_apply_update(
                        info.get("download_url") or "",
                        progress_cb=on_progress,
                        html_url=info.get("html_url") or "",
                    )
                    if dlg.winfo_exists():
                        dlg.after(0, dlg.destroy)
                except Exception as exc:
                    if dlg.winfo_exists():
                        dlg.after(
                            0,
                            lambda e=str(exc): (
                                prog_label.configure(text=f"Ошибка: {e}", text_color=C["err"]),
                                update_now_btn.configure(state="normal", text="Обновить и перезапустить"),
                                later_btn.configure(state="normal"),
                            ),
                        )

            threading.Thread(target=worker, daemon=True).start()

        update_now_btn = ctk.CTkButton(
            btn_row,
            text="Обновить и перезапустить",
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            text_color="#FFFFFF",
            command=on_update,
        )
        update_now_btn.grid(row=0, column=1, sticky="ew", padx=(8, 0))

    def _on_dry_toggle(self) -> None:
        dry = self.dry_var.get()
        self.dry_badge.configure(text="● DRY-RUN" if dry else "")
        self.std_run_btn.configure(text="Симулировать очистку" if dry else "Очистить")
        if hasattr(self, "dash_clean_btn") and self._last_junk_bytes:
            self._update_dashboard_cards()
        self.deep_run_btn.configure(text="Симулировать оптимизацию" if dry else "Применить оптимизацию")
        self.dash_optimize_btn.configure(text="⚡ Симулировать оптимизацию" if dry else "⚡ Оптимизировать")
        if hasattr(self, "dash_opt_run_btn"):
            self.dash_opt_run_btn.configure(text="Симулировать" if dry else "Оптимизировать")
        if hasattr(self, "_maint_run_btn"):
            self._maint_run_btn.configure(text="Симулировать обслуживание" if dry else "Запустить обслуживание")
        self.disk_clean_run_btn.configure(text="Симулировать очистку" if dry else "Очистить")
        self.custom_run_btn.configure(text="Симулировать удаление" if dry else "Удалить выбранное")
        self.uninst_run_btn.configure(text="Симулировать удаление" if dry else "Удалить программу")
        self.startup_apply_btn.configure(text="Симулировать изменения" if dry else "Применить изменения")

    def _on_tab_change(self) -> None:
        """На вкладках, изменяющих систему, точка восстановления обязательна."""
        locked = self._current_tab in (TAB_DEEP, TAB_STARTUP, TAB_DISK_CLEAN, TAB_UNINSTALLER)
        if locked and not self._restore_locked:
            self._restore_user_choice = bool(self.restore_var.get())
            self.restore_var.set(True)
            self.restore_note.configure(
                text="Заблокировано: для глубокой оптимизации, очистки дисков, деинсталляции и изменения автозагрузки "
                     "точка восстановления обязательна — это единственный надёжный способ отката системных изменений."
            )
        elif not locked and self._restore_locked:
            self.restore_var.set(self._restore_user_choice)
            self.restore_note.configure(text="")
        self._restore_locked = locked
        self._apply_restore_state()

    def _apply_restore_state(self) -> None:
        self.restore_cb.configure(state="disabled" if (self._busy or self._restore_locked) else "normal")

    def _set_busy(self, busy: bool, status: str = "") -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        for widget in self._lockable:
            widget.configure(state=state)
        if not busy and self._deep_view_mode == "maintenance":
            self.tweak_preset_seg.configure(state="disabled")
        for row in self.rows.values():
            row.set_state(not busy)
        for switch in self._startup_switches:
            switch.configure(state=state)
        self.stop_btn.configure(
            state="normal" if busy else "disabled",
            fg_color=C["err"] if busy else C["card"],
            text_color="#FFFFFF" if busy else C["secondary"],
        )
        self._apply_restore_state()
        if status:
            self.status_label.configure(text=f"▸ {status}")

    def _get_disk_clean_config(self) -> DiskCleanConfig:
        selected_drives = [letter for letter, var in self.drive_vars.items() if var.get()]
        if not selected_drives:
            selected_drives = ["C:\\"]

        try:
            size_mb = float(self.large_size_entry.get().strip() or "100")
        except ValueError:
            size_mb = 100.0

        try:
            age_days = float(self.large_age_entry.get().strip() or "30")
        except ValueError:
            age_days = 30.0

        raw_excludes = self.excludes_textbox.get("1.0", "end").splitlines()
        custom_excludes = [ex.strip() for ex in raw_excludes if ex.strip()]

        return DiskCleanConfig(
            selected_drives=selected_drives,
            clean_temp=bool(self.clean_temp_var.get()),
            clean_cache=bool(self.clean_cache_var.get()),
            clean_logs=bool(self.clean_logs_var.get()),
            clean_empty_folders=bool(self.clean_empty_folders_var.get()),
            clean_large_files=bool(self.clean_large_files_var.get()),
            large_file_size_mb=size_mb,
            large_file_age_days=age_days,
            custom_excludes=custom_excludes,
        )

    def _run_options(self, mandatory: bool) -> RunOptions:
        return RunOptions(
            dry_run=bool(self.dry_var.get()),
            create_restore_point=bool(self.restore_var.get()) or mandatory,
            bypass_restore_limit=bool(self.bypass_var.get()),
            mandatory_restore=mandatory,
            temp_min_age_hours=24.0 if self.temp_age_var.get() else 0.0,
            disk_clean_config=self._get_disk_clean_config() if self._current_tab == TAB_DISK_CLEAN else None,
        )

    def _selected(self, group: str) -> list[str]:
        return [key for key, row in self.rows.items() if row.module.group == group and row.selected]

    # ================================================================ actions
    def _start_analysis(self, group: str) -> None:
        keys = [k for k in self._selected(group) if self.engine.modules[k].analyzable]
        if not keys:
            messagebox.showinfo(__app_name__, "Отметьте хотя бы один модуль, поддерживающий анализ.")
            return
        for key in keys:
            self.rows[key].set_size("…", C["secondary"])
        if group == "standard":
            self.dash_junk_val.configure(text="Сканирование…", text_color=C["secondary"])
        self._hidden_skips = 0
        self._analysis_group = group
        self._set_busy(True, "Анализ…")
        self.engine.start_analysis(keys, self._run_options(mandatory=False))

    def _start_disk_clean_analysis(self) -> None:
        keys = ["disk_cleaner"]
        self.disk_clean_total.configure(text="Найдено: …", text_color=C["secondary"])
        self._hidden_skips = 0
        self._analysis_group = "disk_clean"
        self._set_busy(True, "Анализ дисков…")
        self.engine.start_analysis(keys, self._run_options(mandatory=False))

    def _start_execute(self, group: str) -> None:
        keys = self._selected(group)
        if not keys:
            messagebox.showinfo(__app_name__, "Отметьте хотя бы один модуль.")
            return
        dry = bool(self.dry_var.get())
        if not dry and not self.admin:
            messagebox.showerror(
                __app_name__,
                "Для реальной очистки нужны права администратора.\n"
                "Перезапустите программу от имени администратора или включите симуляцию.",
            )
            return
        deep = group == "deep"
        if not dry:
            titles = "\n".join(f"  • {self.engine.modules[k].title}" for k in keys)
            restore = (
                "Перед началом будет создана точка восстановления."
                if (self.restore_var.get() or deep)
                else "ВНИМАНИЕ: точка восстановления НЕ будет создана!"
            )
            extra = "\n\nОперации могут занять до часа. Не выключайте компьютер." if deep else ""
            if not messagebox.askyesno(
                "Подтверждение",
                f"Будут выполнены модули:\n{titles}\n\n{restore}{extra}\n\nПродолжить?",
                icon="warning",
            ):
                return
        for key in keys:
            if not self.engine.modules[key].analyzable:
                self.rows[key].set_size("ожидание…", C["secondary"])
        self._hidden_skips = 0
        self._set_busy(True, "Симуляция…" if dry else "Выполнение…")
        self.engine.start_execution(keys, self._run_options(mandatory=deep))

    def _start_disk_clean_execute(self) -> None:
        keys = ["disk_cleaner"]
        dry = bool(self.dry_var.get())
        if not dry and not self.admin:
            messagebox.showerror(
                __app_name__,
                "Для реальной очистки дисков нужны права администратора.\n"
                "Перезапустите программу от имени администратора или включите симуляцию.",
            )
            return
        if not dry:
            restore = (
                "Перед началом будет создана точка восстановления."
                if self.restore_var.get()
                else "ВНИМАНИЕ: точка восстановления НЕ будет создана!"
            )
            if not messagebox.askyesno(
                "Подтверждение",
                f"Будет выполнена выборочная очистка логических дисков.\n\n{restore}\n\nПродолжить?",
                icon="warning",
            ):
                return
        self._hidden_skips = 0
        self._set_busy(True, "Симуляция очистки…" if dry else "Очистка дисков…")
        self.engine.start_execution(keys, self._run_options(mandatory=True))

    def _apply_startup(self) -> None:
        changes = [
            (item, bool(self._startup_vars[item.uid].get()))
            for item in self._startup_items
            if bool(self._startup_vars[item.uid].get()) != item.enabled
        ]
        if not changes:
            messagebox.showinfo(__app_name__, "Нет изменений для применения.")
            return
        dry = bool(self.dry_var.get())
        if not dry and not self.admin:
            messagebox.showerror(__app_name__, "Для изменения автозагрузки нужны права администратора.")
            return
        if not dry:
            lines = "\n".join(f"  • {i.name}: {'включить' if on else 'отключить'}" for i, on in changes)
            if not messagebox.askyesno(
                "Подтверждение",
                f"{lines}\n\nПеред изменением будет создана точка восстановления. Продолжить?",
            ):
                return
        self._set_busy(True, "Изменение автозагрузки…")
        self.engine.start_startup_apply(changes, self._run_options(mandatory=True))

    def _stop(self) -> None:
        self.engine.stop()
        self._custom_cancel.set()
        self._uninst_cancel.set()
        self._tweak_cancel.set()
        self.status_label.configure(text="▸ Остановка… (DISM/CompactOS не прерываются и будут завершены)")

    # ================================================================ performance tweaks tab
    def _toggle_deep_view(self) -> None:
        if self._deep_view_mode == "tweaks":
            self._deep_view_mode = "maintenance"
            self._tweaks_panel.grid_remove()
            self._maint_panel.grid(row=1, column=0, sticky="nsew")
            self.deep_mode_btn.configure(text="← К твикам")
            self.tweak_preset_seg.configure(state="disabled")
            self.tweak_summary_label.configure(
                text="Режим обслуживания: DISM, очистка системных логов, кэш шейдеров, CompactOS, сброс DNS/ARP."
            )
        else:
            self._deep_view_mode = "tweaks"
            self._maint_panel.grid_remove()
            self._tweaks_panel.grid(row=1, column=0, sticky="nsew")
            self.deep_mode_btn.configure(text="DISM / Кэш →")
            if not self._busy:
                self.tweak_preset_seg.configure(state="normal")
            self._update_tweak_summary()

    def _render_tweaks_tree(self) -> None:
        tree = self.tweaks_tree
        prev_sel = tree.selection()
        prev_id = self._tweak_by_iid.get(prev_sel[0]) if prev_sel else self._tweak_active_id

        tree.delete(*tree.get_children())
        self._tweak_by_iid.clear()

        select_iid: Optional[str] = None
        for cat_key, cat_title in TWEAK_CATEGORIES:
            cat_tweaks = [t for t in PERF_TWEAKS if t.category == cat_key]
            cat_selected = sum(1 for t in cat_tweaks if t.id in self._tweak_selected)
            tree.insert(
                "",
                "end",
                iid=f"cat_{cat_key}",
                values=("", f"▸ {cat_title}  ({cat_selected}/{len(cat_tweaks)})", "", "", ""),
                tags=("category",),
            )
            for tweak in cat_tweaks:
                checked = tweak.id in self._tweak_selected
                mark = "☑" if checked else "☐"
                lvl_meta = TWEAK_LEVEL_META[tweak.level]
                st_key = self._tweak_statuses.get(tweak.id, "unknown")
                st_txt = TWEAK_STATUS_LABELS.get(st_key, st_key)
                if st_key == "applied":
                    st_txt = f"✓ {st_txt}"
                elif st_key == "partial":
                    st_txt = f"◐ {st_txt}"
                iid = f"tw_{tweak.id}"
                self._tweak_by_iid[iid] = tweak.id
                tree.insert(
                    "",
                    "end",
                    iid=iid,
                    values=(mark, f"  {tweak.title}", "ⓘ", f"● {lvl_meta['label']}", st_txt),
                    tags=(tweak.level,),
                )
                if tweak.id == prev_id:
                    select_iid = iid

        if select_iid is not None:
            tree.selection_set(select_iid)

    def _update_tweak_summary(self) -> None:
        preset = self.tweak_preset_var.get()
        total = len(PERF_TWEAKS)
        selected = len(self._tweak_selected)
        safe_n = sum(1 for t in PERF_TWEAKS if t.id in self._tweak_selected and t.level == "safe")
        mod_n = sum(1 for t in PERF_TWEAKS if t.id in self._tweak_selected and t.level == "moderate")
        agg_n = sum(1 for t in PERF_TWEAKS if t.id in self._tweak_selected and t.level == "aggressive")
        ext_n = sum(1 for t in PERF_TWEAKS if t.id in self._tweak_selected and t.level == "extreme")
        desc = PRESET_DESCRIPTIONS.get(preset, "")
        self.tweak_summary_label.configure(
            text=f"Выбрано: {selected}/{total} (безоп.: {safe_n}, умерен.: {mod_n}, агрес.: {agg_n}, экстр.: {ext_n}) • {desc}"
        )
        if hasattr(self, "dash_opt_profile_menu"):
            self._update_dashboard_cards()

    def _update_tweak_detail(self, tweak_id: Optional[str]) -> None:
        tweak = PERF_TWEAKS_BY_ID.get(tweak_id or "")
        if tweak is None:
            self.tweak_detail_title.configure(text="Выберите твик в списке")
            self.tweak_detail_meta.configure(text="", text_color=C["secondary"])
            self.tweak_detail_desc.configure(
                text="Нажмите на любой пункт выше, чтобы увидеть описание эффекта и уровень риска."
            )
            return
        lvl = TWEAK_LEVEL_META[tweak.level]
        st_key = self._tweak_statuses.get(tweak.id, "unknown")
        st_label = TWEAK_STATUS_LABELS.get(st_key, st_key)
        reboot = "  •  ⟳ Перезагрузка" if tweak.requires_reboot else ""
        lvl_colors = {
            "safe": theme.SUCCESS,
            "moderate": theme.WARNING,
            "aggressive": theme.DANGER,
            "extreme": theme.EXTREME,
        }
        self.tweak_detail_title.configure(text=tweak.title)
        self.tweak_detail_meta.configure(
            text=f"● {lvl['label']}  |  {st_label}{reboot}",
            text_color=lvl_colors.get(tweak.level, lvl["color"]),
        )
        self.tweak_detail_desc.configure(text=tweak.description)

    def _on_tweak_preset_change(self, value: str) -> None:
        if self._busy:
            return
        if value in TWEAK_PRESETS:
            self._tweak_selected = set(TWEAK_PRESETS[value])
            self._render_tweaks_tree()
        self._update_tweak_summary()

    def _toggle_tweak_id(self, tweak_id: str) -> None:
        if self._busy or tweak_id not in PERF_TWEAKS_BY_ID:
            return
        if tweak_id in self._tweak_selected:
            self._tweak_selected.remove(tweak_id)
        else:
            self._tweak_selected.add(tweak_id)
        new_preset = preset_for_selection(self._tweak_selected)
        self.tweak_preset_var.set(new_preset)
        self._tweak_active_id = tweak_id
        self._render_tweaks_tree()
        self._update_tweak_summary()
        self._update_tweak_detail(tweak_id)

    def _on_tweak_select(self, _event: Any = None) -> None:
        sel = self.tweaks_tree.selection()
        if not sel:
            return
        tweak_id = self._tweak_by_iid.get(sel[0])
        if tweak_id:
            self._tweak_active_id = tweak_id
            self._update_tweak_detail(tweak_id)

    def _on_tweak_click(self, event: Any) -> None:
        if self._busy:
            return
        if self.tweaks_tree.identify_region(event.x, event.y) != "cell":
            return
        iid = self.tweaks_tree.identify_row(event.y)
        col = self.tweaks_tree.identify_column(event.x)
        tweak_id = self._tweak_by_iid.get(iid or "")
        if tweak_id and col == "#1":
            self._toggle_tweak_id(tweak_id)

    def _on_tweak_double_click(self, event: Any) -> None:
        if self._busy:
            return
        iid = self.tweaks_tree.identify_row(event.y)
        tweak_id = self._tweak_by_iid.get(iid or "")
        if tweak_id:
            self._toggle_tweak_id(tweak_id)

    def _on_tweak_space_key(self, _event: Any = None) -> None:
        sel = self.tweaks_tree.selection()
        if sel:
            tweak_id = self._tweak_by_iid.get(sel[0])
            if tweak_id:
                self._toggle_tweak_id(tweak_id)

    def _on_tweak_motion(self, event: Any) -> None:
        region = self.tweaks_tree.identify_region(event.x, event.y)
        col = self.tweaks_tree.identify_column(event.x)
        # Показываем тултип строго при наведении на колонку значка ⓘ (#3)
        if region != "cell" or col != "#3":
            self._on_tweak_leave()
            return
        iid = self.tweaks_tree.identify_row(event.y)
        tweak_id = self._tweak_by_iid.get(iid or "")
        if not tweak_id:
            self._on_tweak_leave()
            return
        tweak = PERF_TWEAKS_BY_ID.get(tweak_id)
        if tweak is None:
            self._on_tweak_leave()
            return
        self._tweak_hover_iid = iid
        footer = "⟳ Требуется перезагрузка Windows" if tweak.requires_reboot else ""
        self._tweak_tooltip.show(
            title=tweak.title,
            body=tweak.description,
            x=event.x_root,
            y=event.y_root,
            footer=footer,
        )

    def _on_tweak_leave(self, _event: Any = None) -> None:
        self._tweak_hover_iid = None
        self._tweak_tooltip.hide()

    def _create_restore_point_for_tweaks(self, dry: bool) -> bool:
        if dry:
            return True
        self.bus.log("Создание точки восстановления системы (Checkpoint-Computer)…", Level.HEAD)
        self.bus.progress(None, "Создание точки восстановления… (может занять пару минут)")
        result = create_restore_point(dry_run=False, bypass_limit=bool(self.bypass_var.get()))
        if result.ok:
            self.bus.log(result.message, Level.OK)
            return True
        if result.safe_to_continue:
            self.bus.log(result.message, Level.WARN)
            return True
        self.bus.log(result.message, Level.ERROR)
        self.bus.log("Операция отменена: без точки восстановления изменения не вносятся.", Level.ERROR)
        return False

    def _start_tweak_analysis(self) -> None:
        self._tweak_cancel.clear()
        self._set_busy(True, "Анализ состояния твиков…")
        self._set_progress(0.0, "Анализ состояния твиков…")

        def worker() -> None:
            ctx = Context(self.bus, dry_run=True, cancel=self._tweak_cancel)
            statuses = analyze_tweaks(ctx)
            self.bus.queue.put(("tweaks_analyzed", {"statuses": statuses}))

        threading.Thread(target=worker, daemon=True).start()

    def _start_tweak_apply(self, skip_confirm: bool = False, from_dashboard: bool = False) -> None:
        selected = [t.id for t in PERF_TWEAKS if t.id in self._tweak_selected]
        if not selected:
            messagebox.showinfo(__app_name__, "Отметьте хотя бы один твик для применения.")
            return
        dry = bool(self.dry_var.get())
        if not dry and not self.admin:
            messagebox.showerror(
                __app_name__,
                "Для применения твиков оптимизации нужны права администратора.\n"
                "Перезапустите программу от имени администратора или включите симуляцию.",
            )
            return
        if not dry and not skip_confirm:
            agg_count = sum(1 for tid in selected if PERF_TWEAKS_BY_ID[tid].level == "aggressive")
            ext_count = sum(1 for tid in selected if PERF_TWEAKS_BY_ID[tid].level == "extreme")
            warn_parts: list[str] = []
            if agg_count:
                warn_parts.append(f"• Агрессивных твиков: {agg_count}")
            if ext_count:
                warn_parts.append(
                    f"• ЭКСТРЕМАЛЬНЫХ твиков: {ext_count} (отключают VBS/HVCI изоляцию ядра, "
                    "митигации Spectre/Meltdown и энергосбережение GPU/NIC)"
                )
            warn_note = ("\n\nВнимание:\n" + "\n".join(warn_parts)) if warn_parts else ""
            restore_note = (
                "Перед началом будет создана точка восстановления, а все исходные значения "
                "сохранены в optimization_backup.json для полного отката."
            )
            if not messagebox.askyesno(
                "Подтверждение оптимизации",
                f"Профиль: {self.tweak_preset_var.get()}\n"
                f"Будет применено твиков: {len(selected)}.{warn_note}\n\n"
                f"{restore_note}\n\nПродолжить?",
                icon="warning",
            ):
                return

        self._tweak_cancel.clear()
        self._dash_tweak_running = True
        self._dash_tweak_total = len(selected)
        if hasattr(self, "dash_opt_progress_wrap"):
            self.dash_opt_progress_label.configure(
                text=f"{'Симуляция' if dry else 'Применение'}: 0/{len(selected)}…"
            )
            self.dash_opt_progress_bar.set(0.0)
            self.dash_opt_progress_wrap.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 8))
        self._set_busy(True, "Симуляция твиков…" if dry else "Применение твиков…")
        self._set_progress(0.0, "Подготовка…")

        def worker() -> None:
            if not dry and not self._create_restore_point_for_tweaks(dry=False):
                self.bus.queue.put(("tweaks_done", {"result": None, "dry_run": dry, "aborted": True}))
                return
            ctx = Context(self.bus, dry_run=dry, cancel=self._tweak_cancel)
            res = apply_tweaks(selected, ctx)
            self.bus.log(res.message, Level.OK if res.success else Level.WARN)
            statuses = None if dry else analyze_tweaks(ctx)
            self.bus.queue.put(
                ("tweaks_done", {"result": res, "dry_run": dry, "aborted": False, "statuses": statuses})
            )

        threading.Thread(target=worker, daemon=True).start()

    def _start_tweak_restore(self) -> None:
        dry = bool(self.dry_var.get())
        if not dry and not self.admin:
            messagebox.showerror(
                __app_name__,
                "Для отката системных параметров нужны права администратора.\n"
                "Перезапустите программу от имени администратора или включите симуляцию.",
            )
            return
        backup = TweaksBackup()
        if not backup.path.exists() or not backup.has_entries():
            messagebox.showinfo(
                __app_name__,
                f"Эталонный бэкап не найден или пуст:\n{backup.path}\n\n"
                "Сначала примените хотя бы один твик.",
            )
            return
        if not dry:
            c = backup.summary()
            if not messagebox.askyesno(
                "Подтверждение отката",
                f"Восстановить исходные настройки Windows из резервной копии?\n\n"
                f"Файл: {backup.path}\n"
                f"Создан: {backup.data.get('created_at', '—')}\n"
                f"Реестр: {c['registry']} | Службы: {c['services']} | "
                f"Питание: {c['power_scheme'] + c['power_settings']} | TCP/IP: {c['netsh']}\n\n"
                "Продолжить?",
                icon="warning",
            ):
                return

        self._tweak_cancel.clear()
        self._set_busy(True, "Симуляция отката…" if dry else "Откат настроек Windows…")
        self._set_progress(None, "Откат настроек из бэкапа…")

        def worker() -> None:
            ctx = Context(self.bus, dry_run=dry, cancel=self._tweak_cancel)
            res = restore_tweak_defaults(ctx)
            self.bus.log(res.message, Level.OK if res.success else Level.WARN)
            statuses = None if dry else analyze_tweaks(ctx)
            self.bus.queue.put(
                ("tweaks_done", {"result": res, "dry_run": dry, "aborted": False, "statuses": statuses})
            )

        threading.Thread(target=worker, daemon=True).start()

    def _restart_as_admin(self) -> None:
        if relaunch_as_admin():
            self.destroy()
        else:
            messagebox.showerror(__app_name__, "Не удалось получить права администратора (запрос UAC отклонён).")

    # ================================================================ custom remover tab
    def _custom_add_files(self) -> None:
        selected = filedialog.askopenfilenames(title="Выберите файлы для удаления")
        if selected:
            self._custom_add_paths(list(selected))

    def _custom_add_dir(self) -> None:
        selected = filedialog.askdirectory(title="Выберите папку для удаления")
        if selected:
            self._custom_add_paths([selected])

    def _custom_add_paths(self, new_paths: list[str]) -> None:
        existing_norm = {os.path.normcase(os.path.abspath(p)) for p in self._custom_paths}
        added: list[str] = []
        for path in new_paths:
            norm = os.path.normcase(os.path.abspath(path))
            if norm in existing_norm:
                continue
            reason = is_blacklisted(path)
            if reason is not None:
                messagebox.showwarning(
                    "Защищённый путь",
                    f"Путь заблокирован чёрным списком и не будет удалён:\n\n{path}\n\nПричина: {reason}",
                )
            self._custom_paths.append(path)
            existing_norm.add(norm)
            added.append(path)
        if added:
            self._render_custom_list()
            self._inspect_custom_paths_async(added)

    def _custom_remove_selected(self) -> None:
        if not self._custom_selected_path:
            messagebox.showinfo(__app_name__, "Выберите элемент в списке.")
            return
        target = self._custom_selected_path
        self._custom_paths = [p for p in self._custom_paths if p != target]
        self._custom_inspections.pop(target, None)
        self._custom_selected_path = None
        self._render_custom_list()

    def _custom_clear_list(self) -> None:
        self._custom_paths.clear()
        self._custom_inspections.clear()
        self._custom_selected_path = None
        self._render_custom_list()

    def _on_custom_tree_select(self, _event: Any = None) -> None:
        sel = self.custom_tree.selection()
        if sel:
            self._custom_selected_path = self._custom_by_iid.get(sel[0])
        else:
            self._custom_selected_path = None

    def _select_custom_path(self, path: str) -> None:
        self._custom_selected_path = path

    def _render_custom_list(self) -> None:
        tree = self.custom_tree
        tree.delete(*tree.get_children())
        self._custom_by_iid.clear()
        self._custom_row_frames.clear()

        if not self._custom_paths:
            if hasattr(self, "custom_total"):
                self.custom_total.configure(text="Выбрано: 0 (0 Б)", text_color=C["secondary"])
            return

        total_bytes = 0
        allowed_count = 0
        selected_iid: Optional[str] = None
        for idx, path in enumerate(self._custom_paths):
            insp = self._custom_inspections.get(path)
            blocked_reason = insp.blocked_reason if insp else is_blacklisted(path)
            is_blocked = blocked_reason is not None

            if not is_blocked:
                allowed_count += 1
                if insp:
                    total_bytes += insp.size_bytes

            kind_text = "Папка" if (insp.is_dir if insp else os.path.isdir(path)) else "Файл"
            if insp is None:
                size_text = "подсчёт…"
                tag = "blocked" if is_blocked else "normal"
            elif is_blocked:
                size_text = "заблокирован"
                kind_text = f"⚠ {blocked_reason}"
                tag = "blocked"
            elif not insp.exists:
                size_text = "не найден"
                tag = "missing"
            else:
                size_text = format_size(insp.size_bytes)
                tag = "normal"

            iid = f"c_{idx}"
            self._custom_by_iid[iid] = path
            tree.insert("", "end", iid=iid, values=(path, kind_text, size_text), tags=(tag,))
            if path == self._custom_selected_path:
                selected_iid = iid

        if selected_iid is not None:
            tree.selection_set(selected_iid)

        if hasattr(self, "custom_total"):
            self.custom_total.configure(
                text=f"К удалению: {allowed_count} ({format_size(total_bytes)})",
                text_color=C["tech"] if allowed_count else C["secondary"],
            )

    def _inspect_custom_paths_async(self, paths: list[str]) -> None:
        def worker() -> None:
            results = inspect_paths(paths)
            self.bus.queue.put(("custom_inspected", {"results": results}))

        threading.Thread(target=worker, daemon=True).start()

    def _maybe_create_restore_point(self, description: str, dry: bool) -> bool:
        if dry or not self.restore_var.get():
            return True
        self.bus.log(f"Создание точки восстановления: {description}…", Level.HEAD)
        try:
            res = create_restore_point(
                description=description,
                dry_run=False,
                bypass_limit=bool(self.bypass_var.get()),
            )
            if res.ok:
                self.bus.log(res.message, Level.OK)
                return True
            if res.safe_to_continue:
                self.bus.log(res.message, Level.WARN)
                return True
            self.bus.log(res.message, Level.ERROR)
            return False
        except Exception as exc:
            self.bus.log(f"Ошибка точки восстановления: {exc}", Level.ERROR)
            return False

    def _start_custom_remove(self) -> None:
        targets = [p for p in self._custom_paths if is_blacklisted(p) is None]
        if not targets:
            messagebox.showinfo(__app_name__, "Нет доступных путей для удаления.")
            return
        dry = bool(self.dry_var.get())
        use_bin = self.custom_mode_var.get() == "В корзину"
        mode_text = "в корзину" if use_bin else "БЕЗВОЗВРАТНО"
        if not dry:
            if not messagebox.askyesno(
                "Подтверждение",
                f"Удалить выбранные объекты ({len(targets)} шт.) {mode_text}?\n\nПродолжить?",
                icon="warning",
            ):
                return

        self._custom_cancel.clear()
        self._set_busy(True, "Симуляция удаления…" if dry else f"Удаление ({mode_text})…")
        self._set_progress(None, None)

        def worker() -> None:
            if self.restore_var.get() and not dry:
                self._maybe_create_restore_point("PC Optimizer — Удаление файлов", dry=False)
            ctx = Context(self.bus, dry_run=dry, cancel=self._custom_cancel)
            res = remove_paths(targets, ctx, use_recycle_bin=use_bin)
            self.bus.log(res.message, Level.OK if res.success else Level.WARN)
            self.bus.queue.put(("custom_done", {"result": res, "dry_run": dry}))

        threading.Thread(target=worker, daemon=True).start()

    # ================================================================ uninstaller tab
    def _reload_uninstaller(self) -> None:
        self.uninst_info.configure(text="Загрузка списка программ…", text_color=C["secondary"])

        def worker() -> None:
            try:
                programs = list_installed_programs()
                self.bus.queue.put(("uninst_loaded", {"programs": programs, "error": None}))
            except Exception as exc:
                self.bus.queue.put(("uninst_loaded", {"programs": [], "error": str(exc)}))

        threading.Thread(target=worker, daemon=True).start()

    def _filter_uninstaller_list(self) -> None:
        query = self.uninst_search_var.get().strip().lower()
        if not query:
            self._uninst_filtered = list(self._uninst_programs)
        else:
            self._uninst_filtered = [
                p for p in self._uninst_programs if query in p.name.lower() or query in p.publisher.lower()
            ]
        self._render_uninstaller_list()

    def _on_uninst_tree_select(self, _event: Any = None) -> None:
        sel = self.uninst_tree.selection()
        if sel:
            self._uninst_selected = self._uninst_by_iid.get(sel[0])
        else:
            self._uninst_selected = None

    def _render_uninstaller_list(self) -> None:
        tree = self.uninst_tree
        tree.delete(*tree.get_children())
        self._uninst_by_iid.clear()
        self._uninst_row_frames.clear()

        if TAB_UNINSTALLER in self._sidebar_btns:
            self._sidebar_btns[TAB_UNINSTALLER].set_badge(
                str(len(self._uninst_programs)) if self._uninst_programs else None
            )

        if not self._uninst_filtered:
            self.uninst_info.configure(text=f"Показано: 0 из {len(self._uninst_programs)}", text_color=C["secondary"])
            return

        selected_iid: Optional[str] = None
        for idx, prog in enumerate(self._uninst_filtered):
            iid = f"p_{idx}"
            size_txt = format_size(prog.size_bytes) if prog.size_bytes > 0 else "—"
            self._uninst_by_iid[iid] = prog
            tree.insert(
                "",
                "end",
                iid=iid,
                values=(prog.name, prog.publisher or "—", prog.version or "—", size_txt),
            )
            if prog is self._uninst_selected:
                selected_iid = iid

        if selected_iid is not None:
            tree.selection_set(selected_iid)

        self.uninst_info.configure(
            text=f"Показано: {len(self._uninst_filtered)} из {len(self._uninst_programs)}",
            text_color=C["tech"],
        )

    def _start_uninstall(self) -> None:
        prog = self._uninst_selected
        if prog is None:
            messagebox.showinfo(__app_name__, "Выберите программу из списка.")
            return
        dry = bool(self.dry_var.get())
        quiet = bool(self.uninst_quiet_var.get())
        if not dry and not self.admin:
            messagebox.showerror(__app_name__, "Для удаления программ нужны права администратора.")
            return
        if not dry:
            if not messagebox.askyesno(
                "Подтверждение",
                f"Удалить программу «{prog.name}»?\n\n"
                "Перед удалением будет создана точка восстановления.\nПосле завершения будет выполнен поиск остаточных папок.",
                icon="warning",
            ):
                return

        self._uninst_cancel.clear()
        self._set_busy(True, f"Симуляция удаления «{prog.name}»…" if dry else f"Удаление «{prog.name}»…")
        self._set_progress(None, None)

        def worker() -> None:
            if not dry:
                ok_rp = self._maybe_create_restore_point(f"PC Optimizer — Удаление {prog.name}", dry=False)
                if not ok_rp:
                    self.bus.queue.put(
                        ("uninst_done", {"program": prog, "result": None, "dry_run": dry, "aborted": True})
                    )
                    return
            ctx = Context(self.bus, dry_run=dry, cancel=self._uninst_cancel)
            res = uninstall_program(prog, ctx, quiet=quiet)
            leftovers = find_leftovers(prog)
            self.bus.queue.put(("uninst_done", {"program": prog, "result": res, "dry_run": dry, "aborted": False}))
            if leftovers:
                self.bus.queue.put(("uninst_leftovers", {"program": prog, "paths": leftovers, "dry_run": dry}))

        threading.Thread(target=worker, daemon=True).start()

    def _show_leftovers_dialog(self, prog: InstalledProgram, paths: list[str], dry: bool) -> None:
        dlg = ctk.CTkToplevel(self)
        dlg.title("Найденные остаточные папки")
        dlg.geometry("680x440")
        dlg.configure(fg_color=C["bg"])
        dlg.transient(self)
        dlg.grab_set()
        dlg.grid_columnconfigure(0, weight=1)
        dlg.grid_rowconfigure(1, weight=1)
        _apply_windows_frame(dlg)

        ctk.CTkLabel(
            dlg,
            text=f"После удаления «{prog.name}» найдены возможные остаточные папки ({len(paths)}).\n"
                 "Отметьте только те, которые хотите удалить:",
            font=font(13, "bold"),
            text_color=C["text"],
            justify="left",
            anchor="w",
            wraplength=640,
        ).grid(row=0, column=0, sticky="w", padx=18, pady=(16, 8))

        scroll = ctk.CTkScrollableFrame(
            dlg,
            fg_color=C["card"],
            corner_radius=theme.RADIUS_CARD,
            border_width=1,
            border_color=C["border"],
            scrollbar_button_color="#3A3A48",
            scrollbar_button_hover_color=C["accent"],
        )
        scroll.grid(row=1, column=0, sticky="nsew", padx=18, pady=4)
        scroll.grid_columnconfigure(0, weight=1)
        _debounce_scrollable(scroll)

        check_vars: list[tuple[str, tk.BooleanVar]] = []
        for idx, path in enumerate(paths):
            var = tk.BooleanVar(value=True)
            check_vars.append((path, var))
            cb = ctk.CTkCheckBox(
                scroll,
                text=path,
                variable=var,
                font=font(11),
                text_color=C["text"],
                fg_color=C["err"],
                hover_color=C["err_hover"],
                corner_radius=6,
            )
            cb.grid(row=idx, column=0, sticky="w", padx=12, pady=5)

        btn_bar = ctk.CTkFrame(dlg, fg_color="transparent")
        btn_bar.grid(row=2, column=0, sticky="ew", padx=18, pady=14)
        btn_bar.grid_columnconfigure(0, weight=1)

        def on_confirm() -> None:
            chosen = [p for p, v in check_vars if v.get()]
            dlg.destroy()
            if not chosen:
                return
            self._set_busy(True, "Симуляция удаления остатков…" if dry else "Удаление остатков…")
            self._set_progress(None, None)

            def worker() -> None:
                ctx = Context(self.bus, dry_run=dry, cancel=self._uninst_cancel)
                res = remove_leftovers(chosen, ctx, use_recycle_bin=False)
                self.bus.log(res.message, Level.OK if res.success else Level.WARN)
                self.bus.queue.put(("custom_done", {"result": res, "dry_run": dry}))

            threading.Thread(target=worker, daemon=True).start()

        ctk.CTkButton(
            btn_bar,
            text="Отмена",
            width=120,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12),
            fg_color=C["card"],
            hover_color=C["card_hover"],
            border_width=1,
            border_color=C["border"],
            command=dlg.destroy,
        ).grid(row=0, column=1, padx=(0, 8))
        ctk.CTkButton(
            btn_bar,
            text="Удалить выбранные остатки",
            width=220,
            height=36,
            corner_radius=theme.RADIUS_BUTTON,
            font=font(12, "bold"),
            fg_color=C["err"],
            hover_color=C["err_hover"],
            command=on_confirm,
        ).grid(row=0, column=2)

    # ================================================================ startup tab
    def _reload_startup(self) -> None:
        tree = self.startup_tree
        tree.delete(*tree.get_children())
        self._startup_vars.clear()
        self._startup_by_iid.clear()
        self._startup_switches.clear()
        try:
            self._startup_items = startup_mod.list_startup_items()
        except Exception as exc:
            self._startup_items = []
            self.bus.log(f"Не удалось прочитать автозагрузку: {exc}", Level.ERROR)

        for index, item in enumerate(self._startup_items):
            var = tk.BooleanVar(value=item.enabled)
            self._startup_vars[item.uid] = var
            iid = f"s_{index}"
            self._startup_by_iid[iid] = item
            mark = "☑" if item.enabled else "☐"
            size = format_size(item.exe_size) if item.exe_size is not None else "—"
            command = item.command if len(item.command) <= 90 else item.command[:87] + "…"
            tree.insert(
                "",
                "end",
                iid=iid,
                values=(mark, item.name, item.impact, size, f"{item.location}  {command}"),
                tags=(item.impact,),
            )
        self._update_startup_info()
        if hasattr(self, "dash_startup_card"):
            self._update_dashboard_cards()

    def _toggle_startup_iid(self, iid: str) -> None:
        if self._busy:
            return
        item = self._startup_by_iid.get(iid)
        if item is None:
            return
        var = self._startup_vars[item.uid]
        new_val = not bool(var.get())
        var.set(new_val)
        self.startup_tree.set(iid, "enabled", "☑" if new_val else "☐")
        self._update_startup_info()

    def _on_startup_tree_click(self, event: Any) -> None:
        if self._busy:
            return
        if self.startup_tree.identify_region(event.x, event.y) != "cell":
            return
        iid = self.startup_tree.identify_row(event.y)
        col = self.startup_tree.identify_column(event.x)
        if iid and col == "#1":
            self._toggle_startup_iid(iid)

    def _on_startup_tree_toggle_key(self, _event: Any = None) -> None:
        sel = self.startup_tree.selection()
        if sel:
            self._toggle_startup_iid(sel[0])

    def _update_startup_info(self) -> None:
        pending = sum(1 for i in self._startup_items if bool(self._startup_vars[i.uid].get()) != i.enabled)
        enabled = sum(1 for i in self._startup_items if i.enabled)
        text = f"Всего: {len(self._startup_items)}, включено: {enabled}"
        if pending:
            text += f"  |  изменений: {pending}"
        self.startup_info.configure(text=text, text_color=C["warn"] if pending else C["tech"])

    # ================================================================ events
    def _poll_events(self) -> None:
        if time.monotonic() < self._move_defer_until and self.bus.queue.empty():
            self.after(100, self._poll_events)
            return
        batch: list[dict[str, Any]] = []
        try:
            for _ in range(500):
                kind, data = self.bus.queue.get_nowait()
                if kind == "log":
                    batch.append(data)
                    continue
                self._flush_log(batch)
                batch = []
                self._handle_event(kind, data)
        except queue.Empty:
            pass
        if batch:
            self._flush_log(batch)
        self.after(100, self._poll_events)

    def _handle_event(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "progress":
            self._set_progress(data.get("value"), data.get("text"))
        elif kind == "analysis":
            row = self.rows.get(data["key"])
            if row:
                row.set_size(format_size(data["bytes"]), C["tech"] if data["bytes"] else C["secondary"])
            elif data["key"] == "disk_cleaner":
                self.disk_clean_total.configure(
                    text=f"Найдено: {format_size(data['bytes'])} ({data['files']} объектов)",
                    text_color=C["tech"] if data["bytes"] else C["secondary"],
                )
        elif kind == "module_done":
            row = self.rows.get(data["key"])
            if row:
                color = C["ok"] if data.get("success") else C["warn"]
                label = "готово" if not data["freed"] else f"− {format_size(data['freed'])}"
                row.set_size(label if data.get("success") else "с ошибками", color)
        elif kind == "startup_reload":
            self._reload_startup()
        elif kind == "standby_done":
            self._set_progress(1.0, "Готово")
            self._set_busy(False)
            self.summary_sub.configure(text=data["message"])
            messagebox.showinfo(__app_name__, data["message"])
        elif kind == "custom_inspected":
            for insp in data["results"]:
                self._custom_inspections[insp.path] = insp
            self._render_custom_list()
        elif kind == "custom_done":
            res = data["result"]
            dry = data.get("dry_run", False)
            self._set_progress(1.0, "Готово")
            self._set_busy(False)
            if not dry:
                self._custom_inspections.clear()
                self._inspect_custom_paths_async(list(self._custom_paths))
            messagebox.showinfo(__app_name__, res.message)
        elif kind == "uninst_loaded":
            if data.get("error"):
                self.bus.log(f"Ошибка чтения реестра программ: {data['error']}", Level.ERROR)
                self._uninst_programs = []
            else:
                self._uninst_programs = data["programs"]
            self._uninst_selected = None
            self._filter_uninstaller_list()
        elif kind == "uninst_done":
            self._set_progress(1.0, "Готово")
            self._set_busy(False)
            if data.get("aborted"):
                self.status_label.configure(text="▸ Деинсталляция отменена (ошибка точки восстановления)")
                return
            res = data["result"]
            if res is not None:
                self.bus.log(res.message, Level.OK if res.success else Level.WARN)
            if not data.get("dry_run"):
                self._reload_uninstaller()
        elif kind == "uninst_leftovers":
            self._show_leftovers_dialog(data["program"], data["paths"], data.get("dry_run", False))
        elif kind == "tweaks_analyzed":
            self._tweak_statuses = data["statuses"]
            self._render_tweaks_tree()
            self._update_tweak_detail(self._tweak_active_id)
            self._update_dashboard_cards()
            applied_n = sum(1 for s in self._tweak_statuses.values() if s == "applied")
            self._set_progress(1.0, f"Анализ завершён: применено {applied_n} из {len(self._tweak_statuses)}")
            self._set_busy(False)
            self.summary_sub.configure(
                text=f"Твики оптимизации: применено {applied_n} из {len(self._tweak_statuses)}."
            )
        elif kind == "tweaks_done":
            self._dash_tweak_running = False
            if hasattr(self, "dash_opt_progress_wrap"):
                if self._dash_opt_indeterminate:
                    self.dash_opt_progress_bar.stop()
                    self.dash_opt_progress_bar.configure(mode="determinate")
                    self._dash_opt_indeterminate = False
                self.dash_opt_progress_wrap.grid_remove()
            if data.get("statuses"):
                self._tweak_statuses = data["statuses"]
                self._render_tweaks_tree()
                self._update_tweak_detail(self._tweak_active_id)
            self._update_dashboard_cards()
            self._set_busy(False)
            if data.get("aborted"):
                self._set_progress(0.0, "Операция отменена — ошибка точки восстановления")
                return
            res = data.get("result")
            self._set_progress(1.0, "Готово")
            if res is not None:
                self.summary_sub.configure(text=res.message)
                messagebox.showinfo(__app_name__, res.message)
        elif kind == "update_available":
            self._update_info = data
            self.update_btn.configure(text=f"↑ Доступно v{data['version']}")
            self.update_btn.grid(row=0, column=1, padx=(0, 10))
            self.bus.log(f"Доступно обновление {__app_name__} v{data['version']}.", Level.OK)
        elif kind == "done":
            self._on_done(data)

    def _set_progress(self, value: Optional[float], text: Optional[str]) -> None:
        if value is None:
            if not self._indeterminate:
                self.progress.configure(mode="indeterminate")
                self.progress.start()
                self._indeterminate = True
        else:
            if self._indeterminate:
                self.progress.stop()
                self.progress.configure(mode="determinate")
                self._indeterminate = False
            self.progress.set(max(0.0, min(1.0, value)))
        if text:
            self.status_label.configure(text=f"▸ {text}")

        if self._dash_tweak_running and hasattr(self, "dash_opt_progress_bar"):
            if value is None:
                if not self._dash_opt_indeterminate:
                    self.dash_opt_progress_bar.configure(mode="indeterminate")
                    self.dash_opt_progress_bar.start()
                    self._dash_opt_indeterminate = True
                self.dash_opt_progress_label.configure(text=text or "Подготовка…")
            else:
                if self._dash_opt_indeterminate:
                    self.dash_opt_progress_bar.stop()
                    self.dash_opt_progress_bar.configure(mode="determinate")
                    self._dash_opt_indeterminate = False
                clamped = max(0.0, min(1.0, value))
                self.dash_opt_progress_bar.set(clamped)
                if self._dash_tweak_total > 0:
                    step_n = int(round(clamped * self._dash_tweak_total))
                    prefix = "Симуляция" if self.dry_var.get() else "Применение"
                    self.dash_opt_progress_label.configure(text=f"{prefix}: {step_n}/{self._dash_tweak_total}…")
                elif text:
                    self.dash_opt_progress_label.configure(text=text)

    def _on_done(self, data: dict[str, Any]) -> None:
        self._set_progress(1.0 if not data.get("aborted") else 0.0, None)
        self._set_busy(False)
        mode = data.get("mode")
        freed_bytes = int(data.get("freed", 0))
        freed = format_size(freed_bytes)
        skipped = data.get("skipped", 0)
        hidden = f" (скрыто в окне: {self._hidden_skips}, см. файл лога)" if self._hidden_skips else ""

        if mode == "analysis":
            text = f"Найдено: {freed}"
            if self._analysis_group == "disk_clean":
                self.disk_clean_total.configure(text=text, text_color=C["tech"])
            elif self._analysis_group == "deep":
                self.deep_total.configure(text=text, text_color=C["tech"])
            else:
                self.std_total.configure(text=text, text_color=C["tech"])
                self._last_junk_bytes = freed_bytes
                self._update_dashboard_cards()
            self.status_label.configure(text="▸ Анализ завершён")
            self.summary_sub.configure(
                text=f"Анализ за {data.get('seconds', 0):.0f} с. Недоступных объектов: {skipped}{hidden}"
            )
            return
        if data.get("aborted"):
            self.status_label.configure(text="▸ Операция отменена — подробности в логе")
            self.summary_sub.configure(text="Изменения не вносились.")
            return
        if mode == "startup":
            self.status_label.configure(
                text="▸ Автозагрузка обновлена" if not data.get("dry_run") else "▸ Симуляция завершена"
            )
            return

        prefix = "[Симуляция] Можно освободить" if data.get("dry_run") else "Освобождено"
        self.summary_label.configure(
            text=f"{prefix}: {freed}  •  Модулей: {data.get('modules_ok', 0)}",
            text_color=C["warn"] if data.get("dry_run") else C["ok"],
        )
        if not data.get("cancelled"):
            self._last_junk_bytes = 0
            self._update_dashboard_cards()
        self.summary_sub.configure(
            text=f"Время: {data.get('seconds', 0):.0f} с. "
            f"Пропущено заблокированных файлов: {skipped}{hidden}"
            + (". Остановлено пользователем." if data.get("cancelled") else "")
        )
        self.status_label.configure(text="▸ Готово")
        messagebox.showinfo(
            __app_name__,
            f"{prefix}: {freed}\nОптимизировано модулей: "
            f"{data.get('modules_ok', 0)} из {data.get('modules_total', 0)}",
        )

    def _flush_log(self, batch: list[dict[str, Any]]) -> None:
        """Записывает события в буфер терминала всегда — даже когда консоль скрыта."""
        if not batch:
            return
        show_skips = bool(self.show_skips_var.get())
        box = self.log_box
        box.configure(state="normal")
        for item in batch:
            if item["level"] == Level.SKIP and not show_skips:
                self._hidden_skips += 1
                continue
            box.insert("end", f"{item['time']}  ", "time")
            box.insert("end", item["text"] + "\n", item["level"])
        lines = int(box.index("end-1c").split(".")[0])
        if lines > MAX_LOG_LINES:
            box.delete("1.0", f"{lines - MAX_LOG_LINES + 500}.0")
        box.see("end")
        box.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _open_log_file(self) -> None:
        path = self.bus.log_file
        if not path or not os.path.exists(path):
            messagebox.showinfo(__app_name__, "Файл лога недоступен.")
            return
        try:
            if IS_WINDOWS:
                os.startfile(path)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except OSError:
            messagebox.showinfo(__app_name__, f"Лог: {path}")

    def _on_close(self) -> None:
        if self.engine.busy:
            if not messagebox.askyesno(
                __app_name__,
                "Операция ещё выполняется. Прервать и выйти?\n"
                "(DISM/CompactOS продолжат работу в фоне до завершения)",
            ):
                return
            self.engine.stop()
        self.destroy()


def run_app(admin: bool) -> int:
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    app = App(admin=admin)
    app.mainloop()
    return 0


if __name__ == "__main__":  # pragma: no cover
    from ..core.admin import is_admin

    sys.exit(run_app(is_admin()))
