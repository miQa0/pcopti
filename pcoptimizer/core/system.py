"""Запуск системных команд Windows (DISM, compact, ipconfig, PowerShell, службы)."""

from __future__ import annotations

import base64
import codecs
import os
import re
import shutil
import subprocess
from typing import Callable, Optional, Sequence

from .admin import IS_WINDOWS

CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

# Строки прогресса DISM выглядят так: "[=====        18.4%         ]"
_PROGRESS_RE = re.compile(r"(\d{1,3}(?:[.,]\d+)?)\s*%")
_LINE_SPLIT_RE = re.compile(r"[\r\n]")


def console_encoding() -> str:
    """OEM-кодировка консоли (cp866 для русской Windows)."""
    if IS_WINDOWS:
        try:
            import ctypes

            cp = ctypes.windll.kernel32.GetOEMCP()  # type: ignore[attr-defined]
            if cp:
                return f"cp{cp}"
        except Exception:
            pass
        return "cp866"
    return "utf-8"


def system_root() -> str:
    return os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"


def system_drive() -> str:
    return (os.environ.get("SystemDrive") or "C:") + "\\"


def windows_tool(relative: str) -> str:
    """Полный путь к системной утилите.

    Для 32-битного Python на 64-битной Windows используется Sysnative,
    иначе DISM откажется обслуживать 64-битную ОС.
    """
    root = system_root()
    sysnative = os.path.join(root, "Sysnative", relative)
    if os.path.exists(sysnative):
        return sysnative
    system32 = os.path.join(root, "System32", relative)
    if os.path.exists(system32):
        return system32
    return os.path.basename(relative)


def disk_free(path: Optional[str] = None) -> int:
    try:
        return shutil.disk_usage(path or system_drive()).free
    except OSError:
        return 0


def format_cmd(cmd: Sequence[str]) -> str:
    return subprocess.list2cmdline([os.path.basename(cmd[0])] + list(cmd[1:]))


def run(cmd: Sequence[str], timeout: Optional[float] = 300) -> tuple[int, str]:
    """Запускает команду и возвращает (код возврата, вывод)."""
    try:
        cp = subprocess.run(
            list(cmd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, timeout=timeout, creationflags=CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        return 127, f"Команда не найдена: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, f"Превышено время ожидания ({timeout} с)"
    except OSError as exc:
        return 1, f"Ошибка запуска: {exc}"
    return cp.returncode, cp.stdout.decode(console_encoding(), errors="replace")


def run_streaming(
    cmd: Sequence[str],
    on_line: Callable[[str], None],
    on_progress: Optional[Callable[[float], None]] = None,
    encoding: Optional[str] = None,
) -> int:
    """Запускает команду и передаёт её stdout построчно В РЕАЛЬНОМ ВРЕМЕНИ.

    Понимает и \\n, и \\r (DISM перерисовывает строку прогресса через \\r).
    Строки прогресса не засоряют лог: они передаются в on_progress, а в лог
    попадает отметка каждые 10%.
    """
    try:
        proc = subprocess.Popen(
            list(cmd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        on_line(f"Команда не найдена: {cmd[0]}")
        return 127
    except OSError as exc:
        on_line(f"Ошибка запуска: {exc}")
        return 1

    decoder = codecs.getincrementaldecoder(encoding or console_encoding())(errors="replace")
    buffer = ""
    last_logged_decile = -1

    def handle(raw: str) -> None:
        nonlocal last_logged_decile
        line = raw.strip()
        if not line:
            return
        match = _PROGRESS_RE.search(line)
        if match and line.startswith("["):
            pct = float(match.group(1).replace(",", "."))
            if on_progress is not None:
                on_progress(pct)
            decile = int(pct // 10)
            if decile != last_logged_decile:
                last_logged_decile = decile
                on_line(f"Прогресс: {pct:.1f}%")
            return
        on_line(line)

    assert proc.stdout is not None
    while True:
        chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
        if not chunk:
            break
        buffer += decoder.decode(chunk)
        parts = _LINE_SPLIT_RE.split(buffer)
        buffer = parts.pop()  # последний, возможно, неполный фрагмент
        for part in parts:
            handle(part)
    buffer += decoder.decode(b"", final=True)
    if buffer:
        handle(buffer)
    proc.stdout.close()
    return proc.wait()


def powershell_exe() -> str:
    # Checkpoint-Computer есть только в Windows PowerShell 5.1 (не в pwsh 7).
    return windows_tool(r"WindowsPowerShell\v1.0\powershell.exe")


def run_powershell(script: str, timeout: Optional[float] = 300) -> tuple[int, str, str]:
    """Выполняет скрипт через -EncodedCommand. Возвращает (код, stdout, stderr)."""
    prefix = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
        "$ProgressPreference = 'SilentlyContinue'\n"
    )
    encoded = base64.b64encode((prefix + script).encode("utf-16-le")).decode("ascii")
    cmd = [powershell_exe(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-EncodedCommand", encoded]
    try:
        cp = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            timeout=timeout, creationflags=CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        return 127, "", "powershell.exe не найден"
    except subprocess.TimeoutExpired:
        return 124, "", f"Превышено время ожидания PowerShell ({timeout} с)"
    except OSError as exc:
        return 1, "", str(exc)
    out = cp.stdout.decode("utf-8", errors="replace").lstrip("\ufeff")
    err = cp.stderr.decode("utf-8", errors="replace")
    return cp.returncode, out, err


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def service_status(name: str) -> Optional[str]:
    """'Running' / 'Stopped' / ... / 'Missing' или None при ошибке."""
    rc, out, _ = run_powershell(
        f"$s = Get-Service -Name {_ps_quote(name)} -ErrorAction SilentlyContinue; "
        "if ($s) { [string]$s.Status } else { 'Missing' }",
        timeout=60,
    )
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    return lines[-1] if lines else None


def stop_service(name: str) -> tuple[bool, str]:
    q = _ps_quote(name)
    rc, out, err = run_powershell(
        f"try {{ Stop-Service -Name {q} -Force -ErrorAction Stop; "
        f"(Get-Service -Name {q}).WaitForStatus('Stopped', [TimeSpan]::FromSeconds(30)); 'OK' }} "
        "catch { 'ERR: ' + $_.Exception.Message }",
        timeout=90,
    )
    text = out.strip().splitlines()[-1] if out.strip() else err.strip()
    return text == "OK", text


def start_service(name: str) -> tuple[bool, str]:
    q = _ps_quote(name)
    rc, out, err = run_powershell(
        f"try {{ Start-Service -Name {q} -ErrorAction Stop; 'OK' }} "
        "catch { 'ERR: ' + $_.Exception.Message }",
        timeout=90,
    )
    text = out.strip().splitlines()[-1] if out.strip() else err.strip()
    return text == "OK", text
