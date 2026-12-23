"""Главное окно PC Optimizer (CustomTkinter, тёмная тема).

GUI работает только в главном потоке. Все тяжёлые операции выполняет
Engine в фоновом потоке, а сюда приходят события через EventBus.queue,
которые забираются методом _poll_events() каждые 80 мс.
"""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import tkinter as tk
from tkinter import messagebox
from typing import Any, Optional

import customtkinter as ctk

from .. import __app_name__, __version__
from ..core import startup as startup_mod
from ..core.admin import IS_WINDOWS, relaunch_as_admin
from ..core.engine import Engine, RunOptions
from ..core.events import EventBus, Level
from ..core.fs import format_size
from ..modules import BaseModule, all_modules
from ..modules.disk_cleaner import get_logical_disks, DiskCleanConfig

C = {
    "bg": "#0f1115", "panel": "#171a21", "card": "#1e222b", "border": "#2a2f3a",
    "text": "#e6e8ee", "muted": "#8b93a7", "accent": "#3b82f6", "accent_hover": "#2563eb",
    "ok": "#22c55e", "warn": "#f59e0b", "err": "#ef4444", "err_hover": "#dc2626",
    "deep": "#f97316", "deep_hover": "#ea580c", "skip": "#6b7280", "cmd": "#a78bfa", "debug": "#64748b",
}
LOG_COLORS = {
    Level.INFO: C["text"], Level.OK: C["ok"], Level.WARN: C["warn"], Level.ERROR: C["err"],
    Level.SKIP: C["skip"], Level.CMD: C["cmd"], Level.DEBUG: C["debug"], Level.HEAD: C["accent"],
}
TAB_STANDARD = "Стандартная очистка"
TAB_DEEP = "Глубокая оптимизация"
TAB_DISK_CLEAN = "Очистка дисков"
TAB_STARTUP = "Автозагрузка"
MAX_LOG_LINES = 6000
FONT_FAMILY = "Segoe UI" if IS_WINDOWS else "DejaVu Sans"
MONO_FAMILY = "Consolas" if IS_WINDOWS else "DejaVu Sans Mono"


def font(size: int = 13, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT_FAMILY, size=size, weight=weight)


class ModuleRow(ctk.CTkFrame):
    """Карточка модуля: чекбокс, описание, объём."""

    def __init__(self, master: Any, module: BaseModule, accent: str, hover: str) -> None:
        super().__init__(master, fg_color=C["card"], corner_radius=10)
        self.module = module
        self.var = tk.BooleanVar(value=module.default_enabled)
        self.grid_columnconfigure(0, weight=1)

        self.check = ctk.CTkCheckBox(self, text=module.title, variable=self.var, font=font(13, "bold"),
                                     fg_color=accent, hover_color=hover, checkbox_width=20,
                                     checkbox_height=20, text_color=C["text"])
        self.check.grid(row=0, column=0, sticky="w", padx=12, pady=(10, 2))

        self.size_label = ctk.CTkLabel(self, text="—" if module.analyzable else "без анализа",
                                       font=font(12, "bold"), text_color=C["muted"], width=150, anchor="e")
        self.size_label.grid(row=0, column=1, sticky="e", padx=12, pady=(10, 2))

        text = module.description
        if module.warning:
            text += f"\n⚠ {module.warning}"
        self.desc = ctk.CTkLabel(self, text=text, font=font(11), text_color=C["muted"], anchor="w",
                                 justify="left", wraplength=560)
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
        self._analysis_group = "standard"  # чья вкладка ждёт итог анализа
        self._startup_items: list[startup_mod.StartupItem] = []
        self._startup_vars: dict[str, tk.BooleanVar] = {}
        self._startup_switches: list[ctk.CTkSwitch] = []
        self._lockable: list[Any] = []  # виджеты, блокируемые во время работы

        self.title(f"{__app_name__} {__version__}" + ("" if admin else "  —  ограниченный режим"))
        self.geometry("1320x860")
        self.minsize(1150, 720)
        self.configure(fg_color=C["bg"])
        self.grid_columnconfigure(0, weight=11, uniform="cols")
        self.grid_columnconfigure(1, weight=9, uniform="cols")
        self.grid_rowconfigure(2, weight=1)

        self._build_header()
        self._build_admin_banner()
        self._build_left()
        self._build_right()

        self._reload_startup()
        self._on_tab_change()
        self._on_dry_toggle()
        self._intro()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(80, self._poll_events)

    # ================================================================ layout
    def _build_header(self) -> None:
        header = ctk.CTkFrame(self, fg_color=C["panel"], corner_radius=0, height=64)
        header.grid(row=0, column=0, columnspan=2, sticky="ew")
        header.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(header, text=__app_name__, font=font(22, "bold"), text_color=C["text"]).grid(
            row=0, column=0, padx=(20, 8), pady=14, sticky="w")
        ctk.CTkLabel(header, text="безопасная очистка и оптимизация Windows", font=font(12),
                     text_color=C["muted"]).grid(row=0, column=1, sticky="w")

        self.dry_badge = ctk.CTkLabel(header, text="", font=font(12, "bold"), text_color=C["warn"])
        self.dry_badge.grid(row=0, column=2, padx=10)

        self.dry_var = tk.BooleanVar(value=not self.admin)
        self.dry_switch = ctk.CTkSwitch(header, text="Симуляция (Dry-Run)", variable=self.dry_var,
                                        command=self._on_dry_toggle, font=font(13, "bold"),
                                        progress_color=C["warn"], text_color=C["text"])
        self.dry_switch.grid(row=0, column=3, padx=14)
        self._lockable.append(self.dry_switch)

        badge_text, badge_color = ("Администратор", C["ok"]) if self.admin else ("Без прав администратора", C["err"])
        ctk.CTkLabel(header, text=f"● {badge_text}", font=font(12, "bold"), text_color=badge_color).grid(
            row=0, column=4, padx=(6, 20))

    def _build_admin_banner(self) -> None:
        if self.admin:
            return
        banner = ctk.CTkFrame(self, fg_color="#3b1219", border_color=C["err"], border_width=1, corner_radius=8)
        banner.grid(row=1, column=0, columnspan=2, sticky="ew", padx=16, pady=(10, 0))
        banner.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            banner, font=font(12), text_color=C["text"], justify="left", anchor="w",
            text=("Программа запущена без прав администратора. Доступны только анализ и режим симуляции: "
                  "очистка системных папок, DISM, точка восстановления и изменения автозагрузки требуют повышения прав."),
            wraplength=950,
        ).grid(row=0, column=0, sticky="w", padx=14, pady=10)
        ctk.CTkButton(banner, text="Перезапустить от имени администратора", font=font(12, "bold"),
                      fg_color=C["err"], hover_color=C["err_hover"], command=self._restart_as_admin).grid(
            row=0, column=1, padx=14, pady=10)

    def _build_left(self) -> None:
        left = ctk.CTkFrame(self, fg_color="transparent")
        left.grid(row=2, column=0, sticky="nsew", padx=(16, 8), pady=12)
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(0, weight=1)

        self.tabs = ctk.CTkTabview(left, fg_color=C["panel"], segmented_button_fg_color=C["card"],
                                   segmented_button_selected_color=C["accent"],
                                   segmented_button_selected_hover_color=C["accent_hover"],
                                   command=self._on_tab_change, corner_radius=12)
        self.tabs.grid(row=0, column=0, sticky="nsew")
        self._build_standard_tab(self.tabs.add(TAB_STANDARD))
        self._build_deep_tab(self.tabs.add(TAB_DEEP))
        self._build_disk_clean_tab(self.tabs.add(TAB_DISK_CLEAN))
        self._build_startup_tab(self.tabs.add(TAB_STARTUP))

        # --- безопасность: точка восстановления ---
        safety = ctk.CTkFrame(left, fg_color=C["panel"], corner_radius=12)
        safety.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        safety.grid_columnconfigure(0, weight=1)

        self.restore_var = tk.BooleanVar(value=True)
        self.restore_cb = ctk.CTkCheckBox(safety, text="Создать точку восстановления перед запуском",
                                          variable=self.restore_var, font=font(13, "bold"),
                                          fg_color=C["ok"], hover_color=C["ok"], text_color=C["text"],
                                          text_color_disabled=C["text"])
        self.restore_cb.grid(row=0, column=0, sticky="w", padx=14, pady=(12, 2))
        self.restore_note = ctk.CTkLabel(safety, text="", font=font(11), text_color=C["warn"], anchor="w",
                                         justify="left", wraplength=580)
        self.restore_note.grid(row=1, column=0, sticky="w", padx=44)

        self.bypass_var = tk.BooleanVar(value=True)
        self.bypass_cb = ctk.CTkCheckBox(
            safety, variable=self.bypass_var, font=font(12), text_color=C["muted"],
            text="Временно снять лимит Windows «1 точка в 24 ч» (параметр реестра затем восстанавливается)")
        self.bypass_cb.grid(row=2, column=0, sticky="w", padx=14, pady=(4, 12))
        self._lockable.append(self.bypass_cb)

    def _action_bar(self, parent: Any, row: int) -> ctk.CTkFrame:
        bar = ctk.CTkFrame(parent, fg_color="transparent")
        bar.grid(row=row, column=0, sticky="ew", pady=(8, 2))
        bar.grid_columnconfigure(1, weight=1)
        return bar

    def _module_list(self, parent: Any, group: str, accent: str, hover: str, row: int) -> None:
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.grid(row=row, column=0, sticky="nsew")
        scroll.grid_columnconfigure(0, weight=1)
        for module in (m for m in self.modules if m.group == group and m.key != "disk_cleaner"):
            card = ModuleRow(scroll, module, accent, hover)
            card.grid(sticky="ew", pady=4, padx=2)
            self.rows[module.key] = card

    def _build_standard_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)
        self._module_list(tab, "standard", C["accent"], C["accent_hover"], 0)

        self.temp_age_var = tk.BooleanVar(value=True)
        cb = ctk.CTkCheckBox(tab, variable=self.temp_age_var, font=font(12), text_color=C["muted"],
                             text="Не трогать файлы TEMP моложе 24 ч (защита идущих установок)")
        cb.grid(row=1, column=0, sticky="w", padx=4, pady=(6, 0))
        self._lockable.append(cb)

        bar = self._action_bar(tab, 2)
        self.std_total = ctk.CTkLabel(bar, text="Найдено: —", font=font(13, "bold"), text_color=C["muted"])
        self.std_total.grid(row=0, column=0, sticky="w", padx=4)
        b1 = ctk.CTkButton(bar, text="Анализ", width=130, height=38, font=font(13, "bold"),
                           fg_color=C["card"], hover_color=C["border"], border_width=1, border_color=C["accent"],
                           command=lambda: self._start_analysis("standard"))
        b1.grid(row=0, column=2, padx=6)
        self.std_run_btn = ctk.CTkButton(bar, text="Очистить", width=170, height=38, font=font(13, "bold"),
                                         fg_color=C["accent"], hover_color=C["accent_hover"],
                                         command=lambda: self._start_execute("standard"))
        self.std_run_btn.grid(row=0, column=3, padx=(0, 4))
        self._lockable += [b1, self.std_run_btn]

    def _build_deep_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)
        frame = ctk.CTkFrame(tab, fg_color="transparent", border_color=C["deep"], border_width=2, corner_radius=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.grid_columnconfigure(0, weight=1)
        frame.grid_rowconfigure(1, weight=1)

        warn = ctk.CTkFrame(frame, fg_color="#3a2410", corner_radius=8)
        warn.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 4))
        ctk.CTkLabel(
            warn, font=font(12), text_color="#fed7aa", justify="left", anchor="w", wraplength=640,
            text=("⚠ Глубокая оптимизация может занять от 5 до 60+ минут (DISM и CompactOS особенно долгие). "
                  "Не выключайте и не перезагружайте компьютер до завершения. "
                  "Точка восстановления создаётся обязательно."),
        ).grid(row=0, column=0, sticky="w", padx=12, pady=10)

        self._module_list(frame, "deep", C["deep"], C["deep_hover"], 1)

        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.grid(row=1, column=0, sticky="ew", pady=(8, 2))
        bar.grid_columnconfigure(1, weight=1)
        self.deep_total = ctk.CTkLabel(bar, text="Найдено: —", font=font(13, "bold"), text_color=C["muted"])
        self.deep_total.grid(row=0, column=0, sticky="w", padx=4)
        b1 = ctk.CTkButton(bar, text="Анализ", width=130, height=38, font=font(13, "bold"),
                           fg_color=C["card"], hover_color=C["border"], border_width=1, border_color=C["deep"],
                           command=lambda: self._start_analysis("deep"))
        b1.grid(row=0, column=2, padx=6)
        self.deep_run_btn = ctk.CTkButton(bar, text="Запустить оптимизацию", width=220, height=38,
                                          font=font(13, "bold"), fg_color=C["deep"], hover_color=C["deep_hover"],
                                          command=lambda: self._start_execute("deep"))
        self.deep_run_btn.grid(row=0, column=3, padx=(0, 4))
        self._lockable += [b1, self.deep_run_btn]

    def _build_disk_clean_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)

        scroll = ctk.CTkScrollableFrame(tab, fg_color="transparent")
        scroll.grid(row=0, column=0, sticky="nsew")
        scroll.grid_columnconfigure(0, weight=1)

        # 1. Drives section
        drives_frame = ctk.CTkFrame(scroll, fg_color=C["card"], corner_radius=10)
        drives_frame.grid(row=0, column=0, sticky="ew", pady=(0, 10), padx=2)
        drives_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(drives_frame, text="Выбор логических дисков:", font=font(13, "bold"), text_color=C["text"]).grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 6))

        self.drive_vars: dict[str, tk.BooleanVar] = {}
        try:
            disks = get_logical_disks()
        except Exception:
            disks = []

        if not disks:
            ctk.CTkLabel(drives_frame, text="Диски не найдены.", font=font(12), text_color=C["muted"]).grid(
                row=1, column=0, sticky="w", padx=12, pady=6)
        else:
            for idx, disk in enumerate(disks):
                d_frame = ctk.CTkFrame(drives_frame, fg_color="transparent")
                d_frame.grid(row=idx + 1, column=0, sticky="ew", padx=12, pady=4)
                d_frame.grid_columnconfigure(1, weight=1)

                var = tk.BooleanVar(value=disk.letter.upper().startswith("C"))
                self.drive_vars[disk.letter] = var

                cb = ctk.CTkCheckBox(d_frame, text=f"Диск {disk.letter} ({disk.label})" if disk.label else f"Диск {disk.letter}",
                                     variable=var, font=font(12, "bold"), fg_color=C["accent"], hover_color=C["accent_hover"],
                                     text_color=C["text"])
                cb.grid(row=0, column=0, sticky="w")
                self._lockable.append(cb)

                used = disk.total - disk.free
                pct = (used / disk.total) if disk.total > 0 else 0
                space_text = f"Свободно: {format_size(disk.free)} из {format_size(disk.total)} ({pct * 100:.1f}%)"
                ctk.CTkLabel(d_frame, text=space_text, font=font(11), text_color=C["muted"]).grid(row=0, column=1, sticky="e", padx=10)

        # 2. Categories section
        cat_frame = ctk.CTkFrame(scroll, fg_color=C["card"], corner_radius=10)
        cat_frame.grid(row=1, column=0, sticky="ew", pady=(0, 10), padx=2)
        cat_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(cat_frame, text="Категории файлов для очистки:", font=font(13, "bold"), text_color=C["text"]).grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 6))

        self.clean_temp_var = tk.BooleanVar(value=True)
        cb_temp = ctk.CTkCheckBox(cat_frame, text="Временные файлы (.tmp, .temp, .bak, .old, папки Temp)", variable=self.clean_temp_var, font=font(12), text_color=C["text"])
        cb_temp.grid(row=1, column=0, sticky="w", padx=14, pady=2)
        self._lockable.append(cb_temp)

        self.clean_cache_var = tk.BooleanVar(value=True)
        cb_cache = ctk.CTkCheckBox(cat_frame, text="Кэш (папки Cache, Caches, GPUCache, ShaderCache)", variable=self.clean_cache_var, font=font(12), text_color=C["text"])
        cb_cache.grid(row=2, column=0, sticky="w", padx=14, pady=2)
        self._lockable.append(cb_cache)

        self.clean_logs_var = tk.BooleanVar(value=True)
        cb_logs = ctk.CTkCheckBox(cat_frame, text="Логи и дампы (.log, .etl, .dmp, папки Logs)", variable=self.clean_logs_var, font=font(12), text_color=C["text"])
        cb_logs.grid(row=3, column=0, sticky="w", padx=14, pady=2)
        self._lockable.append(cb_logs)

        self.clean_empty_folders_var = tk.BooleanVar(value=True)
        cb_empty = ctk.CTkCheckBox(cat_frame, text="Удалять пустые папки после очистки", variable=self.clean_empty_folders_var, font=font(12), text_color=C["text"])
        cb_empty.grid(row=4, column=0, sticky="w", padx=14, pady=2)
        self._lockable.append(cb_empty)

        self.clean_large_files_var = tk.BooleanVar(value=False)
        cb_large = ctk.CTkCheckBox(cat_frame, text="Крупные старые файлы", variable=self.clean_large_files_var, font=font(12), text_color=C["text"])
        cb_large.grid(row=5, column=0, sticky="w", padx=14, pady=2)
        self._lockable.append(cb_large)

        large_sub = ctk.CTkFrame(cat_frame, fg_color="transparent")
        large_sub.grid(row=6, column=0, sticky="ew", padx=34, pady=(2, 10))

        ctk.CTkLabel(large_sub, text="Мин. размер (МБ):", font=font(11), text_color=C["muted"]).grid(row=0, column=0, sticky="w", padx=(0, 4))
        self.large_size_entry = ctk.CTkEntry(large_sub, width=80, height=28, font=font(12))
        self.large_size_entry.insert(0, "100")
        self.large_size_entry.grid(row=0, column=1, sticky="w", padx=(0, 16))
        self._lockable.append(self.large_size_entry)

        ctk.CTkLabel(large_sub, text="Мин. возраст (дней):", font=font(11), text_color=C["muted"]).grid(row=0, column=2, sticky="w", padx=(0, 4))
        self.large_age_entry = ctk.CTkEntry(large_sub, width=80, height=28, font=font(12))
        self.large_age_entry.insert(0, "30")
        self.large_age_entry.grid(row=0, column=3, sticky="w")
        self._lockable.append(self.large_age_entry)

        # 3. Excludes section
        ex_frame = ctk.CTkFrame(scroll, fg_color=C["card"], corner_radius=10)
        ex_frame.grid(row=2, column=0, sticky="ew", pady=(0, 10), padx=2)
        ex_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(ex_frame, text="Пользовательские исключения (по путям или маскам, по одной на строку):", font=font(12, "bold"), text_color=C["text"]).grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 4))
        self.excludes_textbox = ctk.CTkTextbox(ex_frame, height=70, font=ctk.CTkFont(family=MONO_FAMILY, size=11),
                                             fg_color="#0b0d11", text_color=C["text"], corner_radius=6, border_width=1, border_color=C["border"])
        self.excludes_textbox.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 12))
        self._lockable.append(self.excludes_textbox)

        bar = self._action_bar(tab, 1)
        self.disk_clean_total = ctk.CTkLabel(bar, text="Найдено: —", font=font(13, "bold"), text_color=C["muted"])
        self.disk_clean_total.grid(row=0, column=0, sticky="w", padx=4)

        b1 = ctk.CTkButton(bar, text="Анализ", width=130, height=38, font=font(13, "bold"),
                           fg_color=C["card"], hover_color=C["border"], border_width=1, border_color=C["accent"],
                           command=self._start_disk_clean_analysis)
        b1.grid(row=0, column=2, padx=6)
        self.disk_clean_run_btn = ctk.CTkButton(bar, text="Очистить", width=170, height=38, font=font(13, "bold"),
                                                fg_color=C["accent"], hover_color=C["accent_hover"],
                                                command=self._start_disk_clean_execute)
        self.disk_clean_run_btn.grid(row=0, column=3, padx=(0, 4))
        self._lockable += [b1, self.disk_clean_run_btn]

    def _build_startup_tab(self, tab: Any) -> None:
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        ctk.CTkLabel(
            tab, font=font(11), text_color=C["muted"], justify="left", anchor="w", wraplength=640,
            text=("Элементы автозагрузки из реестра (HKCU/HKLM ...\\Run). Отключение выполняется так же, как в "
                  "Диспетчере задач (StartupApproved) — записи не удаляются и могут быть включены обратно. "
                  "«Влияние» — оценка по размеру исполняемого файла."),
        ).grid(row=0, column=0, sticky="w", padx=4, pady=(0, 6))
        self.startup_list = ctk.CTkScrollableFrame(tab, fg_color="transparent")
        self.startup_list.grid(row=1, column=0, sticky="nsew")
        self.startup_list.grid_columnconfigure(0, weight=1)

        bar = self._action_bar(tab, 2)
        self.startup_info = ctk.CTkLabel(bar, text="", font=font(13, "bold"), text_color=C["muted"])
        self.startup_info.grid(row=0, column=0, sticky="w", padx=4)
        b1 = ctk.CTkButton(bar, text="Обновить", width=130, height=38, font=font(13, "bold"),
                           fg_color=C["card"], hover_color=C["border"], border_width=1, border_color=C["accent"],
                           command=self._reload_startup)
        b1.grid(row=0, column=2, padx=6)
        self.startup_apply_btn = ctk.CTkButton(bar, text="Применить изменения", width=200, height=38,
                                               font=font(13, "bold"), fg_color=C["accent"],
                                               hover_color=C["accent_hover"], command=self._apply_startup)
        self.startup_apply_btn.grid(row=0, column=3, padx=(0, 4))
        self._lockable += [b1, self.startup_apply_btn]

    def _build_right(self) -> None:
        right = ctk.CTkFrame(self, fg_color=C["panel"], corner_radius=12)
        right.grid(row=2, column=1, sticky="nsew", padx=(8, 16), pady=12)
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(2, weight=1)

        status_bar = ctk.CTkFrame(right, fg_color="transparent")
        status_bar.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))
        status_bar.grid_columnconfigure(0, weight=1)
        self.status_label = ctk.CTkLabel(status_bar, text="Готово к работе", font=font(13, "bold"),
                                         text_color=C["text"], anchor="w")
        self.status_label.grid(row=0, column=0, sticky="ew")
        self.stop_btn = ctk.CTkButton(status_bar, text="Стоп", width=90, height=30, font=font(13, "bold"),
                                      fg_color=C["card"], hover_color=C["err_hover"], state="disabled",
                                      command=self._stop)
        self.stop_btn.grid(row=0, column=1, padx=(8, 0))
        self.progress = ctk.CTkProgressBar(right, height=12, progress_color=C["accent"], mode="determinate")
        self.progress.grid(row=1, column=0, sticky="new", padx=14, pady=(0, 8))
        self.progress.set(0)
        self._indeterminate = False

        self.log_box = ctk.CTkTextbox(right, font=ctk.CTkFont(family=MONO_FAMILY, size=12), fg_color="#0b0d11",
                                      text_color=C["text"], wrap="word", corner_radius=8, border_width=1,
                                      border_color=C["border"])
        self.log_box.grid(row=2, column=0, sticky="nsew", padx=14)
        for level, color in LOG_COLORS.items():
            self.log_box.tag_config(level, foreground=color)
        self.log_box.tag_config("time", foreground="#4b5563")
        self.log_box.configure(state="disabled")

        tools = ctk.CTkFrame(right, fg_color="transparent")
        tools.grid(row=3, column=0, sticky="ew", padx=14, pady=6)
        tools.grid_columnconfigure(1, weight=1)
        self.show_skips_var = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(tools, text="Показывать пропущенные файлы", variable=self.show_skips_var,
                        font=font(11), text_color=C["muted"], checkbox_width=18, checkbox_height=18).grid(
            row=0, column=0, sticky="w")
        ctk.CTkButton(tools, text="Очистить лог", width=110, height=28, font=font(11), fg_color=C["card"],
                      hover_color=C["border"], command=self._clear_log).grid(row=0, column=2, padx=4)
        ctk.CTkButton(tools, text="Файл лога", width=110, height=28, font=font(11), fg_color=C["card"],
                      hover_color=C["border"], command=self._open_log_file).grid(row=0, column=3)

        summary = ctk.CTkFrame(right, fg_color=C["card"], corner_radius=10)
        summary.grid(row=4, column=0, sticky="ew", padx=14, pady=(4, 14))
        summary.grid_columnconfigure(0, weight=1)
        self.summary_label = ctk.CTkLabel(summary, text="Освобождено места: 0 Б  |  Оптимизировано модулей: 0",
                                          font=font(15, "bold"), text_color=C["ok"], anchor="w",
                                          justify="left", wraplength=500)
        self.summary_label.grid(row=0, column=0, sticky="w", padx=14, pady=(10, 0))
        self.summary_sub = ctk.CTkLabel(summary, text="Совет: начните с «Анализ» или включите симуляцию.",
                                        font=font(11), text_color=C["muted"], anchor="w",
                                        justify="left", wraplength=500)
        self.summary_sub.grid(row=1, column=0, sticky="w", padx=14, pady=(0, 10))

    # ================================================================ state
    def _intro(self) -> None:
        self.bus.log(f"{__app_name__} {__version__}. Права администратора: {'да' if self.admin else 'нет'}.",
                     Level.HEAD)
        if not IS_WINDOWS:
            self.bus.log("Внимание: программа предназначена для Windows. Системные функции недоступны.", Level.WARN)
        if self.bus.log_file:
            self.bus.log(f"Подробный лог: {self.bus.log_file}", Level.DEBUG)

    def _on_dry_toggle(self) -> None:
        dry = self.dry_var.get()
        self.dry_badge.configure(text="РЕЖИМ СИМУЛЯЦИИ — изменения не вносятся" if dry else "")
        self.std_run_btn.configure(text="Симулировать очистку" if dry else "Очистить")
        self.deep_run_btn.configure(text="Симулировать оптимизацию" if dry else "Запустить оптимизацию")
        self.disk_clean_run_btn.configure(text="Симулировать очистку" if dry else "Очистить")
        self.startup_apply_btn.configure(text="Симулировать изменения" if dry else "Применить изменения")

    def _on_tab_change(self) -> None:
        """На вкладках, изменяющих систему, точка восстановления обязательна."""
        locked = self.tabs.get() in (TAB_DEEP, TAB_STARTUP, TAB_DISK_CLEAN)
        if locked and not self._restore_locked:
            self._restore_user_choice = bool(self.restore_var.get())
            self.restore_var.set(True)
            self.restore_note.configure(
                text="Заблокировано: для глубокой оптимизации, очистки дисков и изменения автозагрузки точка восстановления "
                     "обязательна — это единственный надёжный способ отката системных изменений.")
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
        for row in self.rows.values():
            row.set_state(not busy)
        for switch in self._startup_switches:
            switch.configure(state=state)
        self.stop_btn.configure(state="normal" if busy else "disabled",
                                fg_color=C["err"] if busy else C["card"])
        self._apply_restore_state()
        if status:
            self.status_label.configure(text=status)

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
            messagebox.showerror(__app_name__, "Для реальной очистки нужны права администратора.\n"
                                               "Перезапустите программу от имени администратора или включите симуляцию.")
            return
        deep = group == "deep"
        if not dry:
            titles = "\n".join(f"  • {self.engine.modules[k].title}" for k in keys)
            restore = ("Перед началом будет создана точка восстановления."
                       if (self.restore_var.get() or deep) else "ВНИМАНИЕ: точка восстановления НЕ будет создана!")
            extra = ("\n\nОперации могут занять до часа. Не выключайте компьютер." if deep else "")
            if not messagebox.askyesno("Подтверждение",
                                       f"Будут выполнены модули:\n{titles}\n\n{restore}{extra}\n\nПродолжить?",
                                       icon="warning"):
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
            messagebox.showerror(__app_name__, "Для реальной очистки дисков нужны права администратора.\n"
                                               "Перезапустите программу от имени администратора или включите симуляцию.")
            return
        if not dry:
            restore = ("Перед началом будет создана точка восстановления."
                       if self.restore_var.get() else "ВНИМАНИЕ: точка восстановления НЕ будет создана!")
            if not messagebox.askyesno("Подтверждение",
                                       f"Будет выполнена выборочная очистка логических дисков.\n\n{restore}\n\nПродолжить?",
                                       icon="warning"):
                return
        self._hidden_skips = 0
        self._set_busy(True, "Симуляция очистки…" if dry else "Очистка дисков…")
        self.engine.start_execution(keys, self._run_options(mandatory=True))

    def _apply_startup(self) -> None:
        changes = [(item, bool(self._startup_vars[item.uid].get())) for item in self._startup_items
                   if bool(self._startup_vars[item.uid].get()) != item.enabled]
        if not changes:
            messagebox.showinfo(__app_name__, "Нет изменений для применения.")
            return
        dry = bool(self.dry_var.get())
        if not dry and not self.admin:
            messagebox.showerror(__app_name__, "Для изменения автозагрузки нужны права администратора.")
            return
        if not dry:
            lines = "\n".join(f"  • {i.name}: {'включить' if on else 'отключить'}" for i, on in changes)
            if not messagebox.askyesno("Подтверждение",
                                       f"{lines}\n\nПеред изменением будет создана точка восстановления. Продолжить?"):
                return
        self._set_busy(True, "Изменение автозагрузки…")
        self.engine.start_startup_apply(changes, self._run_options(mandatory=True))

    def _stop(self) -> None:
        self.engine.stop()
        self.status_label.configure(text="Остановка… (DISM/CompactOS не прерываются и будут завершены)")

    def _restart_as_admin(self) -> None:
        if relaunch_as_admin():
            self.destroy()
        else:
            messagebox.showerror(__app_name__, "Не удалось получить права администратора (запрос UAC отклонён).")

    # ================================================================ startup tab
    def _reload_startup(self) -> None:
        for child in self.startup_list.winfo_children():
            child.destroy()
        self._startup_vars.clear()
        self._startup_switches.clear()
        try:
            self._startup_items = startup_mod.list_startup_items()
        except Exception as exc:  # реестр мог вернуть что-то неожиданное
            self._startup_items = []
            self.bus.log(f"Не удалось прочитать автозагрузку: {exc}", Level.ERROR)

        if not self._startup_items:
            ctk.CTkLabel(self.startup_list, text="Элементы автозагрузки не найдены (или реестр недоступен).",
                         font=font(12), text_color=C["muted"]).grid(row=0, column=0, pady=20)
        impact_colors = {"Высокое": C["err"], "Среднее": C["warn"], "Низкое": C["ok"], "Файл не найден": C["skip"]}
        for index, item in enumerate(self._startup_items):
            card = ctk.CTkFrame(self.startup_list, fg_color=C["card"], corner_radius=10)
            card.grid(row=index, column=0, sticky="ew", pady=4, padx=2)
            card.grid_columnconfigure(0, weight=1)
            var = tk.BooleanVar(value=item.enabled)
            self._startup_vars[item.uid] = var
            switch = ctk.CTkSwitch(card, text=item.name, variable=var, font=font(13, "bold"),
                                   progress_color=C["ok"], text_color=C["text"], command=self._update_startup_info)
            switch.grid(row=0, column=0, sticky="w", padx=12, pady=(10, 2))
            self._startup_switches.append(switch)
            size = format_size(item.exe_size) if item.exe_size is not None else "—"
            ctk.CTkLabel(card, text=f"Влияние: {item.impact}  ({size})", font=font(11, "bold"),
                         text_color=impact_colors.get(item.impact, C["muted"])).grid(row=0, column=1, padx=12)
            command = item.command if len(item.command) <= 110 else item.command[:107] + "…"
            ctk.CTkLabel(card, text=f"{item.location}   {command}", font=font(10), text_color=C["muted"],
                         anchor="w", justify="left", wraplength=600).grid(
                row=1, column=0, columnspan=2, sticky="w", padx=(56, 12), pady=(0, 10))
        self._update_startup_info()

    def _update_startup_info(self) -> None:
        pending = sum(1 for i in self._startup_items if bool(self._startup_vars[i.uid].get()) != i.enabled)
        enabled = sum(1 for i in self._startup_items if i.enabled)
        text = f"Всего: {len(self._startup_items)}, включено: {enabled}"
        if pending:
            text += f"  |  изменений: {pending}"
        self.startup_info.configure(text=text, text_color=C["warn"] if pending else C["muted"])

    # ================================================================ events
    def _poll_events(self) -> None:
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
        self._flush_log(batch)
        self.after(80, self._poll_events)

    def _handle_event(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "progress":
            self._set_progress(data.get("value"), data.get("text"))
        elif kind == "analysis":
            row = self.rows.get(data["key"])
            if row:
                row.set_size(format_size(data["bytes"]), C["text"] if data["bytes"] else C["muted"])
            elif data["key"] == "disk_cleaner":
                self.disk_clean_total.configure(text=f"Найдено: {format_size(data['bytes'])} ({data['files']} объектов)", text_color=C["text"] if data["bytes"] else C["muted"])
        elif kind == "module_done":
            row = self.rows.get(data["key"])
            if row:
                color = C["ok"] if data.get("success") else C["warn"]
                label = "готово" if not data["freed"] else f"− {format_size(data['freed'])}"
                row.set_size(label if data.get("success") else "с ошибками", color)
            elif data["key"] == "disk_cleaner":
                pass
        elif kind == "startup_reload":
            self._reload_startup()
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
            self.status_label.configure(text=text)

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
                self.disk_clean_total.configure(text=text, text_color=C["text"])
            else:
                (self.deep_total if self._analysis_group == "deep" else self.std_total).configure(text=text, text_color=C["text"])
            self.status_label.configure(text="Анализ завершён")
            self.summary_sub.configure(text=f"Анализ за {data.get('seconds', 0):.0f} с. "
                                            f"Недоступных объектов: {skipped}{hidden}")
            return
        if data.get("aborted"):
            self.status_label.configure(text="Операция отменена — подробности в логе")
            self.summary_sub.configure(text="Изменения не вносились.")
            return
        if mode == "startup":
            self.status_label.configure(text="Автозагрузка обновлена" if not data.get("dry_run") else "Симуляция завершена")
            return

        prefix = "[Симуляция] Можно освободить" if data.get("dry_run") else "Освобождено места"
        self.summary_label.configure(
            text=f"{prefix}: {freed}  |  Оптимизировано модулей: {data.get('modules_ok', 0)}",
            text_color=C["warn"] if data.get("dry_run") else C["ok"])
        self.summary_sub.configure(text=f"Время: {data.get('seconds', 0):.0f} с. "
                                        f"Пропущено заблокированных файлов: {skipped}{hidden}"
                                        + (". Остановлено пользователем." if data.get("cancelled") else ""))
        self.status_label.configure(text="Готово")
        messagebox.showinfo(__app_name__, f"{prefix}: {freed}\nОптимизировано модулей: "
                                          f"{data.get('modules_ok', 0)} из {data.get('modules_total', 0)}")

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
            if not messagebox.askyesno(__app_name__, "Операция ещё выполняется. Прервать и выйти?\n"
                                                     "(DISM/CompactOS продолжат работу в фоне до завершения)"):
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
