"""Модуль выборочной очистки логических дисков."""

from __future__ import annotations

import ctypes
import fnmatch
import os
import shutil
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional

from ..core.fs import (
    FILE_ATTRIBUTE_REPARSE_POINT,
    FsStats,
    describe_os_error,
    format_size,
    is_excluded,
    normalize,
    remove_file,
)
from .base import BaseModule, Context, ModuleResult, default_excludes


@dataclass
class LogicalDisk:
    letter: str
    label: str
    total: int
    free: int


@dataclass
class DiskCleanConfig:
    selected_drives: list[str] = field(default_factory=lambda: ["C:\\"])
    clean_temp: bool = True
    clean_cache: bool = True
    clean_logs: bool = True
    clean_empty_folders: bool = True
    clean_large_files: bool = False
    large_file_size_mb: float = 100.0
    large_file_age_days: float = 30.0
    custom_excludes: list[str] = field(default_factory=list)


def get_logical_disks() -> list[LogicalDisk]:
    """Автоопределение логических дисков Windows."""
    disks = []
    if os.name != "nt":
        try:
            usage = shutil.disk_usage("/")
            disks.append(LogicalDisk(letter="/", label="Root", total=usage.total, free=usage.free))
        except Exception:
            pass
        return disks

    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.GetLogicalDriveStringsW.argtypes = [wintypes.DWORD, wintypes.LPWSTR]
    kernel32.GetLogicalDriveStringsW.restype = wintypes.DWORD

    kernel32.GetDriveTypeW.argtypes = [wintypes.LPWSTR]
    kernel32.GetDriveTypeW.restype = wintypes.UINT

    kernel32.GetVolumeInformationW.argtypes = [
        wintypes.LPWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]
    kernel32.GetVolumeInformationW.restype = wintypes.BOOL

    buf_size = kernel32.GetLogicalDriveStringsW(0, None)
    drives = []
    if buf_size:
        buf = ctypes.create_unicode_buffer(buf_size)
        kernel32.GetLogicalDriveStringsW(buf_size, buf)
        raw_str = ctypes.wstring_at(buf, buf_size)
        drives = [d for d in raw_str.split('\x00') if d]

    if not drives:
        for char in range(ord('A'), ord('Z') + 1):
            letter = f"{chr(char)}:\\"
            if os.path.exists(letter):
                drives.append(letter)

    if not drives:
        return []

    for drive in drives:
        drive_type = kernel32.GetDriveTypeW(drive)
        # Исключаем DRIVE_UNKNOWN (0), DRIVE_NO_ROOT_DIR (1), DRIVE_CDROM (5). Разрешаем 2, 3, 4, 6.
        if drive_type in (0, 1, 5):
            continue

        try:
            usage = shutil.disk_usage(drive)
            total = usage.total
            free = usage.free
        except OSError:
            if drive_type == 3:  # DRIVE_FIXED
                total, free = 0, 0
            else:
                continue

        vol_name_buf = ctypes.create_unicode_buffer(261)
        fs_name_buf = ctypes.create_unicode_buffer(261)
        serial_number = ctypes.c_ulong()
        max_component_len = ctypes.c_ulong()
        file_system_flags = ctypes.c_ulong()

        res = kernel32.GetVolumeInformationW(
            drive,
            vol_name_buf,
            ctypes.sizeof(vol_name_buf),
            ctypes.byref(serial_number),
            ctypes.byref(max_component_len),
            ctypes.byref(file_system_flags),
            fs_name_buf,
            ctypes.sizeof(fs_name_buf)
        )
        label = vol_name_buf.value if res else ""
        disks.append(LogicalDisk(letter=drive, label=label, total=total, free=free))
    return disks


def _is_reparse_point_safe(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
        return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return True


def is_protected_path(path: str, custom_excludes: Iterable[str] = ()) -> bool:
    norm = normalize(path)
    if is_excluded(norm, default_excludes()):
        return True
    for ex in custom_excludes:
        ex_norm = normalize(ex)
        if norm == ex_norm or norm.startswith(ex_norm.rstrip("\\/") + os.sep):
            return True
        if fnmatch.fnmatch(os.path.basename(norm), ex):
            return True

    parts = [p.lower() for p in norm.split(os.sep) if p]
    forbidden_names = {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "$recycle.bin",
        "system volume information",
    }
    for i, part in enumerate(parts):
        if part in forbidden_names:
            return True
        if part == "programs" and i > 0 and parts[i-1] == "local" and i > 1 and parts[i-2] == "appdata":
            return True
    return False


class DiskCleanModule(BaseModule):
    key = "disk_cleaner"
    title = "Выборочная очистка логических дисков"
    description = (
        "Выборочная очистка дисков (temp, cache, logs, пустые папки, крупные старые файлы) "
        "с защитой системных каталогов."
    )
    group = "deep"
    analyzable = True
    modifies_system = True

    def _get_config(self, ctx: Context) -> DiskCleanConfig:
        opt = ctx.option("disk_clean_config")
        if isinstance(opt, DiskCleanConfig):
            return opt
        if isinstance(opt, dict):
            return DiskCleanConfig(**{k: v for k, v in opt.items() if k in DiskCleanConfig.__annotations__})
        return DiskCleanConfig()

    def analyze(self, ctx: Context) -> Optional[FsStats]:
        return self._process(ctx, delete=False)

    def execute(self, ctx: Context) -> ModuleResult:
        stats = self._process(ctx, delete=True)
        msg = f"Очищено файлов: {stats.files}, освобождено: {format_size(stats.bytes)}"
        if stats.skipped:
            msg += f", пропущено: {stats.skipped}"
        return ModuleResult(freed=stats.bytes, success=True, message=msg, skipped=stats.skipped)

    def _process(self, ctx: Context, delete: bool) -> FsStats:
        config = self._get_config(ctx)
        total_stats = FsStats()
        now = time.time()
        excludes = default_excludes()

        drives = config.selected_drives
        if not drives:
            drives = ["C:\\"]

        total_drives = len(drives)
        for drive_idx, drive in enumerate(drives):
            if ctx.cancelled:
                break
            if not os.path.exists(drive):
                continue

            ctx.sub_progress(drive_idx / max(1, total_drives), f"Диск {drive}...")
            drive_stats = self._scan_drive(ctx, drive, config, delete, now, excludes)
            total_stats.merge(drive_stats)

        return total_stats

    def _scan_drive(
        self,
        ctx: Context,
        drive: str,
        config: DiskCleanConfig,
        delete: bool,
        now: float,
        excludes: list[str],
    ) -> FsStats:
        stats = FsStats()
        stack = [drive]
        subdirs: list[str] = []
        files_scanned = 0
        really_delete = delete and not ctx.dry_run

        while stack:
            if ctx.cancelled:
                break
            current = stack.pop()

            if is_protected_path(current, config.custom_excludes):
                continue

            try:
                iterator = os.scandir(current)
            except (FileNotFoundError, PermissionError) as exc:
                stats.skipped += 1
                ctx.skip(current, describe_os_error(exc))
                continue
            except OSError as exc:
                stats.skipped += 1
                ctx.skip(current, describe_os_error(exc))
                continue

            with iterator:
                for entry in iterator:
                    if ctx.cancelled:
                        break
                    path = entry.path

                    if is_protected_path(path, config.custom_excludes):
                        continue

                    try:
                        if entry.is_symlink() or _is_reparse_point_safe(entry):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(path)
                            subdirs.append(path)
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except (FileNotFoundError, PermissionError) as exc:
                        stats.skipped += 1
                        ctx.skip(path, describe_os_error(exc))
                        continue
                    except OSError as exc:
                        stats.skipped += 1
                        ctx.skip(path, describe_os_error(exc))
                        continue

                    files_scanned += 1
                    if files_scanned % 150 == 0:
                        ctx.sub_progress(-1, f"Путь: {path} | Освобождено: {format_size(stats.bytes)}")

                    if not self._match_file_category(entry.name, path, st, config, now):
                        continue

                    if really_delete:
                        err = remove_file(path)
                        if err is not None:
                            stats.skipped += 1
                            stats.skipped_bytes += st.st_size
                            ctx.skip(path, describe_os_error(err))
                            continue

                    stats.bytes += st.st_size
                    stats.files += 1

        if really_delete and config.clean_empty_folders:
            for directory in sorted(subdirs, key=len, reverse=True):
                if ctx.cancelled:
                    break
                if is_protected_path(directory, config.custom_excludes):
                    continue
                try:
                    with os.scandir(directory) as it:
                        if not any(it):
                            os.rmdir(directory)
                except OSError:
                    pass

        return stats

    def _match_file_category(
        self,
        filename: str,
        path: str,
        st: os.stat_result,
        config: DiskCleanConfig,
        now: float,
    ) -> bool:
        lower_name = filename.lower()
        lower_path = path.lower()

        is_temp = config.clean_temp and (
            lower_name.endswith(('.tmp', '.temp', '.bak', '.old')) or
            fnmatch.fnmatch(lower_name, '*.~*') or
            fnmatch.fnmatch(lower_name, '~*.*') or
            any(p in lower_path for p in ('\\temp\\', '\\tmp\\', '\\temporary\\', '/temp/', '/tmp/', '/temporary/'))
        )

        is_cache = config.clean_cache and (
            any(p in lower_path for p in ('\\cache\\', '\\caches\\', '\\code cache\\', '\\gpu cache\\', '\\shadercache\\',
                                         '/cache/', '/caches/', '/code cache/', '/gpu cache/', '/shadercache/'))
        )

        is_logs = config.clean_logs and (
            lower_name.endswith(('.log', '.etl', '.dmp')) or
            any(p in lower_path for p in ('\\logs\\', '\\log\\', '/logs/', '/log/'))
        )

        is_large = False
        if config.clean_large_files:
            size_bytes = st.st_size
            age_seconds = now - st.st_mtime
            min_size_bytes = config.large_file_size_mb * 1024 * 1024
            min_age_seconds = config.large_file_age_days * 24 * 3600
            if size_bytes >= min_size_bytes and age_seconds >= min_age_seconds:
                is_large = True

        return is_temp or is_cache or is_logs or is_large
