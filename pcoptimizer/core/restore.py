"""Создание точки восстановления Windows с обработкой 24-часового лимита.

Windows по умолчанию не создаёт точку, если предыдущая была создана менее
24 часов назад (параметр реестра SystemRestoreCreationFrequency, минуты).
Checkpoint-Computer в этом случае НЕ выбрасывает ошибку, а лишь пишет
предупреждение — поэтому факт создания проверяется по SequenceNumber.

Опционально лимит снимается ВРЕМЕННО: значение ставится в 0, точка
создаётся, затем в блоке finally исходное значение восстанавливается.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

from .admin import IS_WINDOWS
from .system import run_powershell

RESTORE_DESCRIPTION = "PC Optimizer Backup"

_PS_TEMPLATE = r"""
$ErrorActionPreference = 'Stop'
$desc   = '__DESC__'
$bypass = __BYPASS__
$dryRun = __DRY__
$key    = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\SystemRestore'
$name   = 'SystemRestoreCreationFrequency'

function Get-LatestPoint {
    try {
        return (Get-ComputerRestorePoint -ErrorAction Stop | Sort-Object -Property SequenceNumber | Select-Object -Last 1)
    } catch { return $null }
}

$result = [ordered]@{
    created = $false; error = $null; warning = $null; frequency = $null
    latestTime = $null; latestDescription = $null; hoursSinceLatest = $null
}

$freq = $null
try { $freq = (Get-ItemProperty -Path $key -Name $name -ErrorAction Stop).$name } catch { }
$result.frequency = $freq

$before = Get-LatestPoint
$beforeSeq = -1
if ($before) { $beforeSeq = [int64]$before.SequenceNumber }

if (-not $dryRun) {
    $changed = $false
    try {
        if ($bypass) {
            New-ItemProperty -Path $key -Name $name -Value 0 -PropertyType DWord -Force | Out-Null
            $changed = $true
        }
        $warn = $null
        Checkpoint-Computer -Description $desc -RestorePointType 'MODIFY_SETTINGS' -WarningVariable warn -WarningAction SilentlyContinue
        if ($warn) { $result.warning = (($warn | ForEach-Object { $_.ToString() }) -join ' ') }
    } catch {
        $result.error = $_.Exception.Message
    } finally {
        if ($changed) {
            try {
                if ($null -ne $freq) {
                    New-ItemProperty -Path $key -Name $name -Value $freq -PropertyType DWord -Force | Out-Null
                } else {
                    Remove-ItemProperty -Path $key -Name $name -ErrorAction SilentlyContinue
                }
            } catch { }
        }
    }
}

$after = Get-LatestPoint
if ($after) {
    $result.latestDescription = [string]$after.Description
    try {
        $dt = [Management.ManagementDateTimeConverter]::ToDateTime($after.CreationTime)
        $result.latestTime = $dt.ToString('dd.MM.yyyy HH:mm')
        $result.hoursSinceLatest = [math]::Round(((Get-Date) - $dt).TotalHours, 2)
    } catch { }
    if ((-not $dryRun) -and ([int64]$after.SequenceNumber -gt $beforeSeq)) { $result.created = $true }
}

$result | ConvertTo-Json -Compress
"""


@dataclass
class RestoreResult:
    status: str  # created | simulated | limit | disabled | failed | unsupported
    message: str
    latest_time: Optional[str] = None
    latest_description: Optional[str] = None
    hours_since_latest: Optional[float] = None

    @property
    def recent_point_exists(self) -> bool:
        return self.hours_since_latest is not None and self.hours_since_latest < 24

    @property
    def ok(self) -> bool:
        return self.status in ("created", "simulated")

    @property
    def safe_to_continue(self) -> bool:
        """Можно ли продолжать: точка создана или есть свежая (< 24 ч)."""
        return self.ok or (self.status == "limit" and self.recent_point_exists)


def build_script(dry_run: bool, bypass_limit: bool, description: str = RESTORE_DESCRIPTION) -> str:
    return (
        _PS_TEMPLATE.replace("__DESC__", description.replace("'", "''"))
        .replace("__BYPASS__", "$true" if bypass_limit else "$false")
        .replace("__DRY__", "$true" if dry_run else "$false")
    )


def parse_output(stdout: str) -> Optional[dict[str, Any]]:
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                return None
    return None


def _latest_text(data: dict[str, Any]) -> str:
    if not data.get("latestTime"):
        return "Существующих точек восстановления не найдено."
    hours = data.get("hoursSinceLatest")
    ago = f" ({hours:.1f} ч назад)" if isinstance(hours, (int, float)) else ""
    return f"Последняя точка: «{data.get('latestDescription') or '—'}» от {data['latestTime']}{ago}."


def interpret(data: dict[str, Any], dry_run: bool, bypass_limit: bool) -> RestoreResult:
    """Чистая функция разбора ответа PowerShell (покрыта тестами)."""
    common = dict(
        latest_time=data.get("latestTime"),
        latest_description=data.get("latestDescription"),
        hours_since_latest=data.get("hoursSinceLatest"),
    )
    latest = _latest_text(data)

    if dry_run:
        return RestoreResult("simulated",
                             "[Симуляция] Точка восстановления не создавалась. " + latest, **common)

    if data.get("created"):
        return RestoreResult(
            "created",
            f"Точка восстановления «{data.get('latestDescription')}» успешно создана "
            f"({data.get('latestTime')}).", **common)

    error = str(data.get("error") or "")
    warning = str(data.get("warning") or "")
    low = f"{error} {warning}".lower()

    if error and any(s in low for s in ("disabled", "отключ", "0x80070422", "service cannot be started")):
        return RestoreResult(
            "disabled",
            "Защита системы отключена для системного диска, точку создать нельзя. Включите её: "
            "Win+R → SystemPropertiesProtection → диск C: → «Настроить» → «Включить защиту системы». "
            f"Подробности: {error}", **common)

    result = RestoreResult("limit", "", **common)
    limit_hit = "1440" in low or "already been created" in low or "уже был" in low or "уже создан" in low
    if limit_hit or (not error and result.recent_point_exists):
        reason = ("Windows разрешает создавать точку восстановления не чаще 1 раза в 24 часа "
                  "(параметр SystemRestoreCreationFrequency).")
        if bypass_limit:
            reason += " Временное снятие лимита не помогло (возможно, ограничение групповой политикой)."
        if result.recent_point_exists:
            result.message = f"{reason} Новая точка не создана, но для отката доступна недавняя. {latest}"
        else:
            result.message = (f"{reason} Новая точка не создана. {latest} Включите опцию "
                              "«Временно снять лимит 24 ч» и повторите.")
        return result

    if error:
        return RestoreResult("failed", f"Не удалось создать точку восстановления: {error}", **common)
    return RestoreResult(
        "failed",
        "Checkpoint-Computer завершился без ошибок, но новая точка не появилась. "
        "Проверьте, что служба «Теневое копирование тома» (VSS) работает. " + latest, **common)


def create_restore_point(dry_run: bool = False, bypass_limit: bool = True,
                         description: str = RESTORE_DESCRIPTION) -> RestoreResult:
    if not IS_WINDOWS:
        return RestoreResult("unsupported", "Точки восстановления поддерживаются только в Windows.")
    rc, out, err = run_powershell(build_script(dry_run, bypass_limit, description), timeout=900)
    data = parse_output(out)
    if data is None:
        details = (err or out).strip().replace("\n", " ")[:500]
        return RestoreResult("failed", f"PowerShell вернул неожиданный ответ (код {rc}): {details}")
    return interpret(data, dry_run, bypass_limit)
