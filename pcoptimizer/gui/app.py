"""Главное окно PC Optimizer (CustomTkinter, стиль Cyber-Violet Tech).

GUI работает только в главном потоке. Все тяжёлые операции выполняет
Engine в фоновом потоке, а сюда приходят события через EventBus.queue,
которые забираются методом _poll_events() каждые 100 мс.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Optional

import customtkinter as ctk

from . import theme
from .. import __app_name__, __version__
from ..core import startup as startup_mod
from ..core.admin import IS_WINDOWS, relaunch_as_admin
from ..core.engine import Engine, RunOptions
from ..core.events import EventBus, Level
from ..core.fs import format_size
from ..core.restore import create_restore_point
from ..core.tweaks_backup import TweaksBackup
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
    PRESET_DESCRIPTIONS,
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

C = {
    "bg": theme.BG_ROOT,
    "panel": theme.BG_CARD,
    "card": theme.BG_ELEVATED,
    "border": theme.BORDER_SUBTLE,
    "glow": theme.BORDER_GLOW,
    "text": theme.TEXT_PRIMARY,
    "muted": theme.TEXT_MUTED,
    "tech": theme.TEXT_TECH,
    "accent": theme.ACCENT_PRIMARY,
    "accent_hover": theme.ACCENT_HOVER,
    "accent_soft": "#2E1A5E",
    "select": "#4C1D95",
    "ok": theme.SUCCESS,
    "warn": theme.WARNING,
    "err": theme.DANGER,
    "err_hover": "#E11D48",
    "deep": "#9333EA",
    "deep_hover": "#A855F7",
    "skip": "#6D658A",
    "cmd": "#C084FC",
    "debug": "#635B80",
    "term_bg": "#08070E",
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
TAB_STANDARD = "⚡ Очистка"
TAB_DEEP = "🚀 Оптимизация"
TAB_DISK_CLEAN = "💾 Диски"
TAB_CUSTOM_REMOVE = "🗂 Файлы"
TAB_UNINSTALLER = "📦 Программы"
TAB_STARTUP = "⚙ Автозагрузка"
MAX_LOG_LINES = 6000
FONT_FAMILY = "Segoe UI" if IS_WINDOWS else "DejaVu Sans"
MONO_FAMILY = "Consolas" if IS_WINDOWS else "DejaVu Sans Mono"


def font(size: int = 13, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT_FAMILY, size=size, weight=weight)


def mono_font(size: int = 12, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=MONO_FAMILY, size=size, weight=weight)


def _apply_windows_cyber_frame(window: tk.Misc) -> None:
    """Перекрашивает системный заголовок и рамку окна Windows 11 в Cyber-Violet."""
    if not IS_WINDOWS:
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        dwmapi = ctypes.windll.dwmapi
        # COLORREF формат: 0x00BBGGRR
        caption_color = ctypes.c_int(0x00120A0B)  # #0B0A12
        border_color = ctypes.c_int(0x00ED3A7C)   # #7C3AED
        text_color = ctypes.c_int(0x00FFF0F3)     # #F3F0FF
        dark_mode = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_mode), ctypes.sizeof(dark_mode))
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption_color), ctypes.sizeof(caption_color))
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border_color), ctypes.sizeof(border_color))
        dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(text_color), ctypes.sizeof(text_color))
    except Exception:
        pass


class _SystemTelemetry:
    """Лёгкий считыватель загрузки CPU и RAM через WinAPI без внешних зависимостей."""

    def __init__(self) -> None:
        self._prev_idle: Optional[int] = None
        self._prev_total: Optional[int] = None

    def sample(self) -> tuple[Optional[int], Optional[int]]:
        if not IS_WINDOWS:
            return None, None
        cpu_pct: Optional[int] = None
        ram_pct: Optional[int] = None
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
        except Exception:
            pass

        return cpu_pct, ram_pct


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


def _setup_treeview_style() -> None:
    """Кибер-фиолетовый стиль для нативного ttk.Treeview (аппаратная GDI-отрисовка без лагов)."""
    style = ttk.Style()
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure(
        "Dark.Treeview",
        background=C["bg"],
        foreground=C["text"],
        fieldbackground=C["bg"],
        borderwidth=0,
        relief="flat",
        rowheight=29,
        font=(FONT_FAMILY, 10),
    )
    style.map(
        "Dark.Treeview",
        background=[("selected", C["select"])],
        foreground=[("selected", "#FFFFFF")],
    )
    style.configure(
        "Dark.Treeview.Heading",
        background="#1E1936",
        foreground=C["tech"],
        borderwidth=0,
        relief="flat",
        padding=(8, 7),
        font=(FONT_FAMILY, 10, "bold"),
    )
    style.map(
        "Dark.Treeview.Heading",
        background=[("active", "#29224A")],
        foreground=[("active", "#FFFFFF")],
    )
    style.layout("Dark.Treeview", [("Dark.Treeview.treearea", {"sticky": "nswe"})])
    style.configure(
        "Dark.Vertical.TScrollbar",
        background=C["accent"],
        troughcolor=C["panel"],
        borderwidth=0,
        arrowcolor=C["tech"],
        relief="flat",
    )
    style.map(
        "Dark.Vertical.TScrollbar",
        background=[("active", C["accent_hover"])],
    )


class ModuleRow(ctk.CTkFrame):
    """Карточка модуля: чекбокс, описание, объём."""

    def __init__(self, master: Any, module: BaseModule, accent: str, hover: str) -> None:
        super().__init__(
            master,
            fg_color=C["card"],
            corner_radius=0,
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
            border_color=C["glow"],
            checkbox_width=20,
            checkbox_height=20,
            text_color=C["text"],
        )
        self.check.grid(row=0, column=0, sticky="w", padx=12, pady=(10, 2))

        self.size_label = ctk.CTkLabel(
            self,
            text="—" if module.analyzable else "без анализа",
            font=mono_font(12, "bold"),
            text_color=C["tech"] if module.analyzable else C["muted"],
            width=150,
            anchor="e",
        )
        self.size_label.grid(row=0, column=1, sticky="e", padx=12, pady=(10, 2))

        text = module.description
        if module.warning:
            text += f"\n⚠ {module.warning}"
        self.desc = ctk.CTkLabel(
            self,
            text=text,
            font=font(11),
            text_color=C["muted"],
            anchor="w",
            justify="left",
            wraplength=560,
        )
        self.desc.grid(row=1, column=0, columnspan=2, sticky="w", padx=(44, 12), pady=(0, 10))

    @property
    def selected(self) -> bool:
        return bool(self.var.get())

    def set_state(self, enabled: bool) -> None:
        self.check.configure(state="normal" if enabled else "disabled")

    def set_size(self, text: str, color: Optional[str] = None) -> None:
        self.size_label.configure(text=text, text_color=color or C["text"])


class App(ctk.CTk):
    def __init__(self, admin: bool) -> None:
        super().__init__()
        self.admin = admin
        self.bus = EventBus()
        self.modules = all_modules()
        self.engine = Engine(self.bus, self.modules)
        self.rows: dict[str, ModuleRow] = {}
        self._busy = False
        self._restore_locked = False
        self._restore_user_choice = True
        self._hidden_skips = 0
        self._analysis_group = "standard"
        self._startup_items: list[startup_mod.StartupItem] = []
        self._startup_vars: dict[str, tk.BooleanVar] = {}
        self._startup_by_iid: dict[str, startup_mod.StartupItem] = {}
        self._startup_switches: list[ctk.CTkSwitch] = []
        self._custom_paths: list[str] = []
        self._custom_inspections: dict[str, PathInspection] = {}
        self._custom_selected_path: Optional[str] = None
        self._custom_by_iid: dict[str, str] = {}
        self._custom_row_frames: dict[str, ctk.CTkFrame] = {}
        self._custom_cancel = threading.Event()
        self._uninst_programs: list[InstalledProgram] = []
        self._uninst_filtered: list[InstalledProgram] = []
        self._uninst_selected: Optional[InstalledProgram] = None
        self._uninst_by_iid: dict[str, InstalledProgram] = {}
        self._uninst_row_frames: list[ctk.CTkFrame] = []
        self._uninst_cancel = threading.Event()
        self._tweak_selected: set[str] = set(TWEAK_PRESETS[PRESET_BALANCED])
        self._tweak_statuses: dict[str, str] = {t.id: "unknown" for t in PERF_TWEAKS}
        self._tweak_by_iid: dict[str, str] = {}
        self._tweak_active_id: Optional[str] = PERF_TWEAKS[0].id if PERF_TWEAKS else None
        self._tweak_cancel = threading.Event()
        self._deep_view_mode = "tweaks"
        self._lockable: list[Any] = []
        self._last_win_size: tuple[int, int] = (-1, -1)
        self._last_win_pos: tuple[int, int] = (-1, -1)
        self._move_defer_until: float = 0.0
        self._telemetry = _SystemTelemetry()

        _setup_treeview_style()

        self.title(f"{__app_name__} {__version__}" + ("" if admin else "  —  ограниченный режим"))
        self.geometry("1460x890")
        self.minsize(1280, 750)
        self.configure(fg_color=C["bg"])
        self.grid_columnconfigure(0, weight=11, uniform="cols")
        self.grid_columnconfigure(1, weight=9, uniform="cols")
        self.grid_rowconfigure(2, weight=1)

        _apply_windows_cyber_frame(self)

        self._build_header()
        self._build_admin_banner()
        self._build_left()
        self._build_right()

        self._reload_startup()
        self._reload_uninstaller()
        self._on_tab_change()
        self._on_dry_toggle()
        self._intro()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_events)
        self.after(600, self._update_telemetry_hud)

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

    def _update_telemetry_hud(self) -> None:
        if not self.winfo_exists():
            return
        if time.monotonic() >= self._move_defer_until:
            cpu_pct, ram_pct = self._telemetry.sample()
            cpu_txt = f"{cpu_pct:02d}%" if cpu_pct is not None else "--%"
            ram_txt = f"{ram_pct:02d}%" if ram_pct is not None else "--%"
            self.telemetry_label.configure(text=f"CPU {cpu_txt}  │  RAM {ram_txt}")
        self.after(2000, self._update_telemetry_hud)

    # ================================================================ layout
    def _build_header(self) -> None:
        header = ctk.CTkFrame(
            self,
            fg_color=C["panel"],
            corner_radius=0,
            height=66,
            border_width=1,
            border_color=C["border"],
        )
        header.grid(row=0, column=0, columnspan=2, sticky="ew")
        header.grid_columnconfigure(2, weight=1)

        brand_wrap = ctk.CTkFrame(header, fg_color="transparent")
        brand_wrap.grid(row=0, column=0, padx=(18, 10), pady=12, sticky="w")

        ctk.CTkLabel(
            brand_wrap,
            text="◈ PC OPTIMIZER // CORE",
            font=mono_font(19, "bold"),
            text_color=C["text"],
        ).grid(row=0, column=0, sticky="w")

        ver_badge = ctk.CTkFrame(
            brand_wrap,
            fg_color=C["accent_soft"],
            border_width=1,
            border_color=C["glow"],
            corner_radius=6,
        )
        ver_badge.grid(row=0, column=1, padx=(10, 0), sticky="w")
        ctk.CTkLabel(
            ver_badge,
            text=f"v{__version__} CYBER",
            font=mono_font(10, "bold"),
            text_color=C["tech"],
        ).grid(row=0, column=0, padx=8, pady=2)

        # Живой HUD-монитор CPU / RAM
        hud_pill = ctk.CTkFrame(
            header,
            fg_color=C["term_bg"],
            border_width=1,
            border_color=C["border"],
            corner_radius=6,
        )
        hud_pill.grid(row=0, column=1, padx=8, pady=12, sticky="w")
        self.telemetry_label = ctk.CTkLabel(
            hud_pill,
            text="CPU --%  │  RAM --%",
            font=mono_font(11, "bold"),
            text_color=C["tech"],
        )
        self.telemetry_label.grid(row=0, column=0, padx=12, pady=5)

        self.dry_badge = ctk.CTkLabel(header, text="", font=mono_font(11, "bold"), text_color=C["warn"])
        self.dry_badge.grid(row=0, column=2, padx=10, sticky="e")

        self.dry_var = tk.BooleanVar(value=not self.admin)
        self.dry_switch = ctk.CTkSwitch(
            header,
            text="Симуляция (Dry-Run)",
            variable=self.dry_var,
            command=self._on_dry_toggle,
            font=font(12, "bold"),
            fg_color=C["card"],
            button_color=C["tech"],
            button_hover_color="#FFFFFF",
            progress_color=C["warn"],
            text_color=C["text"],
        )
        self.dry_switch.grid(row=0, column=3, padx=12)
        self._lockable.append(self.dry_switch)

        badge_text, badge_color, badge_bg = (
            ("● ADMIN ACCESS", C["ok"], "#0D2B22")
            if self.admin
            else ("● USER MODE", C["err"], "#31101C")
        )
        role_pill = ctk.CTkFrame(
            header,
            fg_color=badge_bg,
            border_width=1,
            border_color=badge_color,
            corner_radius=6,
        )
        role_pill.grid(row=0, column=4, padx=(4, 18), pady=12)
        ctk.CTkLabel(
            role_pill,
            text=badge_text,
            font=mono_font(11, "bold"),
            text_color=badge_color,
        ).grid(row=0, column=0, padx=10, pady=5)

    def _build_admin_banner(self) -> None:
        if self.admin:
            return
        banner = ctk.CTkFrame(self, fg_color="#2A0F1D", border_color=C["err"], border_width=1, corner_radius=8)
        banner.grid(row=1, column=0, columnspan=2, sticky="ew", padx=16, pady=(10, 0))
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
            wraplength=950,
        ).grid(row=0, column=0, sticky="w", padx=14, pady=10)
        ctk.CTkButton(
            banner,
            text="Перезапустить от имени администратора",
            font=font(12, "bold"),
            fg_color=C["err"],
            hover_color=C["err_hover"],
            command=self._restart_as_admin,
        ).grid(row=0, column=1, padx=14, pady=10)

    def _build_left(self) -> None:
        left = ctk.CTkFrame(self, fg_color="transparent")
        left.grid(row=2, column=0, sticky="nsew", padx=(16, 8), pady=12)
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(0, weight=1)

        self.tabs = ctk.CTkTabview(
            left,
            fg_color=C["panel"],
            border_width=1,
            border_color=C["border"],
            segmented_button_fg_color=C["term_bg"],
            segmented_button_unselected_color=C["card"],
            segmented_button_unselected_hover_color="#25203D",
            segmented_button_selected_color=C["accent"],
            segmented_button_selected_hover_color=C["accent_hover"],
            text_color=C["text"],
            command=self._on_tab_change,
            corner_radius=10,
        )
        self.tabs._segmented_button.configure(font=font(12, "bold"))
        self.tabs.grid(row=0, column=0, sticky="nsew")
        self._build_standard_tab(self.tabs.add(TAB_STANDARD))
        self._build_deep_tab(self.tabs.add(TAB_DEEP))
        self._build_disk_clean_tab(self.tabs.add(TAB_DISK_CLEAN))
        self._build_custom_remove_tab(self.tabs.add(TAB_CUSTOM_REMOVE))
        self._build_uninstaller_tab(self.tabs.add(TAB_UNINSTALLER))
        self._build_startup_tab(self.tabs.add(TAB_STARTUP))

        # --- безопасность: точка восстановления ---
        safety = ctk.CTkFrame(
            left,
            fg_color=C["panel"],
            border_width=1,
            border_color=C["border"],
            corner_radius=10,
        )
        safety.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        safety.grid_columnconfigure(0, weight=1)

        self.restore_var = tk.BooleanVar(value=True)
        self.restore_cb = ctk.CTkCheckBox(
            safety,
            text="Создать точку восстановления перед запуском",
            variable=self.restore_var,
            font=font(13, "bold"),
            fg_color=C["ok"],
            hover_color=C["ok"],
            border_color=C["glow"],
            text_color=C["text"],
            text_color_disabled=C["text"],
        )
        self.restore_cb.grid(row=0, column=0, sticky="w", padx=14, pady=(12, 2))
        self.restore_note = ctk.CTkLabel(
            safety,
            text="",
            font=font(11),
            text_color=C["warn"],
            anchor="w",
            justify="left",
            wraplength=580,
        )
        self.restore_note.grid(row=1, column=0, sticky="w", padx=44)

        self.bypass_var = tk.BooleanVar(value=True)
        self.bypass_cb = ctk.CTkCheckBox(
            safety,
            variable=self.bypass_var,
            font=font(12),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["border"],
            text_color=C["muted"],
            text="Временно снять лимит Windows «1 точка в 24 ч» (параметр реестра затем восстанавливается)",
        )
        self.bypass_cb.grid(row=2, column=0, sticky="w", padx=14, pady=(4, 12))
        self._lockable.append(self.bypass_cb)

    def _action_bar(self, parent: Any, row: int) -> ctk.CTkFrame:
        bar = ctk.CTkFrame(parent, fg_color="transparent")
        bar.grid(row=row, column=0, sticky="ew", pady=(8, 2))
        bar.grid_columnconfigure(1, weight=1)
        return bar

    def _module_list(self, parent: Any, group: str, accent: str, hover: str, row: int) -> None:
        scroll = ctk.CTkScrollableFrame(
            parent,
            fg_color="transparent",
            corner_radius=0,
            scrollbar_button_color=C["accent"],
            scrollbar_button_hover_color=C["accent_hover"],
        )
        scroll.grid(row=row, column=0, sticky="nsew")
        scroll.grid_columnconfigure(0, weight=1)
        _debounce_scrollable(scroll)
        for module in (m for m in self.modules if m.group == group and m.key != "disk_cleaner"):
            card = ModuleRow(scroll, module, accent, hover)
            card.grid(sticky="ew", pady=4, padx=2)
            self.rows[module.key] = card

    def _build_standard_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)
        self._module_list(tab, "standard", C["accent"], C["accent_hover"], 0)

        self.temp_age_var = tk.BooleanVar(value=True)
        cb = ctk.CTkCheckBox(
            tab,
            variable=self.temp_age_var,
            font=font(12),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["border"],
            text_color=C["muted"],
            text="Не трогать файлы TEMP моложе 24 ч (защита идущих установок)",
        )
        cb.grid(row=1, column=0, sticky="w", padx=4, pady=(6, 0))
        self._lockable.append(cb)

        bar = self._action_bar(tab, 2)
        self.std_total = ctk.CTkLabel(bar, text="Найдено: —", font=mono_font(12, "bold"), text_color=C["tech"])
        self.std_total.grid(row=0, column=0, sticky="w", padx=4)
        b1 = ctk.CTkButton(
            bar,
            text="Анализ",
            width=130,
            height=38,
            font=font(13, "bold"),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["glow"],
            text_color=C["tech"],
            command=lambda: self._start_analysis("standard"),
        )
        b1.grid(row=0, column=2, padx=6)
        self.std_run_btn = ctk.CTkButton(
            bar,
            text="Очистить",
            width=170,
            height=38,
            font=font(13, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            command=lambda: self._start_execute("standard"),
        )
        self.std_run_btn.grid(row=0, column=3, padx=(0, 4))
        self._lockable += [b1, self.std_run_btn]

    def _build_deep_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        header = tk.Frame(tab, bg=C["panel"])
        header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        header.grid_columnconfigure(0, weight=1)

        self.tweak_preset_var = tk.StringVar(value=PRESET_BALANCED)
        self.tweak_preset_seg = ctk.CTkSegmentedButton(
            header,
            values=list(PRESET_NAMES),
            variable=self.tweak_preset_var,
            command=self._on_tweak_preset_change,
            font=font(12, "bold"),
            fg_color=C["term_bg"],
            unselected_color=C["card"],
            unselected_hover_color="#25203D",
            selected_color=C["deep"],
            selected_hover_color=C["deep_hover"],
        )
        self.tweak_preset_seg.grid(row=0, column=0, sticky="w", padx=(2, 8), pady=(2, 2))
        self._lockable.append(self.tweak_preset_seg)

        self.deep_mode_btn = ctk.CTkButton(
            header,
            text="DISM / Кэш →",
            width=124,
            height=30,
            font=font(11, "bold"),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["glow"],
            text_color=C["tech"],
            command=self._toggle_deep_view,
        )
        self.deep_mode_btn.grid(row=0, column=1, sticky="e", padx=(0, 2), pady=(2, 2))
        self._lockable.append(self.deep_mode_btn)

        self.tweak_summary_label = ctk.CTkLabel(
            header,
            text="",
            font=font(11),
            text_color=C["muted"],
            anchor="w",
            justify="left",
            wraplength=660,
        )
        self.tweak_summary_label.grid(row=1, column=0, columnspan=2, sticky="w", padx=4, pady=(2, 2))

        # ---- Панель 1: Центр оптимизации быстродействия (твики на ttk.Treeview) ----
        self._tweaks_panel = tk.Frame(tab, bg=C["panel"])
        self._tweaks_panel.grid(row=1, column=0, sticky="nsew")
        self._tweaks_panel.grid_columnconfigure(0, weight=1)
        self._tweaks_panel.grid_rowconfigure(0, weight=1)

        tree_wrap = tk.Frame(self._tweaks_panel, bg=C["bg"], highlightthickness=1, highlightbackground=C["border"])
        tree_wrap.grid(row=0, column=0, sticky="nsew")
        tree_wrap.grid_columnconfigure(0, weight=1)
        tree_wrap.grid_rowconfigure(0, weight=1)

        self.tweaks_tree = ttk.Treeview(
            tree_wrap,
            columns=("check", "title", "level", "status"),
            show="headings",
            selectmode="browse",
            style="Dark.Treeview",
        )
        self.tweaks_tree.heading("check", text="Вкл", anchor="center")
        self.tweaks_tree.heading("title", text="Параметр оптимизации", anchor="w")
        self.tweaks_tree.heading("level", text="Уровень", anchor="center")
        self.tweaks_tree.heading("status", text="Статус", anchor="center")
        self.tweaks_tree.column("check", width=44, minwidth=44, anchor="center", stretch=False)
        self.tweaks_tree.column("title", width=360, minwidth=190, anchor="w", stretch=True)
        self.tweaks_tree.column("level", width=110, minwidth=90, anchor="center", stretch=False)
        self.tweaks_tree.column("status", width=124, minwidth=95, anchor="center", stretch=False)

        self.tweaks_tree.tag_configure(
            "category", background="#1C1633", foreground=C["tech"], font=(FONT_FAMILY, 10, "bold")
        )
        self.tweaks_tree.tag_configure("safe", foreground=TWEAK_LEVEL_META["safe"]["color"])
        self.tweaks_tree.tag_configure("moderate", foreground=TWEAK_LEVEL_META["moderate"]["color"])
        self.tweaks_tree.tag_configure("aggressive", foreground=TWEAK_LEVEL_META["aggressive"]["color"])
        self.tweaks_tree.tag_configure("extreme", foreground=TWEAK_LEVEL_META["extreme"]["color"])

        self.tweaks_tree.bind("<<TreeviewSelect>>", self._on_tweak_select)
        self.tweaks_tree.bind("<ButtonRelease-1>", self._on_tweak_click)
        self.tweaks_tree.bind("<Double-Button-1>", self._on_tweak_double_click)
        self.tweaks_tree.bind("<space>", self._on_tweak_space_key)

        tweaks_vsb = ttk.Scrollbar(
            tree_wrap, orient="vertical", command=self.tweaks_tree.yview, style="Dark.Vertical.TScrollbar"
        )
        self.tweaks_tree.configure(yscrollcommand=tweaks_vsb.set)
        self.tweaks_tree.grid(row=0, column=0, sticky="nsew")
        tweaks_vsb.grid(row=0, column=1, sticky="ns")

        # Нижний HUD-блок подробного описания выбранного твика
        detail = tk.Frame(self._tweaks_panel, bg=C["card"], highlightthickness=1, highlightbackground=C["border"])
        detail.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        detail.grid_columnconfigure(0, weight=1)

        detail_head = tk.Frame(detail, bg=C["card"])
        detail_head.grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 2))
        detail_head.grid_columnconfigure(0, weight=1)

        self.tweak_detail_title = tk.Label(
            detail_head, text="", bg=C["card"], fg=C["text"], font=(FONT_FAMILY, 11, "bold"), anchor="w"
        )
        self.tweak_detail_title.grid(row=0, column=0, sticky="w")

        self.tweak_detail_meta = tk.Label(
            detail_head, text="", bg=C["card"], fg=C["muted"], font=(MONO_FAMILY, 9, "bold"), anchor="e"
        )
        self.tweak_detail_meta.grid(row=0, column=1, sticky="e", padx=(8, 0))

        self.tweak_detail_desc = tk.Label(
            detail,
            text="",
            bg=C["card"],
            fg=C["muted"],
            font=(FONT_FAMILY, 9),
            anchor="w",
            justify="left",
            wraplength=640,
        )
        self.tweak_detail_desc.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 8))

        tweak_bar = tk.Frame(self._tweaks_panel, bg=C["panel"])
        tweak_bar.grid(row=2, column=0, sticky="ew", pady=(8, 2))
        tweak_bar.grid_columnconfigure(1, weight=1)

        self.tweak_analyze_btn = ctk.CTkButton(
            tweak_bar,
            text="Анализ статуса",
            width=164,
            height=38,
            font=font(12, "bold"),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["glow"],
            text_color=C["tech"],
            command=self._start_tweak_analysis,
        )
        self.tweak_analyze_btn.grid(row=0, column=0, sticky="w", padx=(0, 6))

        self.tweak_restore_btn = ctk.CTkButton(
            tweak_bar,
            text="Откатить изменения",
            width=164,
            height=38,
            font=font(12, "bold"),
            fg_color=C["card"],
            hover_color="#31101C",
            border_width=1,
            border_color=C["err"],
            text_color="#FDA4AF",
            command=self._start_tweak_restore,
        )
        self.tweak_restore_btn.grid(row=0, column=2, padx=6)

        self.deep_run_btn = ctk.CTkButton(
            tweak_bar,
            text="Применить оптимизацию",
            width=225,
            height=38,
            font=font(12, "bold"),
            fg_color=C["deep"],
            hover_color=C["deep_hover"],
            command=self._start_tweak_apply,
        )
        self.deep_run_btn.grid(row=0, column=3, padx=(0, 2))
        self._lockable += [self.tweak_analyze_btn, self.tweak_restore_btn, self.deep_run_btn]

        # ---- Панель 2: Классическое обслуживание (DISM, логи, кэш шейдеров, CompactOS, телеметрия) ----
        self._maint_panel = tk.Frame(tab, bg=C["panel"])
        self._maint_panel.grid_columnconfigure(0, weight=1)
        self._maint_panel.grid_rowconfigure(0, weight=1)

        maint_frame = ctk.CTkFrame(
            self._maint_panel, fg_color="transparent", border_color=C["deep"], border_width=1, corner_radius=8
        )
        maint_frame.grid(row=0, column=0, sticky="nsew")
        maint_frame.grid_columnconfigure(0, weight=1)
        maint_frame.grid_rowconfigure(1, weight=1)

        warn = ctk.CTkFrame(
            maint_frame,
            fg_color="#28163A",
            border_width=1,
            border_color=C["deep"],
            corner_radius=6,
        )
        warn.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 4))
        ctk.CTkLabel(
            warn,
            font=font(12),
            text_color=C["tech"],
            justify="left",
            anchor="w",
            wraplength=640,
            text=(
                "⚠ Глубокое обслуживание может занять от 5 до 60+ минут (DISM и CompactOS особенно долгие). "
                "Не выключайте и не перезагружайте компьютер до завершения. "
                "Точка восстановления создаётся обязательно."
            ),
        ).grid(row=0, column=0, sticky="w", padx=12, pady=10)

        self._module_list(maint_frame, "deep", C["deep"], C["deep_hover"], 1)

        bar = ctk.CTkFrame(self._maint_panel, fg_color="transparent")
        bar.grid(row=1, column=0, sticky="ew", pady=(8, 2))
        bar.grid_columnconfigure(1, weight=1)
        self.deep_total = ctk.CTkLabel(bar, text="Найдено: —", font=mono_font(12, "bold"), text_color=C["tech"])
        self.deep_total.grid(row=0, column=0, sticky="w", padx=4)
        b1 = ctk.CTkButton(
            bar,
            text="Анализ",
            width=130,
            height=38,
            font=font(13, "bold"),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["deep"],
            text_color=C["tech"],
            command=lambda: self._start_analysis("deep"),
        )
        b1.grid(row=0, column=2, padx=6)
        self._maint_run_btn = ctk.CTkButton(
            bar,
            text="Запустить обслуживание",
            width=220,
            height=38,
            font=font(13, "bold"),
            fg_color=C["deep"],
            hover_color=C["deep_hover"],
            command=lambda: self._start_execute("deep"),
        )
        self._maint_run_btn.grid(row=0, column=3, padx=(0, 4))
        self._lockable += [b1, self._maint_run_btn]

        self._render_tweaks_tree()
        self._update_tweak_summary()
        self._update_tweak_detail(self._tweak_active_id)

    def _build_disk_clean_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)

        scroll = ctk.CTkScrollableFrame(
            tab,
            fg_color="transparent",
            corner_radius=0,
            scrollbar_button_color=C["accent"],
            scrollbar_button_hover_color=C["accent_hover"],
        )
        scroll.grid(row=0, column=0, sticky="nsew")
        scroll.grid_columnconfigure(0, weight=1)
        _debounce_scrollable(scroll)

        drives_frame = ctk.CTkFrame(
            scroll, fg_color=C["card"], corner_radius=0, border_width=1, border_color=C["border"]
        )
        drives_frame.grid(row=0, column=0, sticky="ew", pady=(0, 10), padx=2)
        drives_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(drives_frame, text="Выбор логических дисков:", font=font(13, "bold"), text_color=C["tech"]).grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 6)
        )

        self.drive_vars: dict[str, tk.BooleanVar] = {}
        try:
            disks = get_logical_disks()
        except Exception:
            disks = []

        if not disks:
            ctk.CTkLabel(drives_frame, text="Диски не найдены.", font=font(12), text_color=C["muted"]).grid(
                row=1, column=0, sticky="w", padx=12, pady=6
            )
        else:
            for idx, disk in enumerate(disks):
                d_frame = ctk.CTkFrame(drives_frame, fg_color="transparent")
                d_frame.grid(row=idx + 1, column=0, sticky="ew", padx=12, pady=4)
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
                    border_color=C["glow"],
                    text_color=C["text"],
                )
                cb.grid(row=0, column=0, sticky="w")
                self._lockable.append(cb)

                used = disk.total - disk.free
                pct = (used / disk.total) if disk.total > 0 else 0
                space_text = f"Свободно: {format_size(disk.free)} из {format_size(disk.total)} ({pct * 100:.1f}%)"
                ctk.CTkLabel(d_frame, text=space_text, font=mono_font(11), text_color=C["muted"]).grid(
                    row=0, column=1, sticky="e", padx=10
                )

        cat_frame = ctk.CTkFrame(
            scroll, fg_color=C["card"], corner_radius=0, border_width=1, border_color=C["border"]
        )
        cat_frame.grid(row=1, column=0, sticky="ew", pady=(0, 10), padx=2)
        cat_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            cat_frame, text="Категории файлов для очистки:", font=font(13, "bold"), text_color=C["tech"]
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 6))

        self.clean_temp_var = tk.BooleanVar(value=True)
        cb_temp = ctk.CTkCheckBox(
            cat_frame,
            text="Временные файлы (.tmp, .temp, .bak, .old, папки Temp)",
            variable=self.clean_temp_var,
            font=font(12),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["glow"],
            text_color=C["text"],
        )
        cb_temp.grid(row=1, column=0, sticky="w", padx=14, pady=2)
        self._lockable.append(cb_temp)

        self.clean_cache_var = tk.BooleanVar(value=True)
        cb_cache = ctk.CTkCheckBox(
            cat_frame,
            text="Кэш (папки Cache, Caches, GPUCache, ShaderCache)",
            variable=self.clean_cache_var,
            font=font(12),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["glow"],
            text_color=C["text"],
        )
        cb_cache.grid(row=2, column=0, sticky="w", padx=14, pady=2)
        self._lockable.append(cb_cache)

        self.clean_logs_var = tk.BooleanVar(value=True)
        cb_logs = ctk.CTkCheckBox(
            cat_frame,
            text="Логи и дампы (.log, .etl, .dmp, папки Logs)",
            variable=self.clean_logs_var,
            font=font(12),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["glow"],
            text_color=C["text"],
        )
        cb_logs.grid(row=3, column=0, sticky="w", padx=14, pady=2)
        self._lockable.append(cb_logs)

        self.clean_empty_folders_var = tk.BooleanVar(value=True)
        cb_empty = ctk.CTkCheckBox(
            cat_frame,
            text="Удалять пустые папки после очистки",
            variable=self.clean_empty_folders_var,
            font=font(12),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["glow"],
            text_color=C["text"],
        )
        cb_empty.grid(row=4, column=0, sticky="w", padx=14, pady=2)
        self._lockable.append(cb_empty)

        self.clean_large_files_var = tk.BooleanVar(value=False)
        cb_large = ctk.CTkCheckBox(
            cat_frame,
            text="Крупные старые файлы",
            variable=self.clean_large_files_var,
            font=font(12),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["glow"],
            text_color=C["text"],
        )
        cb_large.grid(row=5, column=0, sticky="w", padx=14, pady=2)
        self._lockable.append(cb_large)

        large_sub = ctk.CTkFrame(cat_frame, fg_color="transparent")
        large_sub.grid(row=6, column=0, sticky="ew", padx=34, pady=(2, 10))

        ctk.CTkLabel(large_sub, text="Мин. размер (МБ):", font=font(11), text_color=C["muted"]).grid(
            row=0, column=0, sticky="w", padx=(0, 4)
        )
        self.large_size_entry = ctk.CTkEntry(
            large_sub,
            width=80,
            height=28,
            font=mono_font(12),
            fg_color=C["term_bg"],
            border_color=C["border"],
            text_color=C["text"],
        )
        self.large_size_entry.insert(0, "100")
        self.large_size_entry.grid(row=0, column=1, sticky="w", padx=(0, 16))
        self._lockable.append(self.large_size_entry)

        ctk.CTkLabel(large_sub, text="Мин. возраст (дней):", font=font(11), text_color=C["muted"]).grid(
            row=0, column=2, sticky="w", padx=(0, 4)
        )
        self.large_age_entry = ctk.CTkEntry(
            large_sub,
            width=80,
            height=28,
            font=mono_font(12),
            fg_color=C["term_bg"],
            border_color=C["border"],
            text_color=C["text"],
        )
        self.large_age_entry.insert(0, "30")
        self.large_age_entry.grid(row=0, column=3, sticky="w")
        self._lockable.append(self.large_age_entry)

        ex_frame = ctk.CTkFrame(
            scroll, fg_color=C["card"], corner_radius=0, border_width=1, border_color=C["border"]
        )
        ex_frame.grid(row=2, column=0, sticky="ew", pady=(0, 10), padx=2)
        ex_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            ex_frame,
            text="Пользовательские исключения (по путям или маскам, по одной на строку):",
            font=font(12, "bold"),
            text_color=C["tech"],
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 4))
        self.excludes_textbox = ctk.CTkTextbox(
            ex_frame,
            height=70,
            font=mono_font(11),
            fg_color=C["term_bg"],
            text_color=C["text"],
            corner_radius=6,
            border_width=1,
            border_color=C["border"],
        )
        self.excludes_textbox.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 12))
        self._lockable.append(self.excludes_textbox)

        bar = self._action_bar(tab, 1)
        self.disk_clean_total = ctk.CTkLabel(bar, text="Найдено: —", font=mono_font(12, "bold"), text_color=C["tech"])
        self.disk_clean_total.grid(row=0, column=0, sticky="w", padx=4)

        b1 = ctk.CTkButton(
            bar,
            text="Анализ",
            width=130,
            height=38,
            font=font(13, "bold"),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["glow"],
            text_color=C["tech"],
            command=self._start_disk_clean_analysis,
        )
        b1.grid(row=0, column=2, padx=6)
        self.disk_clean_run_btn = ctk.CTkButton(
            bar,
            text="Очистить",
            width=170,
            height=38,
            font=font(13, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            command=self._start_disk_clean_execute,
        )
        self.disk_clean_run_btn.grid(row=0, column=3, padx=(0, 4))
        self._lockable += [b1, self.disk_clean_run_btn]

    def _build_custom_remove_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        top = ctk.CTkFrame(tab, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        top.grid_columnconfigure(4, weight=1)

        btn_files = ctk.CTkButton(
            top,
            text="Добавить файлы...",
            width=140,
            height=34,
            font=font(12, "bold"),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["glow"],
            text_color=C["tech"],
            command=self._custom_add_files,
        )
        btn_files.grid(row=0, column=0, padx=(0, 6))
        btn_dir = ctk.CTkButton(
            top,
            text="Добавить папку...",
            width=140,
            height=34,
            font=font(12, "bold"),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["glow"],
            text_color=C["tech"],
            command=self._custom_add_dir,
        )
        btn_dir.grid(row=0, column=1, padx=(0, 6))
        btn_rm = ctk.CTkButton(
            top,
            text="Убрать из списка",
            width=135,
            height=34,
            font=font(12),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["border"],
            command=self._custom_remove_selected,
        )
        btn_rm.grid(row=0, column=2, padx=(0, 6))
        btn_clr = ctk.CTkButton(
            top,
            text="Очистить список",
            width=130,
            height=34,
            font=font(12),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["border"],
            command=self._custom_clear_list,
        )
        btn_clr.grid(row=0, column=3)
        self._lockable += [btn_files, btn_dir, btn_rm, btn_clr]

        tree_wrap = tk.Frame(tab, bg=C["bg"], highlightthickness=1, highlightbackground=C["border"])
        tree_wrap.grid(row=1, column=0, sticky="nsew")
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
        self.custom_tree.column("path", width=360, minwidth=180, anchor="w", stretch=True)
        self.custom_tree.column("kind", width=150, minwidth=90, anchor="w", stretch=False)
        self.custom_tree.column("size", width=110, minwidth=80, anchor="e", stretch=False)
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

        mode_row = ctk.CTkFrame(tab, fg_color="transparent")
        mode_row.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        ctk.CTkLabel(mode_row, text="Способ удаления:", font=font(12), text_color=C["muted"]).grid(
            row=0, column=0, sticky="w", padx=(4, 10)
        )
        self.custom_mode_var = tk.StringVar(value="В корзину")
        self.custom_mode_seg = ctk.CTkSegmentedButton(
            mode_row,
            values=["В корзину", "Безвозвратно"],
            variable=self.custom_mode_var,
            font=font(12, "bold"),
            fg_color=C["term_bg"],
            unselected_color=C["card"],
            unselected_hover_color="#25203D",
            selected_color=C["accent"],
            selected_hover_color=C["accent_hover"],
        )
        self.custom_mode_seg.grid(row=0, column=1, sticky="w")
        self._lockable.append(self.custom_mode_seg)

        bar = self._action_bar(tab, 3)
        self.custom_total = ctk.CTkLabel(bar, text="Выбрано: 0 (0 Б)", font=mono_font(12, "bold"), text_color=C["tech"])
        self.custom_total.grid(row=0, column=0, sticky="w", padx=4)
        self.custom_run_btn = ctk.CTkButton(
            bar,
            text="Удалить выбранное",
            width=200,
            height=38,
            font=font(13, "bold"),
            fg_color=C["err"],
            hover_color=C["err_hover"],
            command=self._start_custom_remove,
        )
        self.custom_run_btn.grid(row=0, column=3, padx=(0, 4))
        self._lockable.append(self.custom_run_btn)
        self._render_custom_list()

    def _build_uninstaller_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        top = ctk.CTkFrame(tab, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        top.grid_columnconfigure(0, weight=1)

        self.uninst_search_var = tk.StringVar(value="")
        self.uninst_search_var.trace_add("write", lambda *_: self._filter_uninstaller_list())
        search_entry = ctk.CTkEntry(
            top,
            textvariable=self.uninst_search_var,
            height=34,
            font=font(12),
            fg_color=C["term_bg"],
            border_color=C["border"],
            text_color=C["text"],
            placeholder_text="Поиск по названию или издателю...",
            placeholder_text_color=C["muted"],
        )
        search_entry.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        btn_refresh = ctk.CTkButton(
            top,
            text="Обновить список",
            width=150,
            height=34,
            font=font(12, "bold"),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["glow"],
            text_color=C["tech"],
            command=self._reload_uninstaller,
        )
        btn_refresh.grid(row=0, column=1)
        self._lockable += [search_entry, btn_refresh]

        list_wrap = tk.Frame(tab, bg=C["bg"], highlightthickness=1, highlightbackground=C["border"])
        list_wrap.grid(row=1, column=0, sticky="nsew")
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
        self.uninst_tree.column("name", width=260, minwidth=140, anchor="w", stretch=True)
        self.uninst_tree.column("publisher", width=170, minwidth=100, anchor="w", stretch=True)
        self.uninst_tree.column("version", width=95, minwidth=65, anchor="w", stretch=False)
        self.uninst_tree.column("size", width=90, minwidth=70, anchor="e", stretch=False)
        self.uninst_tree.bind("<<TreeviewSelect>>", self._on_uninst_tree_select)

        uninst_vsb = ttk.Scrollbar(
            list_wrap, orient="vertical", command=self.uninst_tree.yview, style="Dark.Vertical.TScrollbar"
        )
        self.uninst_tree.configure(yscrollcommand=uninst_vsb.set)
        self.uninst_tree.grid(row=0, column=0, sticky="nsew")
        uninst_vsb.grid(row=0, column=1, sticky="ns")

        self.uninst_quiet_var = tk.BooleanVar(value=False)
        quiet_cb = ctk.CTkCheckBox(
            tab,
            text="Тихое удаление (если поддерживается)",
            variable=self.uninst_quiet_var,
            font=font(12),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["border"],
            text_color=C["muted"],
        )
        quiet_cb.grid(row=2, column=0, sticky="w", padx=4, pady=(6, 0))
        self._lockable.append(quiet_cb)

        bar = self._action_bar(tab, 3)
        self.uninst_info = ctk.CTkLabel(bar, text="Загрузка…", font=mono_font(12, "bold"), text_color=C["tech"])
        self.uninst_info.grid(row=0, column=0, sticky="w", padx=4)
        self.uninst_run_btn = ctk.CTkButton(
            bar,
            text="Удалить программу",
            width=200,
            height=38,
            font=font(13, "bold"),
            fg_color=C["err"],
            hover_color=C["err_hover"],
            command=self._start_uninstall,
        )
        self.uninst_run_btn.grid(row=0, column=3, padx=(0, 4))
        self._lockable.append(self.uninst_run_btn)

    def _build_startup_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        ctk.CTkLabel(
            tab,
            font=font(11),
            text_color=C["muted"],
            justify="left",
            anchor="w",
            wraplength=640,
            text=(
                "Элементы автозагрузки из реестра (HKCU/HKLM ...\\Run). Отключение выполняется так же, как в "
                "Диспетчере задач (StartupApproved) — записи не удаляются и могут быть включены обратно. "
                "«Влияние» — оценка по размеру исполняемого файла."
            ),
        ).grid(row=0, column=0, sticky="w", padx=4, pady=(0, 6))
        startup_wrap = tk.Frame(tab, bg=C["bg"], highlightthickness=1, highlightbackground=C["border"])
        startup_wrap.grid(row=1, column=0, sticky="nsew")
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
        self.startup_tree.column("enabled", width=46, minwidth=46, anchor="center", stretch=False)
        self.startup_tree.column("name", width=165, minwidth=110, anchor="w", stretch=False)
        self.startup_tree.column("impact", width=105, minwidth=80, anchor="w", stretch=False)
        self.startup_tree.column("size", width=85, minwidth=65, anchor="e", stretch=False)
        self.startup_tree.column("location", width=240, minwidth=120, anchor="w", stretch=True)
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
        self.startup_info.grid(row=0, column=0, sticky="w", padx=4)
        b1 = ctk.CTkButton(
            bar,
            text="Обновить",
            width=130,
            height=38,
            font=font(13, "bold"),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["glow"],
            text_color=C["tech"],
            command=self._reload_startup,
        )
        b1.grid(row=0, column=2, padx=6)
        self.startup_apply_btn = ctk.CTkButton(
            bar,
            text="Применить изменения",
            width=200,
            height=38,
            font=font(13, "bold"),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            command=self._apply_startup,
        )
        self.startup_apply_btn.grid(row=0, column=3, padx=(0, 4))
        self._lockable += [b1, self.startup_apply_btn]

    def _build_right(self) -> None:
        right = ctk.CTkFrame(
            self,
            fg_color=C["panel"],
            border_width=1,
            border_color=C["border"],
            corner_radius=10,
        )
        right.grid(row=2, column=1, sticky="nsew", padx=(8, 16), pady=12)
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(2, weight=1)

        status_bar = ctk.CTkFrame(right, fg_color="transparent")
        status_bar.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))
        status_bar.grid_columnconfigure(0, weight=1)
        self.status_label = ctk.CTkLabel(
            status_bar,
            text="▸ Готово к работе",
            font=mono_font(12, "bold"),
            text_color=C["tech"],
            anchor="w",
        )
        self.status_label.grid(row=0, column=0, sticky="ew")
        self.stop_btn = ctk.CTkButton(
            status_bar,
            text="Стоп",
            width=90,
            height=30,
            font=font(12, "bold"),
            fg_color=C["card"],
            hover_color=C["err_hover"],
            border_width=1,
            border_color=C["border"],
            state="disabled",
            command=self._stop,
        )
        self.stop_btn.grid(row=0, column=1, padx=(8, 0))
        self.progress = ctk.CTkProgressBar(
            right,
            height=10,
            fg_color="#1F1B33",
            progress_color=C["accent_hover"],
            mode="determinate",
        )
        self.progress.grid(row=1, column=0, sticky="new", padx=14, pady=(0, 8))
        self.progress.set(0)
        self._indeterminate = False

        self.log_box = ctk.CTkTextbox(
            right,
            font=mono_font(12),
            fg_color=C["term_bg"],
            text_color=C["text"],
            wrap="word",
            corner_radius=8,
            border_width=1,
            border_color=C["border"],
            scrollbar_button_color=C["accent"],
            scrollbar_button_hover_color=C["accent_hover"],
        )
        self.log_box.grid(row=2, column=0, sticky="nsew", padx=14)
        for level, color in LOG_COLORS.items():
            self.log_box.tag_config(level, foreground=color)
        self.log_box.tag_config("time", foreground="#5A527A")
        self.log_box.configure(state="disabled")

        tools = ctk.CTkFrame(right, fg_color="transparent")
        tools.grid(row=3, column=0, sticky="ew", padx=14, pady=6)
        tools.grid_columnconfigure(1, weight=1)
        self.show_skips_var = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            tools,
            text="Показывать пропущенные файлы",
            variable=self.show_skips_var,
            font=font(11),
            fg_color=C["accent"],
            hover_color=C["accent_hover"],
            border_color=C["border"],
            text_color=C["muted"],
            checkbox_width=18,
            checkbox_height=18,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            tools,
            text="Очистить лог",
            width=110,
            height=28,
            font=font(11),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["border"],
            command=self._clear_log,
        ).grid(row=0, column=2, padx=4)
        ctk.CTkButton(
            tools,
            text="Файл лога",
            width=110,
            height=28,
            font=font(11),
            fg_color=C["card"],
            hover_color="#25203D",
            border_width=1,
            border_color=C["border"],
            command=self._open_log_file,
        ).grid(row=0, column=3)

        summary = ctk.CTkFrame(
            right,
            fg_color=C["card"],
            border_width=1,
            border_color=C["glow"],
            corner_radius=8,
        )
        summary.grid(row=4, column=0, sticky="ew", padx=14, pady=(4, 14))
        summary.grid_columnconfigure(0, weight=1)
        self.summary_label = ctk.CTkLabel(
            summary,
            text="Освобождено места: 0 Б  |  Оптимизировано модулей: 0",
            font=mono_font(14, "bold"),
            text_color=C["ok"],
            anchor="w",
            justify="left",
            wraplength=500,
        )
        self.summary_label.grid(row=0, column=0, sticky="w", padx=14, pady=(10, 2))
        self.summary_sub = ctk.CTkLabel(
            summary,
            text="Совет: начните с «Анализ» или включите симуляцию.",
            font=font(11),
            text_color=C["muted"],
            anchor="w",
            justify="left",
            wraplength=500,
        )
        self.summary_sub.grid(row=1, column=0, sticky="w", padx=14, pady=(0, 10))

    # ================================================================ state
    def _intro(self) -> None:
        self.bus.log(
            f"{__app_name__} {__version__} [CYBER-VIOLET CORE]. Права администратора: {'да' if self.admin else 'нет'}.",
            Level.HEAD,
        )
        if not IS_WINDOWS:
            self.bus.log("Внимание: программа предназначена для Windows. Системные функции недоступны.", Level.WARN)
        if self.bus.log_file:
            self.bus.log(f"Подробный лог: {self.bus.log_file}", Level.DEBUG)

    def _on_dry_toggle(self) -> None:
        dry = self.dry_var.get()
        self.dry_badge.configure(text="[DRY-RUN ACTIVE]" if dry else "")
        self.std_run_btn.configure(text="Симулировать очистку" if dry else "Очистить")
        self.deep_run_btn.configure(text="Симулировать оптимизацию" if dry else "Применить оптимизацию")
        if hasattr(self, "_maint_run_btn"):
            self._maint_run_btn.configure(text="Симулировать обслуживание" if dry else "Запустить обслуживание")
        self.disk_clean_run_btn.configure(text="Симулировать очистку" if dry else "Очистить")
        self.custom_run_btn.configure(text="Симулировать удаление" if dry else "Удалить выбранное")
        self.uninst_run_btn.configure(text="Симулировать удаление" if dry else "Удалить программу")
        self.startup_apply_btn.configure(text="Симулировать изменения" if dry else "Применить изменения")

    def _on_tab_change(self) -> None:
        """На вкладках, изменяющих систему, точка восстановления обязательна."""
        locked = self.tabs.get() in (TAB_DEEP, TAB_STARTUP, TAB_DISK_CLEAN, TAB_UNINSTALLER)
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
            disk_clean_config=self._get_disk_clean_config() if self.tabs.get() == TAB_DISK_CLEAN else None,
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
            self.rows[key].set_size("…", C["muted"])
        self._hidden_skips = 0
        self._analysis_group = group
        self._set_busy(True, "Анализ…")
        self.engine.start_analysis(keys, self._run_options(mandatory=False))

    def _start_disk_clean_analysis(self) -> None:
        keys = ["disk_cleaner"]
        self.disk_clean_total.configure(text="Найдено: …", text_color=C["muted"])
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
                self.rows[key].set_size("ожидание…", C["muted"])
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
                values=("", f"▸ {cat_title}  ({cat_selected}/{len(cat_tweaks)})", "", ""),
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
                    values=(mark, f"  {tweak.title}", f"● {lvl_meta['label']}", st_txt),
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

    def _update_tweak_detail(self, tweak_id: Optional[str]) -> None:
        tweak = PERF_TWEAKS_BY_ID.get(tweak_id or "")
        if tweak is None:
            self.tweak_detail_title.configure(text="Выберите твик в списке")
            self.tweak_detail_meta.configure(text="", fg=C["muted"])
            self.tweak_detail_desc.configure(
                text="Нажмите на любой пункт выше, чтобы увидеть описание эффекта и уровень риска."
            )
            return
        lvl = TWEAK_LEVEL_META[tweak.level]
        st_key = self._tweak_statuses.get(tweak.id, "unknown")
        st_label = TWEAK_STATUS_LABELS.get(st_key, st_key)
        reboot = "  •  ⟳ Перезагрузка" if tweak.requires_reboot else ""
        self.tweak_detail_title.configure(text=tweak.title)
        self.tweak_detail_meta.configure(text=f"● {lvl['label']}  |  {st_label}{reboot}", fg=lvl["color"])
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

    def _create_restore_point_for_tweaks(self, dry: bool) -> bool:
        if dry or not self.restore_var.get():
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

    def _start_tweak_apply(self) -> None:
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
        if not dry:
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
                self.custom_total.configure(text="Выбрано: 0 (0 Б)", text_color=C["muted"])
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
                text_color=C["tech"] if allowed_count else C["muted"],
            )

    def _inspect_custom_paths_async(self, paths: list[str]) -> None:
        def worker() -> None:
            results = inspect_paths(paths)
            self.bus.queue.put(("custom_inspected", {"results": results}))

        threading.Thread(target=worker, daemon=True).start()

    def _maybe_create_restore_point(self, description: str, dry: bool) -> bool:
        if dry or not self.restore_var.get():
            return True
        try:
            from ..core import restore as restore_mod
        except ImportError:
            self.bus.log("Модуль создания точек восстановления недоступен.", Level.WARN)
            return True
        fn = getattr(restore_mod, "create_restore_point", None)
        if not callable(fn):
            return True
        self.bus.log(f"Создание точки восстановления: {description}…", Level.HEAD)
        try:
            res = fn(description)
        except TypeError:
            try:
                res = fn()
            except Exception as exc:
                self.bus.log(f"Ошибка точки восстановления: {exc}", Level.ERROR)
                return False
        except Exception as exc:
            self.bus.log(f"Ошибка точки восстановления: {exc}", Level.ERROR)
            return False
        if isinstance(res, tuple):
            ok = bool(res[0])
            msg = str(res[1]) if len(res) > 1 else ""
            self.bus.log(
                msg or ("Точка восстановления создана." if ok else "Не удалось создать точку восстановления."),
                Level.OK if ok else Level.ERROR,
            )
            return ok
        return bool(res) if res is not None else True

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
        self.uninst_info.configure(text="Загрузка списка программ…", text_color=C["muted"])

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

        if not self._uninst_filtered:
            self.uninst_info.configure(text=f"Показано: 0 из {len(self._uninst_programs)}", text_color=C["muted"])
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
        _apply_windows_cyber_frame(dlg)

        ctk.CTkLabel(
            dlg,
            text=f"После удаления «{prog.name}» найдены возможные остаточные папки ({len(paths)}).\n"
                 "Отметьте только те, которые хотите удалить:",
            font=font(13, "bold"),
            text_color=C["text"],
            justify="left",
            anchor="w",
            wraplength=640,
        ).grid(row=0, column=0, sticky="w", padx=16, pady=(14, 8))

        scroll = ctk.CTkScrollableFrame(
            dlg,
            fg_color=C["panel"],
            corner_radius=0,
            scrollbar_button_color=C["accent"],
            scrollbar_button_hover_color=C["accent_hover"],
        )
        scroll.grid(row=1, column=0, sticky="nsew", padx=16, pady=4)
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
            )
            cb.grid(row=idx, column=0, sticky="w", padx=10, pady=4)

        btn_bar = ctk.CTkFrame(dlg, fg_color="transparent")
        btn_bar.grid(row=2, column=0, sticky="ew", padx=16, pady=12)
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
            font=font(12),
            fg_color=C["card"],
            hover_color="#25203D",
            command=dlg.destroy,
        ).grid(row=0, column=1, padx=(0, 8))
        ctk.CTkButton(
            btn_bar,
            text="Удалить выбранные остатки",
            width=220,
            height=36,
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
                row.set_size(format_size(data["bytes"]), C["tech"] if data["bytes"] else C["muted"])
            elif data["key"] == "disk_cleaner":
                self.disk_clean_total.configure(
                    text=f"Найдено: {format_size(data['bytes'])} ({data['files']} объектов)",
                    text_color=C["tech"] if data["bytes"] else C["muted"],
                )
        elif kind == "module_done":
            row = self.rows.get(data["key"])
            if row:
                color = C["ok"] if data.get("success") else C["warn"]
                label = "готово" if not data["freed"] else f"− {format_size(data['freed'])}"
                row.set_size(label if data.get("success") else "с ошибками", color)
        elif kind == "startup_reload":
            self._reload_startup()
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
            applied_n = sum(1 for s in self._tweak_statuses.values() if s == "applied")
            self._set_progress(1.0, f"Анализ завершён: применено {applied_n} из {len(self._tweak_statuses)}")
            self._set_busy(False)
            self.summary_sub.configure(
                text=f"Твики оптимизации: применено {applied_n} из {len(self._tweak_statuses)}."
            )
        elif kind == "tweaks_done":
            if data.get("statuses"):
                self._tweak_statuses = data["statuses"]
                self._render_tweaks_tree()
                self._update_tweak_detail(self._tweak_active_id)
            self._set_busy(False)
            if data.get("aborted"):
                self._set_progress(0.0, "Операция отменена — ошибка точки восстановления")
                return
            res = data.get("result")
            self._set_progress(1.0, "Готово")
            if res is not None:
                self.summary_sub.configure(text=res.message)
                messagebox.showinfo(__app_name__, res.message)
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

    def _on_done(self, data: dict[str, Any]) -> None:
        self._set_progress(1.0 if not data.get("aborted") else 0.0, None)
        self._set_busy(False)
        mode = data.get("mode")
        freed = format_size(data.get("freed", 0))
        skipped = data.get("skipped", 0)
        hidden = f" (скрыто в окне: {self._hidden_skips}, см. файл лога)" if self._hidden_skips else ""

        if mode == "analysis":
            text = f"Найдено: {freed}"
            if self._analysis_group == "disk_clean":
                self.disk_clean_total.configure(text=text, text_color=C["tech"])
            else:
                (self.deep_total if self._analysis_group == "deep" else self.std_total).configure(
                    text=text, text_color=C["tech"]
                )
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

        prefix = "[Симуляция] Можно освободить" if data.get("dry_run") else "Освобождено места"
        self.summary_label.configure(
            text=f"{prefix}: {freed}  |  Оптимизировано модулей: {data.get('modules_ok', 0)}",
            text_color=C["warn"] if data.get("dry_run") else C["ok"],
        )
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