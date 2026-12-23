"""Модуль пользовательского удаления файлов и папок."""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Iterable, Optional

from ..core.events import Level
from ..core.fs import (
    FsStats,
    describe_os_error,
    format_size,
    is_excluded,
    normalize,
    process_dir,
    process_file,
)
from .base import BaseModule, Context, ModuleResult, default_excludes

# --- Константы SHFileOperationW (Windows Shell) ---
FO_DELETE = 0x0003
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400

FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _windows_system_blacklist() -> tuple[list[str], list[str]]:
    """Возвращает (запрещённые целиком вместе с содержимым, запрещённые точно)."""
    recursive_blocked: list[str] = []
    exact_blocked: list[str] = []

    windir = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    recursive_blocked.append(normalize(windir))
    # Явно добавляем C:\Windows на случай нестандартного окружения.
    recursive_blocked.append(normalize(r"C:\Windows"))

    exact_candidates = [
        r"C:\Program Files",
        r"C:\Program Files (x86)",
        r"C:\Users",
        os.environ.get("ProgramFiles", ""),
        os.environ.get("ProgramFiles(x86)", ""),
        os.environ.get("SystemDrive", "C:") + os.sep if os.environ.get("SystemDrive") else "",
    ]
    for path in exact_candidates:
        if path:
            exact_blocked.append(normalize(path))

    # Убираем дубликаты с сохранением порядка.
    return list(dict.fromkeys(recursive_blocked)), list(dict.fromkeys(exact_blocked))


def _is_drive_root(path: str) -> bool:
    """Проверяет, является ли путь корнем диска (X:\\ или /)."""
    abs_path = os.path.abspath(path)
    drive, tail = os.path.splitdrive(abs_path)
    if drive and tail in ("\\", "/", ""):
        return True
    if not drive and abs_path in ("/", "\\"):
        return True
    return False


def is_blacklisted(path: str) -> Optional[str]:
    """Проверяет путь по чёрному списку. Возвращает причину блокировки или None."""
    if not path or not path.strip():
        return "пустой путь"

    if _is_drive_root(path):
        return "корень диска защищён от удаления"

    norm = normalize(path)

    # Папка распаковки самого .exe
    excludes = default_excludes()
    if excludes and is_excluded(path, excludes):
        return "служебная папка приложения"

    recursive_blocked, exact_blocked = _windows_system_blacklist()

    if is_excluded(path, recursive_blocked):
        return "системный каталог Windows защищён от удаления"

    if norm in exact_blocked:
        return "системная папка верхнего уровня защищена от удаления"

    return None


def _is_reparse_point_path(path: str) -> bool:
    try:
        st = os.lstat(path)
        if os.path.islink(path):
            return True
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return True


def _send_to_recycle_bin_winshell(path: str) -> Optional[str]:
    """Пробует отправить путь в корзину через winshell. Возвращает ошибку или None."""
    import winshell  # type: ignore[import-not-found]

    winshell.delete_file(path, no_confirm=True, allow_undo=True, silent=True)
    return None


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", wintypes.LPVOID),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def _send_to_recycle_bin_winapi(path: str) -> Optional[str]:
    """Отправляет файл или папку в корзину через SHFileOperationW."""
    if sys.platform != "win32":
        return "удаление в корзину поддерживается только в Windows"

    abs_path = os.path.abspath(path)
    op = _SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    # По контракту WinAPI список строк должен заканчиваться двойным NUL.
    op.pFrom = abs_path + "\0\0"
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT

    shell32 = ctypes.windll.shell32
    result = shell32.SHFileOperationW(ctypes.byref(op))
    if result != 0:
        return f"SHFileOperationW завершилась с кодом ошибки {result}"
    if op.fAnyOperationsAborted:
        return "операция перемещения в корзину была прервана"
    return None


def send_to_recycle_bin(path: str) -> Optional[str]:
    """Перемещает файл или папку в корзину. Возвращает текст ошибки или None."""
    try:
        return _send_to_recycle_bin_winshell(path)
    except ImportError:
        return _send_to_recycle_bin_winapi(path)
    except Exception as exc:
        return describe_os_error(exc)


@dataclass
class PathInspection:
    path: str
    exists: bool = False
    is_dir: bool = False
    size_bytes: int = 0
    files: int = 0
    blocked_reason: Optional[str] = None
    errors: list[str] = field(default_factory=list)


def inspect_paths(paths: Iterable[str], ctx: Optional[Context] = None) -> list[PathInspection]:
    """Анализирует список путей: проверяет чёрный список и считает размер без удаления."""
    results: list[PathInspection] = []
    excludes = default_excludes()
    cancel = ctx.cancel if ctx is not None else None
    on_skip = ctx.skip if ctx is not None else None

    for raw in paths:
        if cancel is not None and cancel.is_set():
            break
        info = PathInspection(path=raw)
        reason = is_blacklisted(raw)
        if reason is not None:
            info.blocked_reason = reason
            results.append(info)
            continue

        if not os.path.lexists(raw):
            results.append(info)
            continue

        if _is_reparse_point_path(raw):
            info.blocked_reason = "символическая ссылка / junction не удаляется"
            results.append(info)
            continue

        info.exists = True
        if os.path.isdir(raw):
            info.is_dir = True
            stats = process_dir(
                raw,
                delete=False,
                dry_run=True,
                cancel=cancel,
                on_skip=on_skip,
                excludes=excludes,
            )
        else:
            stats = process_file(raw, delete=False, dry_run=True, on_skip=on_skip)

        info.size_bytes = stats.bytes
        info.files = stats.files
        results.append(info)

    return results


def remove_paths(
    paths: Iterable[str],
    ctx: Context,
    *,
    use_recycle_bin: bool = True,
) -> ModuleResult:
    """Удаляет переданные пути (в корзину или безвозвратно) с учётом dry_run и чёрного списка."""
    total = FsStats()
    excludes = default_excludes()
    removed_roots = 0
    blocked_count = 0

    for raw in paths:
        if ctx.cancelled:
            break

        reason = is_blacklisted(raw)
        if reason is not None:
            blocked_count += 1
            ctx.skip(raw, f"чёрный список: {reason}")
            continue

        if not os.path.lexists(raw):
            continue

        if _is_reparse_point_path(raw):
            blocked_count += 1
            ctx.skip(raw, "символическая ссылка / junction пропущена")
            continue

        is_dir = os.path.isdir(raw)
        # Сначала считаем объём для статистики и логов.
        if is_dir:
            stats = process_dir(
                raw,
                delete=False,
                dry_run=True,
                cancel=ctx.cancel,
                on_skip=ctx.skip,
                excludes=excludes,
            )
        else:
            stats = process_file(raw, delete=False, dry_run=True, on_skip=ctx.skip)

        if ctx.dry_run:
            mode = "в корзину" if use_recycle_bin else "безвозвратно"
            ctx.log(
                f"[DRY-RUN] Будет удалён ({mode}): {raw} "
                f"({format_size(stats.bytes)}, {stats.files} файлов)",
                Level.INFO,
            )
            total.merge(stats)
            removed_roots += 1
            continue

        if use_recycle_bin:
            err = send_to_recycle_bin(raw)
            if err is not None:
                total.skipped += max(stats.files, 1)
                total.skipped_bytes += stats.bytes
                ctx.skip(raw, err)
                continue
            total.merge(stats)
            removed_roots += 1
            ctx.log(
                f"Перемещено в корзину: {raw} ({format_size(stats.bytes)}, {stats.files} файлов)",
                Level.INFO,
            )
        else:
            if is_dir:
                del_stats = process_dir(
                    raw,
                    delete=True,
                    dry_run=False,
                    cancel=ctx.cancel,
                    on_skip=ctx.skip,
                    excludes=excludes,
                    remove_empty_dirs=True,
                )
                # Пытаемся удалить саму корневую папку, если она опустела.
                if not ctx.cancelled:
                    try:
                        os.rmdir(raw)
                    except OSError as exc:
                        del_stats.skipped += 1
                        ctx.skip(raw, describe_os_error(exc))
            else:
                del_stats = process_file(raw, delete=True, dry_run=False, on_skip=ctx.skip)

            total.merge(del_stats)
            if del_stats.files or not os.path.lexists(raw):
                removed_roots += 1
                ctx.log(
                    f"Удалено безвозвратно: {raw} "
                    f"({format_size(del_stats.bytes)}, {del_stats.files} файлов)",
                    Level.INFO,
                )

    total_skipped = total.skipped + blocked_count
    mode_label = "в корзину" if use_recycle_bin else "безвозвратно"
    if ctx.dry_run:
        msg = f"[DRY-RUN] Запланировано к удалению ({mode_label}): {removed_roots} объектов ({format_size(total.bytes)})"
    else:
        msg = f"Удалено ({mode_label}): {removed_roots} объектов ({format_size(total.bytes)})"
    if total_skipped:
        msg += f", пропущено: {total_skipped}"

    return ModuleResult(freed=total.bytes, success=True, message=msg, skipped=total_skipped)


class CustomRemoverModule(BaseModule):
    """Удаление выбранных пользователем файлов и папок."""

    key = "custom_remover"
    title = "Пользовательское удаление"
    description = "Безопасное удаление выбранных файлов и папок в корзину или безвозвратно."
    group = "standard"
    default_enabled = False
    analyzable = True
    modifies_system = False

    def __init__(
        self,
        paths: Optional[Iterable[str]] = None,
        *,
        use_recycle_bin: bool = True,
    ) -> None:
        self.paths: list[str] = list(paths) if paths is not None else []
        self.use_recycle_bin = use_recycle_bin

    def _resolve_paths(self, ctx: Context) -> list[str]:
        opt_paths = ctx.option("paths")
        if opt_paths is not None:
            return list(opt_paths)
        return list(self.paths)

    def _resolve_recycle_bin(self, ctx: Context) -> bool:
        return bool(ctx.option("use_recycle_bin", self.use_recycle_bin))

    def analyze(self, ctx: Context) -> Optional[FsStats]:
        total = FsStats()
        for info in inspect_paths(self._resolve_paths(ctx), ctx):
            if info.blocked_reason:
                total.skipped += 1
                ctx.skip(info.path, f"чёрный список: {info.blocked_reason}")
                continue
            total.bytes += info.size_bytes
            total.files += info.files
        return total

    def execute(self, ctx: Context) -> ModuleResult:
        paths = self._resolve_paths(ctx)
        if not paths:
            return ModuleResult(freed=0, success=True, message="Список путей пуст", skipped=0)
        return remove_paths(paths, ctx, use_recycle_bin=self._resolve_recycle_bin(ctx))
