"""Модуль деинсталляции программ и поиска остаточных папок."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from typing import Iterable, Optional

from ..core.events import Level
from ..core.fs import FsStats, format_size, normalize
from .base import BaseModule, Context, ModuleResult
from .custom_remover import inspect_paths, is_blacklisted, remove_paths

try:
    import winreg
except ImportError:  # pragma: no cover - не Windows
    winreg = None  # type: ignore[assignment]


UNINSTALL_SUBKEYS: tuple[tuple[str, str], ...] = (
    ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ("HKLM_WOW64", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    ("HKCU", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
)

# Общие слова и названия, по которым нельзя искать остаточные папки, чтобы не задеть чужие данные.
_GENERIC_NAMES = {
    "app",
    "apps",
    "bin",
    "common",
    "common files",
    "data",
    "default",
    "desktop",
    "files",
    "games",
    "microsoft",
    "microsoft corporation",
    "program",
    "programs",
    "setup",
    "software",
    "system",
    "temp",
    "update",
    "windows",
}

_VERSION_SUFFIX_RE = re.compile(r"\s+\(?v?\d+(?:\.\d+)*\)?.*$", re.IGNORECASE)
_CLEAN_TOKEN_RE = re.compile(r"[^a-zа-яё0-9]+", re.IGNORECASE)


@dataclass
class InstalledProgram:
    name: str
    publisher: str = ""
    version: str = ""
    size_bytes: int = 0
    uninstall_string: str = ""
    quiet_uninstall_string: str = ""
    install_location: str = ""
    registry_key: str = ""
    source: str = ""


def _read_reg_value(key, name: str, default=None):
    try:
        value, _ = winreg.QueryValueEx(key, name)
        return value
    except OSError:
        return default


def _hive_by_label(label: str):
    if winreg is None:
        return None
    if label.startswith("HKLM"):
        return winreg.HKEY_LOCAL_MACHINE
    if label == "HKCU":
        return winreg.HKEY_CURRENT_USER
    return None


def list_installed_programs() -> list[InstalledProgram]:
    """Читает список установленных программ из 3 веток реестра Uninstall."""
    if winreg is None:
        return []

    programs: list[InstalledProgram] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for label, subkey_path in UNINSTALL_SUBKEYS:
        hive = _hive_by_label(label)
        if hive is None:
            continue
        try:
            root_key = winreg.OpenKey(hive, subkey_path)
        except OSError:
            continue

        with root_key:
            try:
                num_subkeys = winreg.QueryInfoKey(root_key)[0]
            except OSError:
                continue

            for idx in range(num_subkeys):
                try:
                    child_name = winreg.EnumKey(root_key, idx)
                    child_key = winreg.OpenKey(root_key, child_name)
                except OSError:
                    continue

                with child_key:
                    display_name = str(_read_reg_value(child_key, "DisplayName", "") or "").strip()
                    if not display_name:
                        continue

                    publisher = str(_read_reg_value(child_key, "Publisher", "") or "").strip()
                    version = str(_read_reg_value(child_key, "DisplayVersion", "") or "").strip()
                    uninstall_str = str(_read_reg_value(child_key, "UninstallString", "") or "").strip()
                    quiet_str = str(_read_reg_value(child_key, "QuietUninstallString", "") or "").strip()
                    install_loc = str(_read_reg_value(child_key, "InstallLocation", "") or "").strip()

                    raw_size = _read_reg_value(child_key, "EstimatedSize", 0)
                    try:
                        # Windows хранит EstimatedSize в килобайтах.
                        size_bytes = max(0, int(raw_size)) * 1024
                    except (TypeError, ValueError):
                        size_bytes = 0

                    dedup = (display_name.lower(), version.lower(), publisher.lower())
                    if dedup in seen_keys:
                        continue
                    seen_keys.add(dedup)

                    programs.append(
                        InstalledProgram(
                            name=display_name,
                            publisher=publisher,
                            version=version,
                            size_bytes=size_bytes,
                            uninstall_string=uninstall_str,
                            quiet_uninstall_string=quiet_str,
                            install_location=install_loc,
                            registry_key=f"{subkey_path}\\{child_name}",
                            source=label,
                        )
                    )

    programs.sort(key=lambda p: p.name.lower())
    return programs


def _normalize_match_text(text: str) -> str:
    cleaned = _CLEAN_TOKEN_RE.sub(" ", text.lower()).strip()
    return " ".join(cleaned.split())


def _candidate_terms(program: InstalledProgram) -> list[str]:
    """Формирует безопасные поисковые строки по имени программы и издателю."""
    raw_candidates = [
        program.name,
        _VERSION_SUFFIX_RE.sub("", program.name),
        program.publisher,
    ]
    terms: list[str] = []
    for raw in raw_candidates:
        norm = _normalize_match_text(raw)
        if len(norm) < 3 or norm in _GENERIC_NAMES:
            continue
        if norm not in terms:
            terms.append(norm)
    return terms


def _default_leftover_roots() -> list[str]:
    candidates = [
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("APPDATA", ""),
        os.environ.get("ProgramData", ""),
        os.environ.get("ProgramFiles", ""),
        os.environ.get("ProgramFiles(x86)", ""),
    ]
    roots: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        if not path or not os.path.isdir(path):
            continue
        norm = normalize(path)
        if norm not in seen:
            seen.add(norm)
            roots.append(path)
    return roots


def _matches_program(folder_name: str, terms: list[str]) -> bool:
    norm_folder = _normalize_match_text(folder_name)
    if len(norm_folder) < 3 or norm_folder in _GENERIC_NAMES:
        return False
    for term in terms:
        if norm_folder == term:
            return True
        # Более строгое вхождение: только когда термин достаточно длинный.
        if len(term) >= 4 and (term in norm_folder or (len(norm_folder) >= 4 and norm_folder in term)):
            return True
    return False


def _is_reparse_point_entry(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
        return bool(attrs & 0x400)
    except OSError:
        return True


def find_leftovers(
    program: InstalledProgram,
    *,
    search_roots: Optional[Iterable[str]] = None,
) -> list[str]:
    """Ищет возможные остаточные папки программы (НЕ удаляет их)."""
    terms = _candidate_terms(program)
    if not terms:
        return []

    roots = list(search_roots) if search_roots is not None else _default_leftover_roots()
    found: list[str] = []
    seen: set[str] = set()

    def _add(path: str) -> None:
        if is_blacklisted(path) is not None:
            return
        norm = normalize(path)
        if norm not in seen:
            seen.add(norm)
            found.append(path)

    # Имя программы отдельно для проверки вложенности <Издатель>\<Программа>.
    prog_terms = [
        _normalize_match_text(s)
        for s in (program.name, _VERSION_SUFFIX_RE.sub("", program.name))
    ]
    prog_terms = [t for t in prog_terms if len(t) >= 3 and t not in _GENERIC_NAMES]
    pub_term = _normalize_match_text(program.publisher)

    for root in roots:
        if not os.path.isdir(root):
            continue
        try:
            with os.scandir(root) as iterator:
                entries = list(iterator)
        except OSError:
            continue

        for entry in entries:
            if _is_reparse_point_entry(entry):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue

            entry_norm = _normalize_match_text(entry.name)
            # Если имя папки совпадает с издателем (включая Microsoft), проверяем только вложенные папки программы.
            if pub_term and entry_norm == pub_term and prog_terms:
                try:
                    with os.scandir(entry.path) as sub_iter:
                        for sub in sub_iter:
                            if _is_reparse_point_entry(sub):
                                continue
                            try:
                                if sub.is_dir(follow_symlinks=False) and _matches_program(sub.name, prog_terms):
                                    _add(sub.path)
                            except OSError:
                                continue
                except OSError:
                    pass
                continue

            if _matches_program(entry.name, terms):
                _add(entry.path)

    found.sort(key=str.lower)
    return found


def uninstall_program(
    program: InstalledProgram,
    ctx: Context,
    *,
    quiet: bool = False,
    timeout: Optional[float] = 600.0,
) -> ModuleResult:
    """Запускает деинсталляцию программы с учётом dry_run и флага тихого удаления."""
    if quiet and program.quiet_uninstall_string:
        cmd = program.quiet_uninstall_string
    else:
        cmd = program.uninstall_string or program.quiet_uninstall_string

    if not cmd:
        msg = f"Для «{program.name}» не найдена команда удаления"
        ctx.log(msg, Level.WARN)
        return ModuleResult(freed=0, success=False, message=msg)

    if ctx.dry_run:
        mode = "тихая" if (quiet and program.quiet_uninstall_string) else "обычная"
        msg = f"[DRY-RUN] Деинсталляция «{program.name}» ({mode}): {cmd}"
        ctx.log(msg, Level.INFO)
        return ModuleResult(freed=0, success=True, message=msg)

    ctx.log(f"Запуск деинсталляции «{program.name}»: {cmd}", Level.INFO)
    try:
        completed = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        msg = f"Деинсталлятор «{program.name}» превысил время ожидания ({timeout} с)"
        ctx.log(msg, Level.ERROR)
        return ModuleResult(freed=0, success=False, message=msg)
    except OSError as exc:
        msg = f"Не удалось запустить деинсталлятор «{program.name}»: {exc}"
        ctx.log(msg, Level.ERROR)
        return ModuleResult(freed=0, success=False, message=msg)

    if completed.returncode == 0:
        msg = f"Программа «{program.name}» удалена (код 0)"
        ctx.log(msg, Level.INFO)
        return ModuleResult(freed=program.size_bytes, success=True, message=msg)

    msg = f"Деинсталлятор «{program.name}» завершился с кодом {completed.returncode}"
    ctx.log(msg, Level.WARN)
    return ModuleResult(freed=0, success=False, message=msg)


def remove_leftovers(
    confirmed_paths: Iterable[str],
    ctx: Context,
    *,
    use_recycle_bin: bool = False,
) -> ModuleResult:
    """Удаляет ТОЛЬКО переданный пользователем список подтверждённых остаточных путей."""
    paths = list(confirmed_paths)
    if not paths:
        return ModuleResult(freed=0, success=True, message="Нет подтверждённых остаточных путей", skipped=0)
    return remove_paths(paths, ctx, use_recycle_bin=use_recycle_bin)


class UninstallerModule(BaseModule):
    """Модуль удаления установленных программ и подтверждённых остатков."""

    key = "uninstaller"
    title = "Деинсталлятор программ"
    description = "Чтение списка программ из реестра, удаление и очистка подтверждённых остаточных папок."
    group = "deep"
    default_enabled = False
    analyzable = True
    modifies_system = True
    warning = "Удаление программ и их остаточных папок может повлиять на работу других приложений."

    def __init__(
        self,
        program: Optional[InstalledProgram] = None,
        *,
        quiet: bool = False,
        confirmed_leftovers: Optional[Iterable[str]] = None,
        use_recycle_bin: bool = False,
    ) -> None:
        self.program = program
        self.quiet = quiet
        self.confirmed_leftovers: list[str] = list(confirmed_leftovers) if confirmed_leftovers is not None else []
        self.use_recycle_bin = use_recycle_bin

    def analyze(self, ctx: Context) -> Optional[FsStats]:
        leftovers = ctx.option("confirmed_leftovers", self.confirmed_leftovers)
        total = FsStats()
        if not leftovers:
            return total
        for info in inspect_paths(leftovers, ctx):
            if info.blocked_reason:
                total.skipped += 1
                continue
            total.bytes += info.size_bytes
            total.files += info.files
        return total

    def execute(self, ctx: Context) -> ModuleResult:
        program: Optional[InstalledProgram] = ctx.option("program", self.program)
        quiet = bool(ctx.option("quiet", self.quiet))
        confirmed_leftovers = list(ctx.option("confirmed_leftovers", self.confirmed_leftovers))
        use_recycle_bin = bool(ctx.option("use_recycle_bin", self.use_recycle_bin))

        freed = 0
        skipped = 0
        messages: list[str] = []
        success = True

        if program is not None:
            res = uninstall_program(program, ctx, quiet=quiet)
            freed += res.freed
            skipped += res.skipped
            success = res.success
            if res.message:
                messages.append(res.message)

        if confirmed_leftovers and not ctx.cancelled:
            left_res = remove_leftovers(confirmed_leftovers, ctx, use_recycle_bin=use_recycle_bin)
            freed += left_res.freed
            skipped += left_res.skipped
            success = success and left_res.success
            if left_res.message:
                messages.append(left_res.message)

        if not messages:
            messages.append("Не выбрана программа и не переданы остаточные пути")
        else:
            ctx.log(f"Итого по деинсталлятору: {format_size(freed)}", Level.DEBUG)

        return ModuleResult(freed=freed, success=success, message="; ".join(messages), skipped=skipped)
