"""Потокобезопасная шина событий между фоновыми задачами и GUI + файловый лог.

Фоновые потоки НИКОГДА не трогают виджеты напрямую: они кладут события
в очередь, а GUI забирает их в главном потоке через ``after()``.

Формат события: ``(kind: str, payload: dict)``.
"""

from __future__ import annotations

import logging
import os
import queue
from datetime import datetime
from pathlib import Path
from typing import Any, Optional


class Level:
    DEBUG = "debug"   # подробности (пути, размеры по папкам)
    INFO = "info"
    OK = "ok"
    WARN = "warn"
    ERROR = "error"
    SKIP = "skip"     # пропущенный заблокированный файл
    CMD = "cmd"       # вывод внешней команды (DISM, compact, ipconfig)
    HEAD = "head"     # заголовок этапа


_PY_LEVEL = {
    Level.DEBUG: logging.DEBUG,
    Level.SKIP: logging.DEBUG,
    Level.CMD: logging.INFO,
    Level.INFO: logging.INFO,
    Level.OK: logging.INFO,
    Level.HEAD: logging.INFO,
    Level.WARN: logging.WARNING,
    Level.ERROR: logging.ERROR,
}


def default_log_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "PCOptimizer" / "logs"


class EventBus:
    def __init__(self, log_dir: Optional[os.PathLike | str] = None) -> None:
        self.queue: "queue.Queue[tuple[str, dict[str, Any]]]" = queue.Queue()
        self.log_file: Optional[Path] = None

        self._logger = logging.getLogger("pcoptimizer")
        self._logger.setLevel(logging.DEBUG)
        self._logger.propagate = False
        for handler in list(self._logger.handlers):
            self._logger.removeHandler(handler)
            handler.close()
        try:
            directory = Path(log_dir) if log_dir else default_log_dir()
            directory.mkdir(parents=True, exist_ok=True)
            self.log_file = directory / f"pcoptimizer_{datetime.now():%Y%m%d_%H%M%S}.log"
            handler = logging.FileHandler(self.log_file, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
            self._logger.addHandler(handler)
        except OSError:
            self.log_file = None

    # ---- API для фоновых потоков ----
    def log(self, text: str, level: str = Level.INFO) -> None:
        self._logger.log(_PY_LEVEL.get(level, logging.INFO), text)
        self.queue.put(("log", {"level": level, "time": f"{datetime.now():%H:%M:%S}", "text": text}))

    def progress(self, value: Optional[float], text: Optional[str] = None) -> None:
        """value: 0..1 или None (неопределённый прогресс)."""
        self.queue.put(("progress", {"value": value, "text": text}))

    def emit(self, kind: str, **payload: Any) -> None:
        self.queue.put((kind, payload))

    def shutdown(self) -> None:
        """Закрывает лог-файл и очищает обработчики."""
        for handler in list(self._logger.handlers):
            self._logger.removeHandler(handler)
            handler.close()
