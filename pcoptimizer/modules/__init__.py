"""Модули очистки и оптимизации."""

from __future__ import annotations

from .base import BaseModule
from .deep import DEEP_MODULES
from .standard import STANDARD_MODULES
from .disk_cleaner import DiskCleanModule


def all_modules() -> list[BaseModule]:
    return [cls() for cls in (*STANDARD_MODULES, *DEEP_MODULES, DiskCleanModule)]


__all__ = ["BaseModule", "all_modules", "DiskCleanModule"]
