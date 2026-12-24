"""Фоновая проверка и автообновление PC Optimizer через GitHub Releases."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Callable, Optional
import urllib.request
import webbrowser

APP_VERSION = "2.0.0"
RELEASES_API_URL = "https://api.github.com/repos/miQa0/pcopti/releases/latest"
USER_AGENT = "PCOptimizer"
CHUNK_SIZE = 65536  # 64 КБ


def parse_version(version: str) -> tuple[int, int, int]:
    """Преобразует строку версии ('v2.1.3', '2.0', 'v2.1.0-beta') в кортеж (major, minor, patch)."""
    cleaned = (version or "").strip().lstrip("vV")
    nums = [int(m) for m in re.findall(r"\d+", cleaned)[:3]]
    while len(nums) < 3:
        nums.append(0)
    return nums[0], nums[1], nums[2]


def is_newer_version(latest: str, current: str) -> bool:
    """Возвращает True, если версия latest строго новее current."""
    return parse_version(latest) > parse_version(current)


def check_for_updates(current_version: str = APP_VERSION) -> Optional[dict[str, str]]:
    """Проверяет последний релиз на GitHub.

    При наличии более новой версии возвращает словарь:
    {"version": str, "notes": str, "download_url": str, "html_url": str}.
    При отсутствии обновлений или любой сетевой ошибке возвращает None.
    """
    try:
        req = urllib.request.Request(
            RELEASES_API_URL,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/vnd.github+json",
            },
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data: dict[str, Any] = json.loads(raw)
        if not isinstance(data, dict):
            return None

        tag_name = str(data.get("tag_name") or "").strip()
        if not tag_name:
            return None
        latest_version = tag_name.lstrip("vV")
        if not is_newer_version(latest_version, current_version):
            return None

        download_url = ""
        assets = data.get("assets")
        if isinstance(assets, list):
            for asset in assets:
                if not isinstance(asset, dict):
                    continue
                name = str(asset.get("name") or "")
                url = str(asset.get("browser_download_url") or "")
                if name.lower().endswith(".exe") and url:
                    download_url = url
                    break

        return {
            "version": latest_version,
            "notes": str(data.get("body") or "").strip(),
            "download_url": download_url,
            "html_url": str(data.get("html_url") or ""),
        }
    except Exception:
        return None


def download_and_apply_update(
    download_url: str,
    progress_cb: Optional[Callable[[float], None]] = None,
    html_url: str = "",
) -> None:
    """Скачивает обновление и перезапускает .exe (или открывает релиз в браузере в dev-режиме)."""
    if not getattr(sys, "frozen", False):
        target_url = html_url or download_url
        if target_url:
            webbrowser.open(target_url)
        if progress_cb is not None:
            progress_cb(1.0)
        return

    if not download_url:
        if html_url:
            webbrowser.open(html_url)
        return

    temp_dir = Path(tempfile.gettempdir())
    new_exe = temp_dir / "PCOptimizer_new.exe"
    bat_path = temp_dir / "pcopti_update.bat"
    current_exe = Path(sys.executable).resolve()

    req = urllib.request.Request(download_url, headers={"User-Agent": USER_AGENT}, method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        total_hdr = resp.headers.get("Content-Length")
        total_size = int(total_hdr) if (total_hdr and total_hdr.isdigit()) else 0
        downloaded = 0
        with open(new_exe, "wb") as out:
            while True:
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)
                if progress_cb is not None and total_size > 0:
                    progress_cb(min(1.0, downloaded / total_size))

    if progress_cb is not None:
        progress_cb(1.0)

    pid = os.getpid()
    bat_content = (
        "@echo off\r\n"
        "setlocal\r\n"
        "ping 127.0.0.1 -n 3 > nul\r\n"
        f"taskkill /PID {pid} /F > nul 2>&1\r\n"
        "ping 127.0.0.1 -n 2 > nul\r\n"
        f'move /y "{new_exe}" "{current_exe}" > nul\r\n'
        f'start "" "{current_exe}"\r\n'
        'del "%~f0"\r\n'
    )
    bat_path.write_text(bat_content, encoding="utf-8")

    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)

    subprocess.Popen(
        ["cmd.exe", "/c", str(bat_path)],
        creationflags=creationflags,
        close_fds=True,
    )
    os._exit(0)
