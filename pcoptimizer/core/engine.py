"""Оркестрация: анализ, выполнение модулей и изменение автозагрузки в фоновом потоке."""

from __future__ import annotations

import threading
import time
import traceback
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from ..modules.base import BaseModule, Context
from ..modules.disk_cleaner import DiskCleanModule
from .admin import is_admin
from .events import EventBus, Level
from .fs import format_size
from .restore import create_restore_point
from .startup import StartupItem, set_item_enabled


@dataclass
class RunOptions:
    dry_run: bool = False
    create_restore_point: bool = True
    bypass_restore_limit: bool = True
    mandatory_restore: bool = False   # для глубокой оптимизации и автозагрузки
    temp_min_age_hours: float = 24.0
    disk_clean_config: Optional[Any] = None


class Engine:
    def __init__(self, bus: EventBus, modules: Iterable[BaseModule] | None = None) -> None:
        if modules is None:
            from ..modules import all_modules
            modules = all_modules()
        self.bus = bus
        self.modules: dict[str, BaseModule] = {m.key: m for m in modules}
        if DiskCleanModule.key not in self.modules:
            self.modules[DiskCleanModule.key] = DiskCleanModule()
        self.cancel_event = threading.Event()
        self.last_analysis: dict[str, int] = {}  # key -> число файлов (для прогресса)
        self._thread: Optional[threading.Thread] = None
        self._admin_check: Callable[[], bool] = is_admin
        self._restore_fn = create_restore_point

    # ---- управление ----
    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        self.cancel_event.set()

    def wait(self, timeout: Optional[float] = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _start(self, name: str, target: Callable[..., None], *args) -> None:
        if self.busy:
            raise RuntimeError("Операция уже выполняется")
        self.cancel_event.clear()

        def runner() -> None:
            try:
                target(*args)
            except Exception as exc:  # последняя линия обороны — поток не должен падать молча
                self.bus.log(f"Критическая ошибка: {exc}\n{traceback.format_exc()}", Level.ERROR)
                self.bus.emit("done", mode=name, aborted=True, freed=0, modules_ok=0, modules_total=0,
                              dry_run=False, cancelled=False, skipped=0, seconds=0.0)

        self._thread = threading.Thread(target=runner, name=f"pcoptimizer-{name}", daemon=True)
        self._thread.start()

    def start_analysis(self, keys: list[str], options: RunOptions) -> None:
        self._start("analysis", self._analysis, keys, options)

    def start_execution(self, keys: list[str], options: RunOptions) -> None:
        self._start("execute", self._execute, keys, options)

    def start_startup_apply(self, changes: list[tuple[StartupItem, bool]], options: RunOptions) -> None:
        self._start("startup", self._apply_startup, changes, options)

    # ---- реализация ----
    def _context(self, options: RunOptions) -> Context:
        opts = {"temp_min_age_hours": options.temp_min_age_hours}
        if getattr(options, "disk_clean_config", None) is not None:
            opts["disk_clean_config"] = options.disk_clean_config
        return Context(self.bus, dry_run=options.dry_run, cancel=self.cancel_event,
                       options=opts)

    def _analysis(self, keys: list[str], options: RunOptions) -> None:
        ctx = self._context(options)
        modules = [self.modules[k] for k in keys if self.modules[k].analyzable]
        started = time.time()
        total = 0
        self.bus.log("Анализ: подсчёт объёма без удаления файлов…", Level.HEAD)
        for index, module in enumerate(modules):
            if ctx.cancelled:
                self.bus.log("Анализ прерван пользователем.", Level.WARN)
                break
            ctx.set_window(index / max(1, len(modules)), 1 / max(1, len(modules)), f"Анализ: {module.title}")
            try:
                stats = module.analyze(ctx)
            except Exception as exc:
                self.bus.log(f"{module.title}: ошибка анализа — {exc}", Level.ERROR)
                continue
            if stats is None:
                continue
            total += stats.bytes
            self.last_analysis[module.key] = stats.files
            self.bus.log(f"{module.title}: {format_size(stats.bytes)} ({stats.files} объектов)", Level.INFO)
            self.bus.emit("analysis", key=module.key, bytes=stats.bytes, files=stats.files)
        self.bus.progress(1.0, "Анализ завершён")
        self.bus.log(f"Можно освободить: {format_size(total)}", Level.OK)
        self.bus.emit("done", mode="analysis", aborted=False, freed=total, modules_ok=len(modules),
                      modules_total=len(modules), dry_run=True, cancelled=ctx.cancelled,
                      skipped=ctx.skipped_total, seconds=time.time() - started)

    def _ensure_restore_point(self, options: RunOptions) -> bool:
        if not (options.create_restore_point or options.mandatory_restore):
            self.bus.log("Точка восстановления не создаётся (отключено пользователем).", Level.WARN)
            return True
        self.bus.log("Создание точки восстановления системы (Checkpoint-Computer)…", Level.HEAD)
        self.bus.progress(None, "Создание точки восстановления… (может занять пару минут)")
        result = self._restore_fn(dry_run=options.dry_run, bypass_limit=options.bypass_restore_limit)
        if result.ok:
            self.bus.log(result.message, Level.OK)
            return True
        if result.safe_to_continue:
            self.bus.log(result.message, Level.WARN)
            return True
        if options.dry_run:
            self.bus.log(f"{result.message} [Симуляция продолжается]", Level.WARN)
            return True
        self.bus.log(result.message, Level.ERROR)
        self.bus.log("Операция отменена: без точки восстановления изменения не вносятся.", Level.ERROR)
        return False

    def _preflight(self, options: RunOptions) -> bool:
        if not options.dry_run and not self._admin_check():
            self.bus.log("Нужны права администратора. Перезапустите программу от имени администратора "
                         "или включите режим симуляции.", Level.ERROR)
            return False
        return True

    def _execute(self, keys: list[str], options: RunOptions) -> None:
        started = time.time()
        modules = [self.modules[k] for k in keys]
        ctx = self._context(options)
        mode = "СИМУЛЯЦИЯ (Dry-Run): реальные изменения не вносятся" if options.dry_run else "Выполнение"
        self.bus.log(f"{mode}. Модулей: {len(modules)}", Level.HEAD)

        def finish(aborted: bool, freed: int = 0, ok: int = 0) -> None:
            self.bus.emit("done", mode="execute", aborted=aborted, freed=freed, modules_ok=ok,
                          modules_total=len(modules), dry_run=options.dry_run, cancelled=ctx.cancelled,
                          skipped=ctx.skipped_total, seconds=time.time() - started)

        if not self._preflight(options):
            return finish(True)
        if any(m.modifies_system for m in modules) and not self._ensure_restore_point(options):
            self.bus.progress(0.0, "Отменено")
            return finish(True)

        total_freed = 0
        succeeded = 0
        count = len(modules)
        for index, module in enumerate(modules):
            if ctx.cancelled:
                self.bus.log("Остановлено пользователем.", Level.WARN)
                break
            self.bus.log(f"[{index + 1}/{count}] {module.title}", Level.HEAD)
            ctx.set_window(index / count, 1 / count, module.title)
            ctx.expected_files = self.last_analysis.get(module.key)
            if module.long_running:
                ctx.indeterminate(f"{module.title} — длительная операция…")
            try:
                result = module.execute(ctx)
            except Exception as exc:
                self.bus.log(f"Ошибка модуля: {exc}", Level.ERROR)
                self.bus.log(traceback.format_exc(), Level.DEBUG)
                self.bus.emit("module_done", key=module.key, freed=0, success=False)
                continue
            total_freed += result.freed
            if result.success:
                succeeded += 1
            verb = "Можно освободить" if options.dry_run else "Освобождено"
            line = f"{verb}: {format_size(result.freed)}"
            if result.message:
                line += f". {result.message}"
            self.bus.log(line, Level.OK if result.success else Level.WARN)
            self.bus.emit("module_done", key=module.key, freed=result.freed, success=result.success)
            self.last_analysis.pop(module.key, None)

        self.bus.progress(1.0, "Готово")
        prefix = "[Симуляция] Можно освободить" if options.dry_run else "Освобождено места"
        self.bus.log(f"{prefix}: {format_size(total_freed)} | Оптимизировано модулей: {succeeded} из {count} "
                     f"| Время: {time.time() - started:.0f} с", Level.OK)
        finish(False, total_freed, succeeded)

    def _apply_startup(self, changes: list[tuple[StartupItem, bool]], options: RunOptions) -> None:
        started = time.time()
        ctx = self._context(options)
        options.mandatory_restore = True
        self.bus.log(f"Изменение автозагрузки: {len(changes)} элемент(ов)"
                     + (" [Симуляция]" if options.dry_run else ""), Level.HEAD)

        def finish(aborted: bool, ok: int = 0) -> None:
            self.bus.emit("done", mode="startup", aborted=aborted, freed=0, modules_ok=ok,
                          modules_total=len(changes), dry_run=options.dry_run, cancelled=False,
                          skipped=0, seconds=time.time() - started)
            self.bus.emit("startup_reload")

        if not self._preflight(options) or not self._ensure_restore_point(options):
            return finish(True)
        ok = 0
        for index, (item, enabled) in enumerate(changes):
            ctx.sub_progress((index + 1) / max(1, len(changes)), item.name)
            action = "включён" if enabled else "отключён"
            if options.dry_run:
                self.bus.log(f"[Симуляция] «{item.name}» был бы {action}.", Level.CMD)
                ok += 1
                continue
            try:
                set_item_enabled(item, enabled)
                ok += 1
                self.bus.log(f"«{item.name}» {action}.", Level.OK)
            except OSError as exc:
                self.bus.log(f"«{item.name}»: не удалось изменить — {exc}", Level.ERROR)
        self.bus.progress(1.0, "Готово")
        finish(False, ok)
