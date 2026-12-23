"""Вкладка 2: глубокая оптимизация."""

from __future__ import annotations

import os

from ..core.events import Level
from ..core.fs import format_size
from ..core.system import (disk_free, format_cmd, run, run_powershell, run_streaming,
                           system_drive, system_root, windows_tool)
from .base import BaseModule, Context, FileCleanModule, ModuleResult, Target
from .standard import local_appdata

# Коды возврата, которые означают успех (3010 — нужна перезагрузка).
OK_CODES = (0, 3010)


def program_data() -> str:
    return os.environ.get("ProgramData") or r"C:\ProgramData"


def local_low() -> str:
    return os.path.join(os.path.dirname(local_appdata()), "LocalLow")


class DismComponentCleanupModule(BaseModule):
    key = "dism"
    group = "deep"
    title = "Очистка хранилища компонентов WinSxS (DISM)"
    description = ("Dism.exe /Online /Cleanup-Image /StartComponentCleanup — удаляет устаревшие версии "
                   "компонентов после обновлений. Вывод DISM транслируется в лог.")
    warning = "Может занять 10–40 минут. Прерывать нельзя."
    analyzable = False
    long_running = True

    def execute(self, ctx: Context) -> ModuleResult:
        dism = windows_tool("Dism.exe")
        if ctx.dry_run:
            ctx.log("   [Симуляция] Вместо очистки выполняется безопасный анализ хранилища "
                    "(/AnalyzeComponentStore).", Level.WARN)
            cmd = [dism, "/Online", "/Cleanup-Image", "/AnalyzeComponentStore", "/English"]
        else:
            cmd = [dism, "/Online", "/Cleanup-Image", "/StartComponentCleanup", "/English"]
        ctx.log(f"   > {format_cmd(cmd)}", Level.CMD)
        ctx.indeterminate("DISM: подготовка…")
        before = disk_free(system_drive())
        rc = run_streaming(
            cmd,
            on_line=lambda line: ctx.log(f"   {line}", Level.CMD),
            on_progress=lambda pct: ctx.sub_progress(pct / 100.0, f"DISM: {pct:.1f}%"),
        )
        freed = 0 if ctx.dry_run else max(0, disk_free(system_drive()) - before)
        if rc in OK_CODES:
            note = " Требуется перезагрузка." if rc == 3010 else ""
            return ModuleResult(freed=freed, message=f"DISM завершён успешно (≈{format_size(freed)}).{note}")
        return ModuleResult(freed=freed, success=False, message=f"DISM завершился с кодом {rc}.")


class SystemLogsModule(FileCleanModule):
    key = "sys_logs"
    group = "deep"
    title = "Системные логи, отчёты WER и дампы памяти"
    description = (r"C:\Windows\Logs, C:\ProgramData\Microsoft\Windows\WER, C:\Windows\Minidump, "
                   "MEMORY.DMP, LiveKernelReports. Используемые системой логи будут пропущены.")
    default_enabled = True

    def targets(self, ctx: Context) -> list[Target]:
        root = system_root()
        return [
            Target(os.path.join(root, "Logs")),
            Target(os.path.join(program_data(), "Microsoft", "Windows", "WER")),
            Target(os.path.join(root, "Minidump")),
            Target(os.path.join(root, "MEMORY.DMP"), kind="file"),
            Target(os.path.join(root, "LiveKernelReports")),
        ]


class ShaderCacheModule(FileCleanModule):
    key = "shader_cache"
    group = "deep"
    title = "Кэш шейдеров видеокарт (NVIDIA / AMD / DirectX)"
    description = ("Также Intel ShaderCache. Помогает при статтерах из-за повреждённого кэша после обновления драйвера. "
                   "При первом запуске игр шейдеры будут собраны заново. Закройте игры перед очисткой.")

    def targets(self, ctx: Context) -> list[Target]:
        la, low, pd = local_appdata(), local_low(), program_data()
        paths = [
            (os.path.join(la, "NVIDIA", "DXCache"), "NVIDIA DXCache"),
            (os.path.join(la, "NVIDIA", "GLCache"), "NVIDIA GLCache"),
            (os.path.join(low, "NVIDIA", "PerDriverVersion", "DXCache"), "NVIDIA PerDriver DXCache"),
            (os.path.join(low, "NVIDIA", "PerDriverVersion", "GLCache"), "NVIDIA PerDriver GLCache"),
            (os.path.join(pd, "NVIDIA Corporation", "NV_Cache"), "NVIDIA NV_Cache"),
            (os.path.join(la, "AMD", "DxCache"), "AMD DxCache"),
            (os.path.join(la, "AMD", "DxcCache"), "AMD DxcCache"),
            (os.path.join(la, "AMD", "GLCache"), "AMD GLCache"),
            (os.path.join(la, "AMD", "VkCache"), "AMD VkCache"),
            (os.path.join(la, "Intel", "ShaderCache"), "Intel ShaderCache"),
            (os.path.join(la, "D3DSCache"), "DirectX Shader Cache (D3DSCache)"),
        ]
        return [Target(p, label=label) for p, label in paths]


class NetworkResetModule(BaseModule):
    key = "network"
    group = "deep"
    title = "Сброс сетевого кэша (DNS, ARP)"
    description = "ipconfig /flushdns и очистка ARP-таблицы. Безопасно, соединение не разрывается."
    analyzable = False

    def execute(self, ctx: Context) -> ModuleResult:
        commands = [
            ("Очистка DNS-кэша", [windows_tool("ipconfig.exe"), "/flushdns"]),
            ("Очистка ARP-кэша", [windows_tool("netsh.exe"), "interface", "ip", "delete", "arpcache"]),
        ]
        all_ok = True
        for title, cmd in commands:
            if ctx.dry_run:
                ctx.log(f"   [Симуляция] {title}: {format_cmd(cmd)}", Level.CMD)
                continue
            ctx.log(f"   > {format_cmd(cmd)}", Level.CMD)
            rc, out = run(cmd, timeout=60)
            for line in out.splitlines():
                if line.strip():
                    ctx.log(f"   {line.strip()}", Level.CMD)
            if rc != 0:
                all_ok = False
                ctx.log(f"   {title}: код возврата {rc}", Level.WARN)
        return ModuleResult(success=all_ok, message="Сетевой кэш сброшен" if all_ok else "Часть команд не выполнена")


class CompactOSModule(BaseModule):
    key = "compact_os"
    group = "deep"
    title = "Сжатие системных файлов (CompactOS)"
    description = ("compact.exe /CompactOS:always — экономит 2–6 ГБ на SSD с минимальной нагрузкой на CPU. "
                   "Отменяется командой compact /CompactOS:never.")
    warning = "Может занять 10–30 минут. Не рекомендуется на медленных HDD."
    default_enabled = False
    analyzable = False
    long_running = True

    def execute(self, ctx: Context) -> ModuleResult:
        compact = windows_tool("compact.exe")
        rc, out = run([compact, "/CompactOS:query"], timeout=120)
        for line in out.splitlines():
            if line.strip():
                ctx.log(f"   {line.strip()}", Level.CMD)
        cmd = [compact, "/CompactOS:always"]
        if ctx.dry_run:
            ctx.log(f"   [Симуляция] Была бы выполнена команда: {format_cmd(cmd)}", Level.CMD)
            return ModuleResult(message="[Симуляция] Состояние CompactOS проверено")
        ctx.log(f"   > {format_cmd(cmd)}", Level.CMD)
        ctx.indeterminate("CompactOS: сжатие системных файлов…")
        before = disk_free(system_drive())
        rc = run_streaming(cmd, on_line=lambda line: ctx.log(f"   {line}", Level.CMD))
        freed = max(0, disk_free(system_drive()) - before)
        if rc == 0:
            return ModuleResult(freed=freed, message=f"CompactOS включён (≈{format_size(freed)})")
        return ModuleResult(freed=freed, success=False, message=f"compact.exe завершился с кодом {rc}")


class TelemetryModule(BaseModule):
    key = "telemetry"
    group = "deep"
    title = "Отключение телеметрии и фоновых задач сбора данных"
    description = ("Службы DiagTrack и dmwappushservice → «Отключена»; задачи планировщика CEIP, "
                   "Compatibility Appraiser, DiskDiagnostic → отключены. Команды отката пишутся в лог.")
    default_enabled = False
    analyzable = False

    SERVICES = ("DiagTrack", "dmwappushservice")
    TASKS = (
        r"\Microsoft\Windows\Application Experience\Microsoft Compatibility Appraiser",
        r"\Microsoft\Windows\Application Experience\ProgramDataUpdater",
        r"\Microsoft\Windows\Customer Experience Improvement Program\Consolidator",
        r"\Microsoft\Windows\Customer Experience Improvement Program\UsbCeip",
        r"\Microsoft\Windows\Autochk\Proxy",
        r"\Microsoft\Windows\DiskDiagnostic\Microsoft-Windows-DiskDiagnosticDataCollector",
    )

    def execute(self, ctx: Context) -> ModuleResult:
        schtasks = windows_tool("schtasks.exe")
        changed = 0
        failures = 0

        for svc in self.SERVICES:
            if ctx.dry_run:
                ctx.log(f"   [Симуляция] Служба {svc} была бы остановлена и отключена.", Level.CMD)
                continue
            rc, out, err = run_powershell(
                f"$s = Get-Service -Name '{svc}' -ErrorAction SilentlyContinue\n"
                "if (-not $s) { 'MISSING' } else {\n"
                f"  try {{ Stop-Service -Name '{svc}' -Force -ErrorAction SilentlyContinue\n"
                f"        Set-Service -Name '{svc}' -StartupType Disabled -ErrorAction Stop; 'OK' }}\n"
                "  catch { 'ERR: ' + $_.Exception.Message } }",
                timeout=90,
            )
            result = out.strip().splitlines()[-1] if out.strip() else err.strip()
            if result == "OK":
                changed += 1
                ctx.log(f"   Служба {svc}: отключена.", Level.OK)
            elif result == "MISSING":
                ctx.log(f"   Служба {svc}: отсутствует в системе.", Level.DEBUG)
            else:
                failures += 1
                ctx.log(f"   Служба {svc}: {result}", Level.WARN)

        for task in self.TASKS:
            if ctx.cancelled:
                break
            rc, _ = run([schtasks, "/Query", "/TN", task], timeout=30)
            if rc != 0:
                ctx.log(f"   Задача не найдена: {task}", Level.DEBUG)
                continue
            if ctx.dry_run:
                ctx.log(f"   [Симуляция] Задача была бы отключена: {task}", Level.CMD)
                continue
            rc, out = run([schtasks, "/Change", "/TN", task, "/Disable"], timeout=30)
            if rc == 0:
                changed += 1
                ctx.log(f"   Задача отключена: {task}", Level.OK)
            else:
                failures += 1
                ctx.log(f"   Не удалось отключить {task}: {out.strip()}", Level.WARN)

        if not ctx.dry_run:
            ctx.log("   Откат: Set-Service DiagTrack -StartupType Automatic; "
                    "schtasks /Change /TN \"<задача>\" /Enable — или через точку восстановления.", Level.DEBUG)
        return ModuleResult(success=failures == 0,
                            message=f"Изменено объектов: {changed}" + (f", ошибок: {failures}" if failures else ""))


DEEP_MODULES = (
    DismComponentCleanupModule,
    SystemLogsModule,
    ShaderCacheModule,
    NetworkResetModule,
    CompactOSModule,
    TelemetryModule,
)
