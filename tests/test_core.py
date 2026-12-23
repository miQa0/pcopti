"""Кроссплатформенные тесты логики (не требуют Windows и прав администратора)."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pcoptimizer.core import restore, startup  # noqa: E402
from pcoptimizer.core.engine import Engine, RunOptions  # noqa: E402
from pcoptimizer.core.events import EventBus, Level  # noqa: E402
from pcoptimizer.core.fs import format_size, process_dir, process_file, process_glob, normalize  # noqa: E402
from pcoptimizer.core.restore import RestoreResult  # noqa: E402
from pcoptimizer.core.system import run_streaming  # noqa: E402
from pcoptimizer.modules import all_modules  # noqa: E402
from pcoptimizer.modules.base import Context, FileCleanModule, Target  # noqa: E402
from pcoptimizer.modules.standard import browser_cache_targets, is_safe_cache_path  # noqa: E402


def make_tree(root: Path) -> None:
    (root / "a" / "b").mkdir(parents=True)
    (root / "f1.tmp").write_bytes(b"x" * 1000)
    (root / "a" / "f2.tmp").write_bytes(b"y" * 2000)
    (root / "a" / "b" / "f3.tmp").write_bytes(b"z" * 3000)


def drain(bus: EventBus) -> list:
    events = []
    while not bus.queue.empty():
        events.append(bus.queue.get_nowait())
    return events


class FsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "junk"
        self.root.mkdir()
        make_tree(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_analyze_counts_without_deleting(self):
        stats = process_dir(str(self.root), delete=False)
        self.assertEqual((stats.bytes, stats.files), (6000, 3))
        self.assertTrue((self.root / "a" / "b" / "f3.tmp").exists())

    def test_dry_run_does_not_delete(self):
        stats = process_dir(str(self.root), delete=True, dry_run=True)
        self.assertEqual(stats.bytes, 6000)
        self.assertEqual(len(list(self.root.rglob("*"))), 5)

    def test_delete_keeps_root_and_removes_contents(self):
        stats = process_dir(str(self.root), delete=True)
        self.assertEqual(stats.files, 3)
        self.assertTrue(self.root.is_dir())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_symlink_is_never_followed(self):
        outside = Path(self.tmp.name) / "precious"
        outside.mkdir()
        (outside / "data.txt").write_text("important")
        try:
            os.symlink(outside, self.root / "link", target_is_directory=True)
        except OSError:
            self.skipTest("Требуются права администратора для symlink")
        process_dir(str(self.root), delete=True)
        self.assertTrue((outside / "data.txt").exists())

    def test_min_age_protects_fresh_files(self):
        old = time.time() - 48 * 3600
        os.utime(self.root / "f1.tmp", (old, old))
        stats = process_dir(str(self.root), delete=True, min_age_hours=24)
        self.assertEqual(stats.files, 1)
        self.assertFalse((self.root / "f1.tmp").exists())
        self.assertTrue((self.root / "a" / "f2.tmp").exists())

    def test_excludes(self):
        stats = process_dir(str(self.root), delete=True, excludes=[normalize(str(self.root / "a"))])
        self.assertEqual(stats.files, 1)
        self.assertTrue((self.root / "a" / "b" / "f3.tmp").exists())

    def test_locked_file_is_skipped_and_reported(self):
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("требуется POSIX без root")
        locked_dir = self.root / "a" / "b"
        os.chmod(locked_dir, 0o500)  # нельзя удалять файлы внутри
        skipped = []
        try:
            stats = process_dir(str(self.root), delete=True, on_skip=lambda p, r: skipped.append((p, r)))
        finally:
            os.chmod(locked_dir, 0o700)
        self.assertEqual(stats.skipped, 1)
        self.assertIn("PermissionError", skipped[0][1])
        self.assertEqual(stats.files, 2)

    def test_file_and_glob(self):
        (self.root / "thumbcache_1.db").write_bytes(b"1" * 10)
        (self.root / "thumbcache_2.db").write_bytes(b"1" * 10)
        self.assertEqual(process_glob(str(self.root), "THUMBCACHE_*.db", delete=True).files, 2)
        self.assertEqual(process_file(str(self.root / "f1.tmp"), delete=True, dry_run=True).bytes, 1000)
        self.assertEqual(process_file(str(self.root / "missing"), delete=True).files, 0)

    def test_format_size(self):
        self.assertEqual(format_size(512), "512 Б")
        self.assertEqual(format_size(1536), "1.50 КБ")
        self.assertEqual(format_size(5 * 1024 ** 3), "5.00 ГБ")


class BrowserSafetyTests(unittest.TestCase):
    def test_whitelist(self):
        self.assertTrue(is_safe_cache_path(r"C:\Users\u\AppData\Local\Google\Chrome\User Data\Default\Cache"))
        self.assertTrue(is_safe_cache_path("/x/Profiles/abc.default/cache2"))
        self.assertFalse(is_safe_cache_path(r"C:\...\Default\Network\Cookies"))
        self.assertFalse(is_safe_cache_path(r"C:\...\Default\Local Storage"))
        self.assertFalse(is_safe_cache_path(r"C:\...\Default\Network\Cache"))  # защищённая папка в пути

    def test_targets_only_cache_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp, "Google", "Chrome", "User Data", "Default")
            for name in ("Cache", "Code Cache", "GPUCache", "Network", "Local Storage"):
                (profile / name).mkdir(parents=True)
            (profile / "Login Data").write_text("secret")
            ff = Path(tmp, "Mozilla", "Firefox", "Profiles", "x.default", "cache2")
            ff.mkdir(parents=True)
            names = sorted(os.path.basename(t.path) for t in browser_cache_targets(tmp))
            self.assertEqual(names, ["Cache", "Code Cache", "GPUCache", "cache2"])


class RestoreTests(unittest.TestCase):
    def test_created(self):
        r = restore.interpret({"created": True, "latestTime": "21.12.2026 15:00",
                               "latestDescription": "PC Optimizer Backup", "hoursSinceLatest": 0.0}, False, True)
        self.assertEqual(r.status, "created")
        self.assertTrue(r.safe_to_continue)

    def test_limit_with_recent_point_continues(self):
        r = restore.interpret({"created": False, "warning": "A new system restore point cannot be created because "
                               "one has already been created within the past 1440 minutes.",
                               "latestTime": "21.12.2026 10:00", "latestDescription": "X",
                               "hoursSinceLatest": 5.0}, False, False)
        self.assertEqual(r.status, "limit")
        self.assertTrue(r.safe_to_continue)
        self.assertIn("24", r.message)

    def test_disabled_blocks(self):
        r = restore.interpret({"created": False, "error": "System Restore is disabled. 0x80070422"}, False, True)
        self.assertEqual(r.status, "disabled")
        self.assertFalse(r.safe_to_continue)

    def test_dry_run(self):
        r = restore.interpret({}, True, True)
        self.assertEqual(r.status, "simulated")
        self.assertTrue(r.safe_to_continue)

    def test_script_and_parse(self):
        script = restore.build_script(False, True, "It's")
        self.assertIn("'It''s'", script)
        self.assertIn("$bypass = $true", script)
        self.assertEqual(restore.parse_output('WARNING: x\n{"created":true}\n'), {"created": True})
        self.assertIsNone(restore.parse_output("garbage"))


class StartupTests(unittest.TestCase):
    def test_extract_executable(self):
        self.assertEqual(startup.extract_executable('"C:\\Program Files\\App\\app.exe" --min'),
                         "C:\\Program Files\\App\\app.exe")
        self.assertEqual(startup.extract_executable("C:\\Tools\\tool.exe /silent"), "C:\\Tools\\tool.exe")

    def test_blobs(self):
        self.assertTrue(startup.is_enabled_blob(None))
        self.assertTrue(startup.is_enabled_blob(startup.ENABLED_BLOB))
        blob = startup.disabled_blob(0)
        self.assertEqual(len(blob), 12)
        self.assertFalse(startup.is_enabled_blob(blob))


class StreamingTests(unittest.TestCase):
    def test_carriage_return_progress(self):
        script = ("import sys;"
                  "sys.stdout.write('Deployment Image Servicing\\r\\n');"
                  "[sys.stdout.write('\\r[==   %d.0%%   ]' % p) for p in (10, 55, 100)];"
                  "sys.stdout.write('\\r\\nThe operation completed successfully.\\r\\n')")
        lines, progress = [], []
        rc = run_streaming([sys.executable, "-c", script], lines.append, progress.append, encoding="utf-8")
        self.assertEqual(rc, 0)
        self.assertEqual(progress, [10.0, 55.0, 100.0])
        self.assertIn("The operation completed successfully.", lines)
        self.assertIn("Deployment Image Servicing", lines)


class _TempModule(FileCleanModule):
    key = "fake"
    title = "Fake"

    def __init__(self, path: str) -> None:
        self.path = path

    def targets(self, ctx: Context) -> list:
        return [Target(self.path)]


class EngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "junk").mkdir()
        make_tree(self.root / "junk")
        self.bus: Optional[EventBus] = None

    def tearDown(self) -> None:
        if self.bus:
            self.bus.shutdown()
        self.tmp.cleanup()

    def _engine(self, restore_result: RestoreResult, admin: bool = True):
        self.bus = EventBus(log_dir=self.root / "logs")
        engine = Engine(self.bus, [_TempModule(str(self.root / "junk"))])
        engine._admin_check = lambda: admin
        engine._restore_fn = lambda **kw: restore_result
        return self.bus, engine

    def test_registry_has_all_modules(self):
        keys = {m.key for m in all_modules()}
        self.assertEqual(len(keys), 13)
        self.assertTrue({"dism", "compact_os", "browser_cache", "recycle_bin", "disk_cleaner"} <= keys)

    def test_dry_run_pipeline(self):
        bus, engine = self._engine(RestoreResult("simulated", "sim"), admin=False)
        engine.start_execution(["fake"], RunOptions(dry_run=True))
        engine.wait(10)
        events = drain(bus)
        done = [d for k, d in events if k == "done"][-1]
        self.assertFalse(done["aborted"])
        self.assertEqual(done["freed"], 6000)
        self.assertEqual(len(list((self.root / "junk").rglob("*.tmp"))), 3)  # ничего не удалено

    def test_real_run_aborts_without_restore_point(self):
        bus, engine = self._engine(RestoreResult("failed", "nope"))
        engine.start_execution(["fake"], RunOptions(dry_run=False, mandatory_restore=True))
        engine.wait(10)
        done = [d for k, d in drain(bus) if k == "done"][-1]
        self.assertTrue(done["aborted"])
        self.assertEqual(len(list((self.root / "junk").rglob("*.tmp"))), 3)

    def test_real_run_deletes_after_restore_point(self):
        bus, engine = self._engine(RestoreResult("created", "ok"))
        engine.start_execution(["fake"], RunOptions(dry_run=False))
        engine.wait(10)
        events = drain(bus)
        done = [d for k, d in events if k == "done"][-1]
        self.assertEqual((done["freed"], done["modules_ok"]), (6000, 1))
        self.assertEqual(list((self.root / "junk").rglob("*.tmp")), [])
        self.assertTrue(any(k == "log" and d["level"] == Level.OK for k, d in events))

    def test_non_admin_real_run_refused(self):
        bus, engine = self._engine(RestoreResult("created", "ok"), admin=False)
        engine.start_execution(["fake"], RunOptions(dry_run=False))
        engine.wait(10)
        self.assertTrue([d for k, d in drain(bus) if k == "done"][-1]["aborted"])
        self.assertEqual(len(list((self.root / "junk").rglob("*.tmp"))), 3)

    def test_cancel(self):
        bus, engine = self._engine(RestoreResult("created", "ok"))
        engine.cancel_event = threading.Event()
        engine.start_analysis(["fake"], RunOptions())
        engine.wait(10)
        self.assertFalse(engine.busy)


if __name__ == "__main__":
    unittest.main(verbosity=2)
