"""Вкладка 1: стандартная очистка."""

from __future__ import annotations

import os
import tempfile
from typing import Optional

from ..core.events import Level
from ..core.fs import FsStats, normalize
from ..core.system import service_status, start_service, stop_service, system_root
from ..core.winapi import empty_recycle_bin, recycle_bin_info
from .base import BaseModule, Context, FileCleanModule, ModuleResult, Target


def local_appdata() -> str:
    return os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")


def user_temp() -> str:
    return os.environ.get("TEMP") or os.environ.get("TMP") or tempfile.gettempdir()


def windows_temp() -> str:
    return os.path.join(system_root(), "Temp")


class UserTempModule(FileCleanModule):
    key = "user_temp"
    title = "Временные файлы пользователя (%TEMP%)"
    description = "Остатки установщиков, распакованные архивы и временные файлы программ."

    def targets(self, ctx: Context) -> list[Target]:
        path = user_temp()
        if normalize(path) == normalize(windows_temp()):
            return []  # совпадает с системной папкой — её чистит другой модуль
        return [Target(path, min_age_hours=float(ctx.option("temp_min_age_hours", 0)))]


class SystemTempModule(FileCleanModule):
    key = "system_temp"
    title = r"Системные временные файлы (C:\Windows\Temp)"
    description = "Временные файлы служб и системных установщиков."

    def targets(self, ctx: Context) -> list[Target]:
        return [Target(windows_temp(), min_age_hours=float(ctx.option("temp_min_age_hours", 0)))]


class WindowsUpdateCacheModule(FileCleanModule):
    key = "wu_cache"
    title = "Кэш загрузок Windows Update"
    description = (r"C:\Windows\SoftwareDistribution\Download — уже установленные пакеты обновлений. "
                   "Службы wuauserv и BITS временно останавливаются.")
    SERVICES = ("wuauserv", "bits")

    def __init__(self) -> None:
        self._stopped: list[str] = []

    def targets(self, ctx: Context) -> list[Target]:
        return [Target(os.path.join(system_root(), "SoftwareDistribution", "Download"))]

    def pre_execute(self, ctx: Context) -> None:
        self._stopped = []
        if ctx.dry_run:
            ctx.log("   [Симуляция] Службы wuauserv и BITS были бы временно остановлены.")
            return
        for svc in self.SERVICES:
            if service_status(svc) == "Running":
                ok, info = stop_service(svc)
                if ok:
                    self._stopped.append(svc)
                    ctx.log(f"   Служба {svc} временно остановлена.")
                else:
                    ctx.log(f"   Не удалось остановить {svc}: {info}. Занятые файлы будут пропущены.",
                            Level.WARN)

    def post_execute(self, ctx: Context) -> None:
        for svc in reversed(self._stopped):
            ok, info = start_service(svc)
            ctx.log(f"   Служба {svc} снова запущена." if ok else f"   Не удалось запустить {svc}: {info}",
                    Level.INFO if ok else Level.WARN)
        self._stopped = []


class RecycleBinModule(BaseModule):
    key = "recycle_bin"
    title = "Корзина"
    description = "Очистка корзины на всех дисках (SHEmptyRecycleBinW)."

    def analyze(self, ctx: Context) -> Optional[FsStats]:
        size, count = recycle_bin_info()
        return FsStats(bytes=size, files=count)

    def execute(self, ctx: Context) -> ModuleResult:
        size, count = recycle_bin_info()
        if ctx.dry_run:
            return ModuleResult(freed=size, message=f"[Симуляция] Объектов в корзине: {count}")
        if count == 0:
            return ModuleResult(freed=0, message="Корзина уже пуста")
        ok, info = empty_recycle_bin()
        return ModuleResult(freed=size if ok else 0, success=ok, message=info)


class ThumbnailCacheModule(FileCleanModule):
    key = "thumb_cache"
    title = "Кэш эскизов и иконок Проводника"
    description = ("thumbcache_*.db и iconcache_*.db. Пересоздаются автоматически. "
                   "Файлы, открытые Проводником, будут пропущены.")

    def targets(self, ctx: Context) -> list[Target]:
        explorer = os.path.join(local_appdata(), "Microsoft", "Windows", "Explorer")
        return [
            Target(explorer, kind="glob", pattern="thumbcache_*.db"),
            Target(explorer, kind="glob", pattern="iconcache_*.db"),
            Target(os.path.join(local_appdata(), "IconCache.db"), kind="file"),
        ]


# --- Браузеры -----------------------------------------------------------------

CHROMIUM_BROWSERS = {
    "Google Chrome": ("Google", "Chrome", "User Data"),
    "Microsoft Edge": ("Microsoft", "Edge", "User Data"),
    "Brave": ("BraveSoftware", "Brave-Browser", "User Data"),
}
# Строгий белый список: только кэш. Cookies, Login Data, History, Sessions,
# Local Storage и т.д. не затрагиваются никогда.
CHROMIUM_CACHE_DIRS = ("Cache", "Code Cache", "GPUCache")
FIREFOX_CACHE_DIR = "cache2"
ALLOWED_CACHE_NAMES = {n.lower() for n in (*CHROMIUM_CACHE_DIRS, FIREFOX_CACHE_DIR)}
PROTECTED_NAMES = {
    "cookies", "network", "login data", "history", "web data", "sessions", "session storage",
    "local storage", "indexeddb", "extensions", "bookmarks", "preferences",
    "cookies.sqlite", "places.sqlite", "logins.json", "key4.db", "sessionstore-backups",
}


def is_safe_cache_path(path: str) -> bool:
    """Последний компонент пути — из белого списка, и в пути нет защищённых имён."""
    parts = [p.lower() for p in os.path.normpath(path).replace("\\", "/").split("/") if p]
    if not parts or parts[-1] not in ALLOWED_CACHE_NAMES:
        return False
    return not any(p in PROTECTED_NAMES for p in parts)


def _chromium_profiles(user_data: str) -> list[str]:
    profiles = []
    try:
        with os.scandir(user_data) as it:
            for entry in it:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                name = entry.name
                if (name == "Default" or name.startswith("Profile ") or name in ("Guest Profile", "System Profile")
                        or os.path.isfile(os.path.join(entry.path, "Preferences"))):
                    profiles.append(entry.path)
    except OSError:
        pass
    return profiles


def browser_cache_targets(base: Optional[str] = None) -> list[Target]:
    base = base or local_appdata()
    targets: list[Target] = []
    for browser, rel in CHROMIUM_BROWSERS.items():
        user_data = os.path.join(base, *rel)
        for profile in _chromium_profiles(user_data):
            for cache in CHROMIUM_CACHE_DIRS:
                path = os.path.join(profile, cache)
                if os.path.isdir(path) and is_safe_cache_path(path):
                    targets.append(Target(path, label=f"{browser} [{os.path.basename(profile)}] {cache}"))
    ff_profiles = os.path.join(base, "Mozilla", "Firefox", "Profiles")
    try:
        with os.scandir(ff_profiles) as it:
            for entry in it:
                path = os.path.join(entry.path, FIREFOX_CACHE_DIR)
                if entry.is_dir(follow_symlinks=False) and os.path.isdir(path) and is_safe_cache_path(path):
                    targets.append(Target(path, label=f"Firefox [{entry.name}] cache2"))
    except OSError:
        pass
    return targets


class BrowserCacheModule(FileCleanModule):
    key = "browser_cache"
    title = "Кэш браузеров (Chrome, Edge, Brave, Firefox)"
    description = ("Только Cache / Code Cache / GPUCache (Firefox: cache2). Cookies, пароли, история "
                   "и сессии не затрагиваются. Закройте браузеры для полной очистки.")

    def targets(self, ctx: Context) -> list[Target]:
        return browser_cache_targets()

    def finish_message(self, stats: FsStats) -> str:
        if stats.skipped:
            return f"Пропущено {stats.skipped} файлов — вероятно, браузер открыт."
        return ""


STANDARD_MODULES = (
    UserTempModule,
    SystemTempModule,
    WindowsUpdateCacheModule,
    RecycleBinModule,
    ThumbnailCacheModule,
    BrowserCacheModule,
)
