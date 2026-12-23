"""Базовые классы модулей и контекст выполнения."""

from __future__ import annotations

import sys
import threading
from dataclasses import dataclass
from typing import Any, Optional

from ..core.events import EventBus, Level
from ..core.fs import FsStats, format_size, normalize, process_dir, process_file, process_glob


@dataclass
class Target:
    """Что чистить: содержимое папки, отдельный файл или файлы по маске."""
    path: str
    kind: str = "dir"          # dir | file | glob
    pattern: str = "*"
    min_age_hours: float = 0.0
    label: str = ""


@dataclass
class ModuleResult:
    freed: int = 0
    success: bool = True
    message: str = ""
    skipped: int = 0


class Context:
    """Всё, что нужно модулю во время работы (живёт в фоновом потоке)."""

    def __init__(self, bus: EventBus, *, dry_run: bool, cancel: threading.Event,
                 options: Optional[dict[str, Any]] = None) -> None:
        self.bus = bus
        self.dry_run = dry_run
        self.cancel = cancel
        self.options = options or {}
        self.skipped_total = 0
        self.expected_files: Optional[int] = None
        self._base = 0.0
        self._span = 1.0

    @property
    def cancelled(self) -> bool:
        return self.cancel.is_set()

    def option(self, name: str, default: Any = None) -> Any:
        return self.options.get(name, default)

    def log(self, text: str, level: str = Level.INFO) -> None:
        self.bus.log(text, level)

    def skip(self, path: str, reason: str) -> None:
        self.skipped_total += 1
        self.bus.log(f"Пропущен: {path} — {reason}", Level.SKIP)

    # ---- прогресс ----
    def set_window(self, base: float, span: float, text: Optional[str] = None) -> None:
        self._base, self._span = base, span
        self.bus.progress(base, text)

    def sub_progress(self, fraction: float, text: Optional[str] = None) -> None:
        fraction = max(0.0, min(1.0, fraction))
        self.bus.progress(self._base + fraction * self._span, text)

    def indeterminate(self, text: Optional[str] = None) -> None:
        self.bus.progress(None, text)


class BaseModule:
    key: str = ""
    title: str = ""
    description: str = ""
    group: str = "standard"        # standard | deep
    default_enabled: bool = True
    analyzable: bool = True        # можно ли заранее посчитать объём
    modifies_system: bool = True   # требует ли точку восстановления
    long_running: bool = False
    warning: str = ""

    def analyze(self, ctx: Context) -> Optional[FsStats]:
        return None

    def execute(self, ctx: Context) -> ModuleResult:  # pragma: no cover - абстрактный
        raise NotImplementedError


def default_excludes() -> list[str]:
    """Пути, которые нельзя трогать никогда (папка распаковки нашего .exe)."""
    excludes = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        excludes.append(normalize(meipass))
    return excludes


class FileCleanModule(BaseModule):
    """Модуль, который чистит набор папок/файлов."""

    def targets(self, ctx: Context) -> list[Target]:
        return []

    def pre_execute(self, ctx: Context) -> None:
        pass

    def post_execute(self, ctx: Context) -> None:
        pass

    def finish_message(self, stats: FsStats) -> str:
        return ""

    def _process(self, ctx: Context, delete: bool) -> FsStats:
        total = FsStats()
        excludes = default_excludes()
        expected = ctx.expected_files if delete else None
        for target in self.targets(ctx):
            if ctx.cancelled:
                break
            base_files = total.files

            def on_file(n: int, _base: int = base_files) -> None:
                if expected and n % 200 == 0:
                    ctx.sub_progress((_base + n) / expected)

            if target.kind == "dir":
                stats = process_dir(target.path, delete=delete, dry_run=ctx.dry_run, cancel=ctx.cancel,
                                    on_skip=ctx.skip, on_file=on_file,
                                    min_age_hours=target.min_age_hours, excludes=excludes)
            elif target.kind == "file":
                stats = process_file(target.path, delete=delete, dry_run=ctx.dry_run,
                                     on_skip=ctx.skip, min_age_hours=target.min_age_hours)
            else:
                stats = process_glob(target.path, target.pattern, delete=delete, dry_run=ctx.dry_run,
                                     on_skip=ctx.skip, min_age_hours=target.min_age_hours)
            total.merge(stats)
            if stats.files or stats.skipped:
                name = target.label or (target.path if target.kind != "glob"
                                        else f"{target.path}\\{target.pattern}")
                extra = f", пропущено: {stats.skipped}" if stats.skipped else ""
                ctx.log(f"   {name}: {format_size(stats.bytes)} ({stats.files} файлов{extra})",
                        Level.INFO if delete else Level.DEBUG)
        return total

    def analyze(self, ctx: Context) -> Optional[FsStats]:
        return self._process(ctx, delete=False)

    def execute(self, ctx: Context) -> ModuleResult:
        self.pre_execute(ctx)
        try:
            stats = self._process(ctx, delete=True)
        finally:
            self.post_execute(ctx)
        msg = self.finish_message(stats)
        if stats.skipped and not msg:
            msg = f"Пропущено заблокированных объектов: {stats.skipped} ({format_size(stats.skipped_bytes)})"
        return ModuleResult(freed=stats.bytes, success=True, message=msg, skipped=stats.skipped)
