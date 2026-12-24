"""Визуальная система PC Optimizer в стиле macOS Pro Utility (Sequoia / Sonoma Dark).

Палитра, типографика, радиусы скруглений, стилизация ttk.Treeview и
готовые виджеты дашборда (CircularGauge, StatCard, SidebarButton).
Все исходные константы палитры сохранены для полной совместимости с app.py.
"""

from __future__ import annotations

import math
import sys
import tkinter as tk
from tkinter import ttk
from typing import Any, Callable, Optional

import customtkinter as ctk

try:
    from PIL import Image, ImageDraw, ImageTk

    _HAS_PIL = True
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageTk = None  # type: ignore[assignment]
    _HAS_PIL = False

# ============================================================================
# Палитра macOS Sequoia / Sonoma Dark
# ============================================================================

# Основные поверхности
BG_ROOT = "#141418"          # Главный фон окна (глубокий графитовый)
BG_SIDEBAR = "#1B1B21"       # Левый Sidebar (навигация)
SIDEBAR_DIVIDER = "#2A2A34"  # Тонкая вертикальная разделительная линия сайдбара
SIDEBAR_ACTIVE = "#2C2C38"   # Подсветка активной вкладки сайдбара
SIDEBAR_HOVER = "#24242E"    # Подсветка вкладки сайдбара при наведении

BG_CARD = "#212129"          # Карточки / виджеты (Glass-поверхности)
BG_CARD_HOVER = "#282832"    # Карточки при наведении
BG_ELEVATED = "#282832"      # Приподнятая поверхность (совместимость с app.py)
BG_SURFACE_ALT = "#1A1A21"   # Вспомогательная поверхность / зебра строк
BG_INPUT = "#18181F"         # Поля ввода / консоль

# Границы и разделители
BORDER_SUBTLE = "#2F2F3B"    # Рамка карточек 1px
BORDER_DIVIDER = "#2A2A34"   # Тонкий разделитель
BORDER_GLOW = "#3B82F6"      # Акцентная подсветка рамки

# Акценты
ACCENT_PRIMARY = "#3B82F6"   # macOS Indigo / Electric Blue
ACCENT_HOVER = "#2563EB"     # Hover основного акцента
ACCENT_SOFT = "#1E2A45"      # Мягкая акцентная подложка
SELECT_BG = "#2C354D"        # Аккуратное выделение строк в таблице

# Семантические цвета
SUCCESS = "#30D158"          # Мятный (macOS System Green)
WARNING = "#FF9F0A"          # Янтарный (macOS System Orange)
DANGER = "#FF453A"           # Коралловый (macOS System Red)
EXTREME = "#F43F5E"          # Уровень Extreme

# Типографика и иерархия текста
TEXT_PRIMARY = "#F5F5F7"     # Основной текст
TEXT_SECONDARY = "#98989D"   # Вторичный текст
TEXT_MUTED = "#636366"       # Приглушённый текст
TEXT_TECH = "#93C5FD"        # Технические подписи / заголовки

# Шрифты
_IS_WIN = sys.platform == "win32"
FONT_FAMILY = "Segoe UI" if _IS_WIN else "DejaVu Sans"
MONO_FAMILY = "Consolas" if _IS_WIN else "DejaVu Sans Mono"

# Скругления
RADIUS_CARD = 14
RADIUS_BUTTON = 10
RADIUS_PILL = 999


# ============================================================================
# Вспомогательные функции типографики и цвета
# ============================================================================

def font(size: int = 13, weight: str = "normal") -> ctk.CTkFont:
    """Основной UI-шрифт (Segoe UI)."""
    return ctk.CTkFont(family=FONT_FAMILY, size=size, weight=weight)


def mono_font(size: int = 12, weight: str = "normal") -> ctk.CTkFont:
    """Моноширинный шрифт для метрик, цифр и логов (Consolas)."""
    return ctk.CTkFont(family=MONO_FAMILY, size=size, weight=weight)


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{max(0, min(255, r)):02X}{max(0, min(255, g)):02X}{max(0, min(255, b)):02X}"


def lerp_color(hex_a: str, hex_b: str, t: float) -> str:
    """Линейная интерполяция между двумя HEX-цветами (t ∈ [0, 1])."""
    t = max(0.0, min(1.0, t))
    ra, ga, ba = _hex_to_rgb(hex_a)
    rb, gb, bb = _hex_to_rgb(hex_b)
    return _rgb_to_hex(
        int(round(ra + (rb - ra) * t)),
        int(round(ga + (gb - ga) * t)),
        int(round(ba + (bb - ba) * t)),
    )


def metric_color(percent: float) -> str:
    """Плавный цветовой градиент метрики: зелёный -> янтарный -> коралловый."""
    p = max(0.0, min(100.0, float(percent)))
    if p <= 50.0:
        return lerp_color(SUCCESS, WARNING, p / 50.0)
    if p <= 85.0:
        return lerp_color(WARNING, DANGER, (p - 50.0) / 35.0)
    return lerp_color(DANGER, EXTREME, (p - 85.0) / 15.0)


# ============================================================================
# Стилизация ttk.Treeview (минималистичная таблица macOS)
# ============================================================================

def style_treeview(
    style: Optional[ttk.Style] = None,
    style_name: str = "Dark.Treeview",
) -> ttk.Style:
    """Настраивает минималистичный macOS-стиль для ttk.Treeview и скроллбаров."""
    if style is None:
        style = ttk.Style()
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    style.configure(
        style_name,
        background=BG_CARD,
        foreground=TEXT_PRIMARY,
        fieldbackground=BG_CARD,
        borderwidth=0,
        relief="flat",
        rowheight=32,
        indent=14,
        font=(FONT_FAMILY, 10),
    )
    style.map(
        style_name,
        background=[("selected", SELECT_BG)],
        foreground=[("selected", TEXT_PRIMARY)],
    )

    heading_style = f"{style_name}.Heading"
    style.configure(
        heading_style,
        background=BG_SIDEBAR,
        foreground=TEXT_SECONDARY,
        borderwidth=0,
        relief="flat",
        padding=(12, 8),
        font=(FONT_FAMILY, 10, "bold"),
    )
    style.map(
        heading_style,
        background=[("active", SIDEBAR_HOVER)],
        foreground=[("active", TEXT_PRIMARY)],
    )

    # Убираем внешние рамки и грубые сетки
    style.layout(style_name, [(f"{style_name}.treearea", {"sticky": "nswe"})])

    # Тонкие скроллбары в стиле macOS Dark
    for orient in ("Vertical", "Horizontal"):
        sb_style = f"Dark.{orient}.TScrollbar"
        style.configure(
            sb_style,
            background="#3A3A48",
            troughcolor=BG_ROOT,
            borderwidth=0,
            arrowcolor=TEXT_MUTED,
            darkcolor="#3A3A48",
            lightcolor="#3A3A48",
            relief="flat",
            width=8,
        )
        style.map(
            sb_style,
            background=[("active", "#525266"), ("pressed", ACCENT_PRIMARY)],
        )

    return style


# ============================================================================
# Компонент 1: CircularGauge (дуга-индикатор на базе tk.Canvas)
# ============================================================================

class CircularGauge(ctk.CTkFrame):
    """Кольцевой индикатор (donut/ring gauge) в стиле iStat Menus / TG Pro.

    Отображает плавную дугу с закруглёнными концами, крупное числовое значение
    в центре, подпись метрики (CPU, RAM, DISK, TEMP), плавный переход цвета
    (зелёный -> янтарный -> коралловый) и субиндекс снизу.
    """

    def __init__(
        self,
        master: Any,
        label: str = "CPU",
        value: Optional[float] = 0.0,
        subtext: str = "",
        unit: str = "%",
        size: int = 132,
        ring_width: int = 10,
        max_value: float = 100.0,
        track_color: str = "#2C2C38",
        animate: bool = True,
        hover_enabled: bool = True,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("fg_color", BG_CARD)
        kwargs.setdefault("corner_radius", RADIUS_CARD)
        kwargs.setdefault("border_width", 1)
        kwargs.setdefault("border_color", BORDER_SUBTLE)
        super().__init__(master, **kwargs)

        self._label_text = label.upper()
        self._unit = unit
        self._size = size
        self._ring_width = ring_width
        self._max_value = max(1.0, float(max_value))
        self._track_color = track_color
        self._animate = animate
        self._hover_enabled = hover_enabled
        self._base_bg = self._resolve_bg(kwargs["fg_color"])
        self._hover_bg = BG_CARD_HOVER
        self._current_bg = self._base_bg
        self._photo: Optional[Any] = None

        self._current_val: float = 0.0 if value is None else float(value)
        self._target_val: Optional[float] = None if value is None else float(value)
        self._anim_job: Optional[str] = None

        self.grid_columnconfigure(0, weight=1)

        px = self._scaled_px()
        self._canvas = tk.Canvas(
            self,
            width=px,
            height=px,
            bg=self._base_bg,
            highlightthickness=0,
            bd=0,
        )
        self._canvas.grid(row=0, column=0, padx=14, pady=(14, 4))

        self._sub_label = ctk.CTkLabel(
            self,
            text=subtext,
            font=mono_font(11),
            text_color=TEXT_SECONDARY,
        )
        self._sub_label.grid(row=1, column=0, padx=10, pady=(0, 12))

        if self._hover_enabled:
            self._bind_hover(self)
            self._bind_hover(self._canvas)
            self._bind_hover(self._sub_label)

        self._render_gauge(self._current_val if value is not None else None)

    def _scaled_px(self) -> int:
        try:
            scale = float(self._get_widget_scaling())
        except Exception:
            scale = 1.0
        return max(64, int(round(self._size * scale)))

    @staticmethod
    def _resolve_bg(color: Any) -> str:
        if isinstance(color, (tuple, list)):
            return str(color[1] if len(color) > 1 else color[0])
        return str(color)

    def _bind_hover(self, widget: tk.Misc) -> None:
        widget.bind("<Enter>", self._on_enter, add="+")
        widget.bind("<Leave>", self._on_leave, add="+")

    def _on_enter(self, _event: Any = None) -> None:
        if not self._hover_enabled:
            return
        self._current_bg = self._hover_bg
        self.configure(fg_color=self._hover_bg)
        self._canvas.configure(bg=self._hover_bg)
        self._render_gauge(self._current_val if self._target_val is not None else None)

    def _on_leave(self, _event: Any = None) -> None:
        if not self._hover_enabled:
            return
        self._current_bg = self._base_bg
        self.configure(fg_color=self._base_bg)
        self._canvas.configure(bg=self._base_bg)
        self._render_gauge(self._current_val if self._target_val is not None else None)

    def set_label(self, label: str) -> None:
        """Обновляет подпись метрики в центре (например, DISK C: -> DISK D:)."""
        new_label = label.upper()
        if new_label != self._label_text:
            self._label_text = new_label
            self._render_gauge(self._current_val if self._target_val is not None else None)

    def set_value(
        self,
        value: Optional[float],
        subtext: Optional[str] = None,
        animate: Optional[bool] = None,
    ) -> None:
        """Обновляет значение индикатора (с плавной анимацией по умолчанию)."""
        if subtext is not None:
            self._sub_label.configure(text=subtext)

        if self._anim_job is not None:
            try:
                self.after_cancel(self._anim_job)
            except Exception:
                pass
            self._anim_job = None

        if value is None:
            self._target_val = None
            self._render_gauge(None)
            return

        clamped = max(0.0, min(self._max_value, float(value)))
        self._target_val = clamped
        use_anim = self._animate if animate is None else animate

        if not use_anim or abs(clamped - self._current_val) < 0.4:
            self._current_val = clamped
            self._render_gauge(self._current_val)
            return

        self._step_animation()

    def set_subtext(self, subtext: str) -> None:
        """Обновляет нижний субиндекс метрики."""
        self._sub_label.configure(text=subtext)

    def _step_animation(self) -> None:
        if self._target_val is None or not self.winfo_exists():
            self._anim_job = None
            return
        diff = self._target_val - self._current_val
        if abs(diff) < 0.35:
            self._current_val = self._target_val
            self._render_gauge(self._current_val)
            self._anim_job = None
            return
        self._current_val += diff * 0.28
        self._render_gauge(self._current_val)
        self._anim_job = self.after(16, self._step_animation)

    def _render_gauge(self, value: Optional[float]) -> None:
        c = self._canvas
        if not c.winfo_exists():
            return
        c.delete("all")

        try:
            scale = float(self._get_widget_scaling())
        except Exception:
            scale = 1.0
        px = max(64, int(round(self._size * scale)))
        if int(c.cget("width")) != px:
            c.configure(width=px, height=px)

        cx = cy = px / 2.0
        pct = 0.0 if value is None else max(0.0, min(100.0, (value / self._max_value) * 100.0))
        arc_color = metric_color(pct)

        if _HAS_PIL:
            ss = 3  # 3x суперсэмплинг + LANCZOS против «лесенки»
            w_ss = px * ss
            rw = max(3, int(round(self._ring_width * scale * ss)))
            pad = max(6, int(round(4.0 * scale * ss)))
            bbox = (pad, pad, w_ss - pad, w_ss - pad)
            cx_ss = cy_ss = w_ss / 2.0
            outer_r = (w_ss - 2 * pad) / 2.0
            mid_r = outer_r - rw / 2.0

            bg_rgba = (*_hex_to_rgb(self._current_bg), 255)
            track_rgba = (*_hex_to_rgb(self._track_color), 255)
            arc_rgba = (*_hex_to_rgb(arc_color), 255)

            img = Image.new("RGBA", (w_ss, w_ss), bg_rgba)
            draw = ImageDraw.Draw(img)

            # Фоновое кольцо (трек)
            draw.ellipse(bbox, outline=track_rgba, width=rw)

            # Цветная дуга с плавными закруглёнными концами
            if value is not None and pct > 0.2:
                sweep = (pct / 100.0) * 359.6
                start_deg = -90.0
                end_deg = start_deg + sweep
                draw.arc(bbox, start=start_deg, end=end_deg, fill=arc_rgba, width=rw)

                cap_r = (rw - 1) / 2.0
                for angle_deg in (start_deg, end_deg):
                    rad = math.radians(angle_deg)
                    cap_x = cx_ss + mid_r * math.cos(rad)
                    cap_y = cy_ss + mid_r * math.sin(rad)
                    draw.ellipse(
                        (cap_x - cap_r, cap_y - cap_r, cap_x + cap_r, cap_y + cap_r),
                        fill=arc_rgba,
                    )

            img_aa = img.resize((px, px), Image.Resampling.LANCZOS)
            self._photo = ImageTk.PhotoImage(img_aa)
            c.create_image(0, 0, anchor="nw", image=self._photo)
        else:
            ring_w = max(2, int(round(self._ring_width * scale)))
            pad = ring_w / 2.0 + 4.0 * scale
            x0, y0, x1, y1 = pad, pad, px - pad, px - pad
            radius = (px - 2.0 * pad) / 2.0
            c.create_oval(x0, y0, x1, y1, outline=self._track_color, width=ring_w)
            if value is not None and pct > 0.2:
                extent = -(pct / 100.0) * 359.6
                c.create_arc(
                    x0, y0, x1, y1, start=90, extent=extent, style=tk.ARC, outline=arc_color, width=ring_w
                )
                cap_r = ring_w / 2.0
                for angle_deg in (90.0, 90.0 + extent):
                    rad = math.radians(angle_deg)
                    cap_x = cx + radius * math.cos(rad)
                    cap_y = cy - radius * math.sin(rad)
                    c.create_oval(
                        cap_x - cap_r, cap_y - cap_r, cap_x + cap_r, cap_y + cap_r, fill=arc_color, outline=""
                    )

        # Крупное значение и подпись в центре (чёткий нативный рендер шрифта)
        val_text = "--" if value is None else f"{int(round(value))}{self._unit}"
        val_font_size = max(14, int(self._size * 0.175))
        lbl_font_size = max(9, int(self._size * 0.082))

        c.create_text(
            cx,
            cy - px * 0.06,
            text=val_text,
            fill=TEXT_PRIMARY,
            font=(MONO_FAMILY, val_font_size, "bold"),
        )
        c.create_text(
            cx,
            cy + px * 0.15,
            text=self._label_text,
            fill=TEXT_SECONDARY,
            font=(FONT_FAMILY, lbl_font_size, "bold"),
        )


# ============================================================================
# Компонент 2: StatCard (компактная macOS-карточка метрики)
# ============================================================================

class StatCard(ctk.CTkFrame):
    """Компактная macOS-карточка метрики с иконкой, заголовком, крупным значением,
    прогресс-баром или мини-графиком (sparkline) и подписью.
    """

    def __init__(
        self,
        master: Any,
        title: str,
        value: str = "—",
        subtitle: str = "",
        icon: str = "",
        accent: str = ACCENT_PRIMARY,
        mode: str = "progress",  # "progress" | "sparkline" | "none"
        progress: float = 0.0,
        history_len: int = 24,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("fg_color", BG_CARD)
        kwargs.setdefault("corner_radius", RADIUS_CARD)
        kwargs.setdefault("border_width", 1)
        kwargs.setdefault("border_color", BORDER_SUBTLE)
        super().__init__(master, **kwargs)

        self._accent = accent
        self._mode = mode
        self._history_len = max(4, history_len)
        self._history: list[float] = []
        self._base_bg = self._resolve_bg(kwargs["fg_color"])
        self._hover_bg = BG_CARD_HOVER

        self.grid_columnconfigure(0, weight=1)

        # Верхняя строка: иконка + заголовок
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))
        header.grid_columnconfigure(1, weight=1)

        if icon:
            self._icon_badge = ctk.CTkLabel(
                header,
                text=icon,
                width=26,
                height=26,
                corner_radius=8,
                fg_color="#2A2A36",
                text_color=accent,
                font=font(13, "bold"),
            )
            self._icon_badge.grid(row=0, column=0, padx=(0, 8), sticky="w")
        else:
            self._icon_badge = None

        self._title_label = ctk.CTkLabel(
            header,
            text=title,
            font=font(12, "bold"),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self._title_label.grid(row=0, column=1 if icon else 0, sticky="w")

        # Крупное значение
        self._value_label = ctk.CTkLabel(
            self,
            text=value,
            font=mono_font(22, "bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self._value_label.grid(row=1, column=0, sticky="ew", padx=14, pady=(2, 6))

        # Прогресс-бар или мини-график
        self._progress_bar: Optional[ctk.CTkProgressBar] = None
        self._spark_canvas: Optional[tk.Canvas] = None

        if mode == "progress":
            self._progress_bar = ctk.CTkProgressBar(
                self,
                height=6,
                corner_radius=RADIUS_PILL,
                fg_color="#2C2C38",
                progress_color=accent,
            )
            self._progress_bar.set(max(0.0, min(1.0, float(progress))))
            self._progress_bar.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 6))
        elif mode == "sparkline":
            self._spark_canvas = tk.Canvas(
                self,
                height=30,
                bg=self._base_bg,
                highlightthickness=0,
                bd=0,
            )
            self._spark_canvas.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 6))
            self._spark_canvas.bind("<Configure>", lambda _e: self._draw_sparkline())

        # Подпись снизу
        self._subtitle_label = ctk.CTkLabel(
            self,
            text=subtitle,
            font=font(11),
            text_color=TEXT_MUTED,
            anchor="w",
        )
        self._subtitle_label.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 12))

        self.bind("<Enter>", self._on_enter, add="+")
        self.bind("<Leave>", self._on_leave, add="+")

    @staticmethod
    def _resolve_bg(color: Any) -> str:
        if isinstance(color, (tuple, list)):
            return str(color[1] if len(color) > 1 else color[0])
        return str(color)

    def _on_enter(self, _event: Any = None) -> None:
        self.configure(fg_color=self._hover_bg)
        if self._spark_canvas is not None:
            self._spark_canvas.configure(bg=self._hover_bg)

    def _on_leave(self, _event: Any = None) -> None:
        self.configure(fg_color=self._base_bg)
        if self._spark_canvas is not None:
            self._spark_canvas.configure(bg=self._base_bg)

    def set_value(
        self,
        value: str,
        subtitle: Optional[str] = None,
        progress: Optional[float] = None,
        accent: Optional[str] = None,
    ) -> None:
        """Обновляет значение, подпись, прогресс и цвет акцента карточки."""
        self._value_label.configure(text=value)
        if subtitle is not None:
            self._subtitle_label.configure(text=subtitle)
        if accent is not None:
            self.set_accent(accent)
        if progress is not None and self._progress_bar is not None:
            self._progress_bar.set(max(0.0, min(1.0, float(progress))))

    def set_accent(self, color: str) -> None:
        """Меняет акцентный цвет иконки, прогресс-бара или графика."""
        self._accent = color
        if self._icon_badge is not None:
            self._icon_badge.configure(text_color=color)
        if self._progress_bar is not None:
            self._progress_bar.configure(progress_color=color)
        if self._spark_canvas is not None:
            self._draw_sparkline()

    def push_point(self, val: float, max_val: float = 100.0) -> None:
        """Добавляет точку в историю мини-графика (sparkline) и перерисовывает его."""
        norm = max(0.0, min(1.0, float(val) / max(1e-6, float(max_val))))
        self._history.append(norm)
        if len(self._history) > self._history_len:
            self._history = self._history[-self._history_len :]
        if self._progress_bar is not None:
            self._progress_bar.set(norm)
        if self._spark_canvas is not None:
            self._draw_sparkline()

    def _draw_sparkline(self) -> None:
        canvas = self._spark_canvas
        if canvas is None or not canvas.winfo_exists():
            return
        canvas.delete("all")
        w = max(canvas.winfo_width(), 60)
        h = max(canvas.winfo_height(), 24)
        pad_y = 4

        # Тонкая базовая линия
        canvas.create_line(0, h - 2, w, h - 2, fill="#2C2C38", width=1)

        if len(self._history) < 2:
            return

        step_x = (w - 6) / max(1, self._history_len - 1)
        start_idx = self._history_len - len(self._history)
        coords: list[float] = []
        for idx, norm in enumerate(self._history):
            x = 3 + (start_idx + idx) * step_x
            y = (h - pad_y) - norm * (h - 2 * pad_y)
            coords.extend((x, y))

        canvas.create_line(
            *coords,
            fill=self._accent,
            width=2,
            smooth=True,
        )
        # Точка последнего значения
        lx, ly = coords[-2], coords[-1]
        canvas.create_oval(lx - 3, ly - 3, lx + 3, ly + 3, fill=self._accent, outline="")


# ============================================================================
# Компонент 3: SidebarButton (кнопка навигации macOS Finder / CleanMyMac)
# ============================================================================

class SidebarButton(ctk.CTkButton):
    """Кнопка навигации левого сайдбара в стиле macOS Finder / CleanMyMac.

    Поддерживает подсветку активной вкладки (#2C2C38), левую акцентную метку
    и правый pill-бейдж статуса.
    """

    def __init__(
        self,
        master: Any,
        text: str,
        icon: str = "",
        badge: Optional[str] = None,
        badge_color: str = ACCENT_PRIMARY,
        badge_text_color: str = TEXT_PRIMARY,
        accent_color: str = ACCENT_PRIMARY,
        active: bool = False,
        command: Optional[Callable[[], Any]] = None,
        **kwargs: Any,
    ) -> None:
        self._accent_color = accent_color
        self._badge_color = badge_color
        self._badge_text_color = badge_text_color
        self._active = active
        self._user_command = command

        display_text = f"  {icon}   {text}" if icon else f"  {text}"

        kwargs.setdefault("height", 38)
        kwargs.setdefault("corner_radius", RADIUS_BUTTON)
        kwargs.setdefault("anchor", "w")
        kwargs.setdefault("font", font(13, "bold" if active else "normal"))
        kwargs.setdefault("fg_color", SIDEBAR_ACTIVE if active else "transparent")
        kwargs.setdefault("hover_color", SIDEBAR_ACTIVE if active else SIDEBAR_HOVER)
        kwargs.setdefault("text_color", TEXT_PRIMARY if active else TEXT_SECONDARY)

        super().__init__(
            master,
            text=display_text,
            command=command,
            **kwargs,
        )

        # Левая акцентная метка (pill-полоска)
        init_bg = SIDEBAR_ACTIVE if active else BG_SIDEBAR
        self._indicator = ctk.CTkFrame(
            self,
            width=3,
            height=18,
            corner_radius=RADIUS_PILL,
            fg_color=accent_color,
            bg_color=init_bg,
        )

        # Правый бейдж статуса
        self._badge_label = ctk.CTkLabel(
            self,
            text="",
            height=18,
            corner_radius=RADIUS_PILL,
            fg_color=badge_color,
            bg_color=init_bg,
            text_color=badge_text_color,
            font=mono_font(10, "bold"),
            padx=7,
        )

        self._hovered = False
        self._bind_inner_events(self._indicator)
        self._bind_inner_events(self._badge_label)
        if hasattr(self._badge_label, "_label"):
            self._bind_inner_events(self._badge_label._label)

        self.set_active(active)
        self.set_badge(badge)

    def _bind_inner_events(self, widget: tk.Misc) -> None:
        widget.bind("<Button-1>", self._forward_click, add="+")
        widget.bind("<Enter>", self._on_child_enter, add="+")
        widget.bind("<Leave>", self._on_child_leave, add="+")

    def _current_surface_bg(self) -> str:
        if self._active:
            return SIDEBAR_ACTIVE
        if self._hovered:
            return SIDEBAR_HOVER
        return BG_SIDEBAR

    def _sync_child_bg(self) -> None:
        bg = self._current_surface_bg()
        self._indicator.configure(bg_color=bg)
        self._badge_label.configure(bg_color=bg)

    def _on_enter(self, event: Any = 0) -> None:
        self._hovered = True
        super()._on_enter(event)
        self._sync_child_bg()

    def _on_leave(self, event: Any = 0) -> None:
        # Не сбрасываем hover, если курсор перешёл на дочерний бейдж/индикатор
        if self._pointer_inside():
            return
        self._hovered = False
        super()._on_leave(event)
        self._sync_child_bg()

    def _on_child_enter(self, event: Any = 0) -> None:
        if not self._hovered:
            self._on_enter(event)

    def _on_child_leave(self, event: Any = 0) -> None:
        if not self._pointer_inside():
            self._hovered = False
            super()._on_leave(event)
            self._sync_child_bg()

    def _pointer_inside(self) -> bool:
        try:
            px, py = self.winfo_pointerxy()
            rx, ry = self.winfo_rootx(), self.winfo_rooty()
            return rx <= px < rx + self.winfo_width() and ry <= py < ry + self.winfo_height()
        except Exception:
            return False

    def _forward_click(self, _event: Any = None) -> None:
        if self._user_command is not None:
            self._user_command()

    def set_active(self, active: bool) -> None:
        """Переключает активное состояние вкладки и левую акцентную метку."""
        self._active = bool(active)
        if self._active:
            self.configure(
                fg_color=SIDEBAR_ACTIVE,
                hover_color=SIDEBAR_ACTIVE,
                text_color=TEXT_PRIMARY,
                font=font(13, "bold"),
            )
            self._indicator.place(relx=0.0, rely=0.5, x=4, anchor="w")
        else:
            self.configure(
                fg_color="transparent",
                hover_color=SIDEBAR_HOVER,
                text_color=TEXT_SECONDARY,
                font=font(13, "normal"),
            )
            self._indicator.place_forget()
        self._sync_child_bg()

    def set_badge(
        self,
        text: Optional[str],
        fg_color: Optional[str] = None,
        text_color: Optional[str] = None,
    ) -> None:
        """Показывает, обновляет или скрывает правый pill-бейдж статуса."""
        if fg_color is not None:
            self._badge_color = fg_color
        if text_color is not None:
            self._badge_text_color = text_color

        if text:
            self._badge_label.configure(
                text=str(text),
                fg_color=self._badge_color,
                bg_color=self._current_surface_bg(),
                text_color=self._badge_text_color,
            )
            self._badge_label.place(relx=1.0, rely=0.5, x=-8, anchor="e")
        else:
            self._badge_label.place_forget()


# ============================================================================
# Компонент 4: HoverTooltip (лёгкая всплывающая подсказка в стиле macOS Dark)
# ============================================================================

class HoverTooltip:
    """Лёгкая всплывающая подсказка без рамки (overrideredirect) в стиле macOS Dark."""

    def __init__(self, master: tk.Misc, wraplength: int = 360) -> None:
        self._master = master
        self._wraplength = wraplength
        self._win: Optional[tk.Toplevel] = None
        self._title_lbl: Optional[tk.Label] = None
        self._body_lbl: Optional[tk.Label] = None
        self._footer_lbl: Optional[tk.Label] = None
        self._visible = False

    def _ensure_window(self) -> tk.Toplevel:
        if self._win is not None and self._win.winfo_exists():
            return self._win

        win = tk.Toplevel(self._master)
        win.withdraw()
        win.overrideredirect(True)
        try:
            win.attributes("-topmost", True)
        except tk.TclError:
            pass
        win.configure(bg=ACCENT_PRIMARY)

        inner = tk.Frame(win, bg=BG_SIDEBAR, padx=12, pady=10)
        inner.pack(padx=1, pady=1, fill="both", expand=True)

        self._title_lbl = tk.Label(
            inner,
            text="",
            bg=BG_SIDEBAR,
            fg=TEXT_PRIMARY,
            font=(FONT_FAMILY, 10, "bold"),
            justify="left",
            anchor="w",
            wraplength=self._wraplength,
        )
        self._title_lbl.pack(fill="x", anchor="w")

        self._body_lbl = tk.Label(
            inner,
            text="",
            bg=BG_SIDEBAR,
            fg=TEXT_SECONDARY,
            font=(FONT_FAMILY, 9),
            justify="left",
            anchor="w",
            wraplength=self._wraplength,
        )
        self._body_lbl.pack(fill="x", anchor="w", pady=(4, 0))

        self._footer_lbl = tk.Label(
            inner,
            text="",
            bg=BG_SIDEBAR,
            fg=WARNING,
            font=(MONO_FAMILY, 9, "bold"),
            justify="left",
            anchor="w",
            wraplength=self._wraplength,
        )
        self._win = win
        return win

    def show(self, title: str, body: str, x: int, y: int, footer: str = "") -> None:
        """Показывает и позиционирует подсказку рядом с курсором (x, y в экранных координатах)."""
        win = self._ensure_window()
        if self._title_lbl is not None:
            self._title_lbl.configure(text=title)
        if self._body_lbl is not None:
            self._body_lbl.configure(text=body)
        if self._footer_lbl is not None:
            if footer:
                self._footer_lbl.configure(text=footer)
                self._footer_lbl.pack(fill="x", anchor="w", pady=(6, 0))
            else:
                self._footer_lbl.pack_forget()

        win.update_idletasks()
        w = win.winfo_reqwidth()
        h = win.winfo_reqheight()
        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()

        px = min(x + 16, max(8, sw - w - 12))
        py = y + 16
        if py + h > sh - 12:
            py = max(8, y - h - 12)

        win.geometry(f"+{int(px)}+{int(py)}")
        if not self._visible:
            win.deiconify()
            self._visible = True

    def hide(self) -> None:
        """Скрывает подсказку."""
        if self._win is not None and self._win.winfo_exists() and self._visible:
            self._win.withdraw()
        self._visible = False


# ============================================================================
# Компонент 5: PresetDropdown (кастомный цветной macOS-выбор профиля)
# ============================================================================

DEFAULT_PRESET_COLORS: dict[str, str] = {
    "Лёгкий": "#10B981",          # мятно-зелёный
    "Сбалансированный": "#3B82F6",  # macOS-синий
    "Максимальный": "#F97316",    # янтарно-оранжевый
    "Экстремальный": "#F43F5E",   # неоново-красный
    "Свой": TEXT_TECH,
}


class PresetDropdown(ctk.CTkFrame):
    """Кастомный цветной macOS-селектор профиля оптимизации с всплывающим меню."""

    def __init__(
        self,
        master: Any,
        values: list[str],
        initial: Optional[str] = None,
        colors: Optional[dict[str, str]] = None,
        command: Optional[Callable[[str], Any]] = None,
        width: int = 160,
        height: int = 30,
        font_size: int = 11,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("fg_color", "transparent")
        kwargs.setdefault("corner_radius", 0)
        super().__init__(master, **kwargs)

        self._values = list(values)
        self._colors = dict(DEFAULT_PRESET_COLORS)
        if colors:
            self._colors.update(colors)
        self._command = command
        self._value = initial if initial is not None else (self._values[0] if self._values else "")
        self._state = "normal"
        self._font_size = font_size
        self._height = height
        self._min_width = width
        self._popup: Optional[ctk.CTkToplevel] = None

        self.grid_columnconfigure(0, weight=1)

        self._btn = ctk.CTkButton(
            self,
            text="",
            width=width,
            height=height,
            corner_radius=RADIUS_BUTTON,
            border_width=1,
            anchor="w",
            font=font(font_size, "bold"),
            command=self._toggle_popup,
        )
        self._btn.grid(row=0, column=0, sticky="ew")
        self._refresh_button()

    def _color_for(self, value: str) -> str:
        return self._colors.get(value, ACCENT_PRIMARY)

    def _tint_bg(self, hex_color: str, factor: float = 0.18) -> str:
        return lerp_color(BG_SIDEBAR, hex_color, factor)

    def _refresh_button(self) -> None:
        col = self._color_for(self._value)
        bg = self._tint_bg(col, 0.20)
        hover = self._tint_bg(col, 0.30)
        self._btn.configure(
            text=f"●  {self._value}   ▾",
            fg_color=bg,
            hover_color=hover,
            border_color=col,
            text_color=col,
        )

    def get(self) -> str:
        return self._value

    def set(self, value: str) -> None:
        self._value = value
        self._refresh_button()

    def configure(self, **kwargs: Any) -> Any:
        if "state" in kwargs:
            self._state = str(kwargs.pop("state"))
            self._btn.configure(state=self._state)
            if self._state == "disabled":
                self._close_popup()
        if kwargs:
            return super().configure(**kwargs)
        return None

    def _toggle_popup(self) -> None:
        if self._state == "disabled":
            return
        if self._popup is not None and self._popup.winfo_exists():
            self._close_popup()
        else:
            self._open_popup()

    def _open_popup(self) -> None:
        self._close_popup()
        self.update_idletasks()

        popup = ctk.CTkToplevel(self)
        popup.withdraw()
        popup.overrideredirect(True)
        try:
            popup.attributes("-topmost", True)
        except tk.TclError:
            pass
        popup.configure(fg_color=BORDER_SUBTLE)

        shell = ctk.CTkFrame(
            popup,
            fg_color=BG_SIDEBAR,
            corner_radius=10,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        shell.pack(fill="both", expand=True)
        shell.grid_columnconfigure(0, weight=1)

        btn_w = max(self._min_width, self._btn.winfo_width(), 176)
        for idx, val in enumerate(self._values):
            col = self._color_for(val)
            is_sel = val == self._value
            row_fg = self._tint_bg(col, 0.22) if is_sel else "transparent"
            row_hover = self._tint_bg(col, 0.30) if is_sel else SIDEBAR_HOVER
            mark = "  ✓" if is_sel else ""
            item_btn = ctk.CTkButton(
                shell,
                text=f"●  {val}{mark}",
                width=btn_w - 12,
                height=30,
                corner_radius=8,
                anchor="w",
                font=font(self._font_size, "bold" if is_sel else "normal"),
                fg_color=row_fg,
                hover_color=row_hover,
                text_color=col,
                command=lambda v=val: self._choose(v),
            )
            item_btn.grid(
                row=idx,
                column=0,
                sticky="ew",
                padx=6,
                pady=(6 if idx == 0 else 2, 6 if idx == len(self._values) - 1 else 2),
            )

        popup.update_idletasks()
        pop_w = max(btn_w, popup.winfo_reqwidth())
        pop_h = popup.winfo_reqheight()
        x = self._btn.winfo_rootx()
        y = self._btn.winfo_rooty() + self._btn.winfo_height() + 4

        sw = popup.winfo_screenwidth()
        sh = popup.winfo_screenheight()
        if x + pop_w > sw - 8:
            x = max(8, sw - pop_w - 8)
        if y + pop_h > sh - 8:
            y = max(8, self._btn.winfo_rooty() - pop_h - 4)

        popup.geometry(f"{pop_w}x{pop_h}+{int(x)}+{int(y)}")
        popup.deiconify()
        popup.focus_force()

        popup.bind("<Escape>", lambda _e: self._close_popup())
        popup.bind("<FocusOut>", self._on_popup_focus_out)
        self._popup = popup

    def _on_popup_focus_out(self, _event: Any = None) -> None:
        self.after(20, self._check_focus_close)

    def _check_focus_close(self) -> None:
        if self._popup is None or not self._popup.winfo_exists():
            return
        try:
            focused = self._popup.focus_get()
            if focused is None or str(focused).split(".")[1] != str(self._popup).split(".")[1]:
                self._close_popup()
        except Exception:
            self._close_popup()

    def _choose(self, value: str) -> None:
        self._close_popup()
        self.set(value)
        if self._command is not None:
            self._command(value)

    def _close_popup(self) -> None:
        if self._popup is not None:
            try:
                if self._popup.winfo_exists():
                    self._popup.destroy()
            except Exception:
                pass
            self._popup = None
