"""Безопасный подсчёт и удаление файлов.

Принципы:
* никогда не переходим по symlink / junction (reparse point) — иначе можно
  «уйти» из папки кэша в пользовательские данные;
* заблокированные файлы (PermissionError, WinError 5/32/33) пропускаются
  и передаются в колбэк ``on_skip`` — работа не прерывается;
* в режиме dry_run файлы только подсчитываются.
"""

from __future__ import annotations

import fnmatch
import os
import stat
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

FILE_ATTRIBUTE_REPARSE_POINT = 0x400

LOCK_WINERRORS = {
    5: "доступ запрещён",
    32: "файл используется другим процессом",
    33: "часть файла заблокирована процессом",
}

SkipCallback = Callable[[str, str], None]
FileCallback = Callable[[int], None]


@dataclass
class FsStats:
    bytes: int = 0
    files: int = 0
    skipped: int = 0
    skipped_bytes: int = 0

    def merge(self, other: "FsStats") -> "FsStats":
        self.bytes += other.bytes
        self.files += other.files
        self.skipped += other.skipped
        self.skipped_bytes += other.skipped_bytes
        return self


def format_size(num_bytes: float) -> str:
    units = ("Б", "КБ", "МБ", "ГБ", "ТБ")
    value = float(num_bytes)
    for unit in units:
        if abs(value) < 1024 or unit == units[-1]:
            return f"{value:.0f} {unit}" if unit == "Б" else f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} ТБ"  # pragma: no cover


def describe_os_error(exc: BaseException) -> str:
    winerror = getattr(exc, "winerror", None)
    if winerror in LOCK_WINERRORS:
        return f"WinError {winerror}: {LOCK_WINERRORS[winerror]}"
    if isinstance(exc, PermissionError):
        return "PermissionError: доступ запрещён"
    if isinstance(exc, OSError):
        return f"{type(exc).__name__}: {exc.strerror or exc}"
    return f"{type(exc).__name__}: {exc}"


def normalize(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def is_excluded(path: str, excludes: Iterable[str]) -> bool:
    """excludes — уже нормализованные пути."""
    norm = normalize(path)
    for ex in excludes:
        if norm == ex or norm.startswith(ex.rstrip("\\/") + os.sep):
            return True
    return False


def _is_reparse_point(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
        return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return True  # не смогли проверить — считаем опасным и не трогаем


def remove_file(path: str) -> Optional[OSError]:
    """Удаляет файл. Возвращает исключение, если удалить не удалось."""
    try:
        os.remove(path)
        return None
    except FileNotFoundError:
        return None
    except PermissionError as exc:
        # Возможно, у файла атрибут «только чтение» — снимаем и пробуем ещё раз.
        try:
            os.chmod(path, stat.S_IWRITE)
            os.remove(path)
            return None
        except FileNotFoundError:
            return None
        except OSError:
            return exc
    except OSError as exc:
        return exc


def _report(on_skip: Optional[SkipCallback], path: str, exc: BaseException) -> None:
    if on_skip is not None:
        on_skip(path, describe_os_error(exc))


def _too_young(mtime: float, min_age_hours: float, now: float) -> bool:
    return min_age_hours > 0 and (now - mtime) < min_age_hours * 3600


def process_dir(
    root: str,
    *,
    delete: bool,
    dry_run: bool = False,
    cancel: Optional[threading.Event] = None,
    on_skip: Optional[SkipCallback] = None,
    on_file: Optional[FileCallback] = None,
    min_age_hours: float = 0.0,
    excludes: Iterable[str] = (),
    remove_empty_dirs: bool = True,
) -> FsStats:
    """Подсчитывает (delete=False) или удаляет (delete=True) СОДЕРЖИМОЕ папки.

    Сама папка ``root`` никогда не удаляется.
    """
    stats = FsStats()
    if not os.path.isdir(root):
        return stats

    excludes = tuple(excludes)
    really_delete = delete and not dry_run
    now = time.time()
    subdirs: list[str] = []
    stack = [root]

    while stack:
        if cancel is not None and cancel.is_set():
            break
        current = stack.pop()
        try:
            iterator = os.scandir(current)
        except FileNotFoundError:
            continue
        except OSError as exc:
            stats.skipped += 1
            _report(on_skip, current, exc)
            continue

        with iterator:
            for entry in iterator:
                if cancel is not None and cancel.is_set():
                    break
                path = entry.path
                if excludes and is_excluded(path, excludes):
                    continue
                try:
                    if _is_reparse_point(entry):
                        continue  # ссылки/junction не трогаем и не обходим
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(path)
                        subdirs.append(path)
                        continue
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    stats.skipped += 1
                    _report(on_skip, path, exc)
                    continue

                if _too_young(st.st_mtime, min_age_hours, now):
                    continue

                if really_delete:
                    err = remove_file(path)
                    if err is not None:
                        stats.skipped += 1
                        stats.skipped_bytes += st.st_size
                        _report(on_skip, path, err)
                        continue

                stats.bytes += st.st_size
                stats.files += 1
                if on_file is not None:
                    on_file(stats.files)

    if really_delete and remove_empty_dirs:
        # Сначала самые глубокие папки; непустые просто не удалятся.
        for directory in sorted(subdirs, key=len, reverse=True):
            try:
                os.rmdir(directory)
            except OSError:
                pass
    return stats


def process_file(
    path: str,
    *,
    delete: bool,
    dry_run: bool = False,
    on_skip: Optional[SkipCallback] = None,
    min_age_hours: float = 0.0,
) -> FsStats:
    stats = FsStats()
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return stats
    except OSError as exc:
        stats.skipped += 1
        _report(on_skip, path, exc)
        return stats
    if not stat.S_ISREG(st.st_mode):
        return stats
    if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        return stats
    if _too_young(st.st_mtime, min_age_hours, time.time()):
        return stats
    if delete and not dry_run:
        err = remove_file(path)
        if err is not None:
            stats.skipped += 1
            stats.skipped_bytes += st.st_size
            _report(on_skip, path, err)
            return stats
    stats.bytes = st.st_size
    stats.files = 1
    return stats


def process_glob(
    directory: str,
    pattern: str,
    *,
    delete: bool,
    dry_run: bool = False,
    on_skip: Optional[SkipCallback] = None,
    min_age_hours: float = 0.0,
) -> FsStats:
    """Файлы по маске в одной папке (без рекурсии)."""
    stats = FsStats()
    try:
        with os.scandir(directory) as iterator:
            entries = [e for e in iterator]
    except FileNotFoundError:
        return stats
    except OSError as exc:
        stats.skipped += 1
        _report(on_skip, directory, exc)
        return stats
    pattern = pattern.lower()
    for entry in entries:
        if fnmatch.fnmatch(entry.name.lower(), pattern):
            stats.merge(process_file(entry.path, delete=delete, dry_run=dry_run,
                                     on_skip=on_skip, min_age_hours=min_age_hours))
    return stats
