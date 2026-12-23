"""Гарантии режима симуляции: модули НЕ запускают изменяющие систему команды.

Все системные вызовы подменяются «шпионами», которые записывают, что
модуль пытался выполнить. Тесты работают на любой ОС.
"""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pcoptimizer.core.events import EventBus  # noqa: E402
from pcoptimizer.modules import deep, standard  # noqa: E402
from pcoptimizer.modules.base import Context  # noqa: E402

# Аргументы, которые меняют систему и не должны появляться в Dry-Run.
MUTATING_ARGS = {"/StartComponentCleanup", "/CompactOS:always", "/flushdns", "arpcache", "/Disable"}


class Spy:
    """Записывает все вызовы системных функций."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.powershell: list[str] = []
        self.services: list[tuple[str, str]] = []

    def run(self, cmd, timeout=None):
        self.commands.append(list(cmd))
        return 0, "ok"

    def run_streaming(self, cmd, on_line, on_progress=None, encoding=None):
        self.commands.append(list(cmd))
        on_line("streamed line")
        if on_progress:
            on_progress(50.0)
        return 0

    def run_powershell(self, script, timeout=None):
        self.powershell.append(script)
        return 0, "OK\n", ""

    def flat_args(self) -> set[str]:
        return {arg for cmd in self.commands for arg in cmd}


class DryRunSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.bus = EventBus(log_dir=Path(self.tmp.name) / "logs")
        self.spy = Spy()
        spy = self.spy
        patches = [
            mock.patch.object(deep, "run", spy.run),
            mock.patch.object(deep, "run_streaming", spy.run_streaming),
            mock.patch.object(deep, "run_powershell", spy.run_powershell),
            mock.patch.object(deep, "windows_tool", lambda name: name),
            mock.patch.object(deep, "disk_free", lambda path=None: 10 ** 9),
            mock.patch.object(standard, "service_status", lambda n: spy.services.append(("status", n)) or "Running"),
            mock.patch.object(standard, "stop_service", lambda n: spy.services.append(("stop", n)) or (True, "OK")),
            mock.patch.object(standard, "start_service", lambda n: spy.services.append(("start", n)) or (True, "OK")),
            mock.patch.object(standard, "recycle_bin_info", lambda: (4096, 2)),
            mock.patch.object(standard, "empty_recycle_bin", mock.Mock(return_value=(True, "ok"))),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.empty_bin = standard.empty_recycle_bin

    def tearDown(self) -> None:
        self.bus.shutdown()
        import logging
        logging.shutdown()
        self.tmp.cleanup()

    def ctx(self, dry_run: bool) -> Context:
        return Context(self.bus, dry_run=dry_run, cancel=threading.Event())

    # ---- DISM ----
    def test_dism_dry_run_only_analyzes(self):
        result = deep.DismComponentCleanupModule().execute(self.ctx(True))
        args = self.spy.flat_args()
        self.assertIn("/AnalyzeComponentStore", args)
        self.assertNotIn("/StartComponentCleanup", args)
        self.assertEqual(result.freed, 0)

    def test_dism_real_run_cleans(self):
        deep.DismComponentCleanupModule().execute(self.ctx(False))
        self.assertIn("/StartComponentCleanup", self.spy.flat_args())

    # ---- CompactOS ----
    def test_compact_dry_run_only_queries(self):
        deep.CompactOSModule().execute(self.ctx(True))
        args = self.spy.flat_args()
        self.assertIn("/CompactOS:query", args)
        self.assertNotIn("/CompactOS:always", args)

    def test_compact_real_run(self):
        deep.CompactOSModule().execute(self.ctx(False))
        self.assertIn("/CompactOS:always", self.spy.flat_args())

    # ---- Сеть ----
    def test_network_dry_run_executes_nothing(self):
        result = deep.NetworkResetModule().execute(self.ctx(True))
        self.assertEqual(self.spy.commands, [])
        self.assertTrue(result.success)

    def test_network_real_run(self):
        deep.NetworkResetModule().execute(self.ctx(False))
        self.assertTrue({"/flushdns", "arpcache"} <= self.spy.flat_args())

    # ---- Телеметрия ----
    def test_telemetry_dry_run_changes_nothing(self):
        deep.TelemetryModule().execute(self.ctx(True))
        self.assertEqual(self.spy.powershell, [])  # службы не трогаются
        self.assertNotIn("/Change", self.spy.flat_args())  # задачи только запрашиваются
        self.assertNotIn("/Disable", self.spy.flat_args())

    def test_telemetry_real_run(self):
        result = deep.TelemetryModule().execute(self.ctx(False))
        self.assertEqual(len(self.spy.powershell), len(deep.TelemetryModule.SERVICES))
        self.assertIn("/Disable", self.spy.flat_args())
        self.assertTrue(result.success)

    # ---- Windows Update: службы ----
    def test_wu_dry_run_does_not_touch_services(self):
        with mock.patch.object(standard.WindowsUpdateCacheModule, "targets", lambda self, ctx: []):
            standard.WindowsUpdateCacheModule().execute(self.ctx(True))
        self.assertEqual(self.spy.services, [])

    def test_wu_real_run_restarts_stopped_services(self):
        with mock.patch.object(standard.WindowsUpdateCacheModule, "targets", lambda self, ctx: []):
            standard.WindowsUpdateCacheModule().execute(self.ctx(False))
        actions = [a for a, _ in self.spy.services if a != "status"]
        self.assertEqual(actions, ["stop", "stop", "start", "start"])
        self.assertEqual(self.spy.services[-1], ("start", "wuauserv"))  # обратный порядок

    def test_wu_services_restarted_even_on_error(self):
        def boom(self, ctx, delete):
            raise RuntimeError("disk error")
        with mock.patch.object(standard.WindowsUpdateCacheModule, "_process", boom):
            with self.assertRaises(RuntimeError):
                standard.WindowsUpdateCacheModule().execute(self.ctx(False))
        self.assertEqual([a for a, _ in self.spy.services if a == "start"], ["start", "start"])

    # ---- Корзина ----
    def test_recycle_bin_dry_run(self):
        result = standard.RecycleBinModule().execute(self.ctx(True))
        self.assertEqual(result.freed, 4096)
        self.empty_bin.assert_not_called()

    def test_recycle_bin_real_run(self):
        standard.RecycleBinModule().execute(self.ctx(False))
        self.empty_bin.assert_called_once()

    # ---- Общая гарантия по всем модулям ----
    def test_no_module_mutates_in_dry_run(self):
        from pcoptimizer.modules import all_modules

        with tempfile.TemporaryDirectory() as fake_root, \
                mock.patch.dict("os.environ", {"LOCALAPPDATA": fake_root, "TEMP": fake_root,
                                               "SystemRoot": fake_root, "ProgramData": fake_root}):
            for module in all_modules():
                module.execute(self.ctx(True))
        self.assertFalse(self.spy.flat_args() & MUTATING_ARGS,
                         f"Изменяющие команды в Dry-Run: {self.spy.flat_args() & MUTATING_ARGS}")
        self.assertEqual(self.spy.powershell, [])
        self.assertEqual(self.spy.services, [])
        self.empty_bin.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
