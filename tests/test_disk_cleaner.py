from __future__ import annotations

import os
import time
import unittest
import tempfile
from pathlib import Path
import threading

from pcoptimizer.core.events import EventBus
from pcoptimizer.modules.base import Context
from pcoptimizer.modules.disk_cleaner import (
    DiskCleanModule,
    DiskCleanConfig,
    get_logical_disks,
    is_protected_path,
)


class DiskCleanerTests(unittest.TestCase):
    def test_get_logical_disks(self):
        disks = get_logical_disks()
        self.assertIsInstance(disks, list)
        if os.name == "nt":
            self.assertTrue(any(d.letter.upper().startswith("C") for d in disks))

    def test_is_protected_path(self):
        self.assertTrue(is_protected_path(r"C:\Windows\System32"))
        self.assertTrue(is_protected_path(r"C:\Program Files\App"))
        self.assertTrue(is_protected_path(r"C:\ProgramData\Data"))
        self.assertTrue(is_protected_path(r"C:\$Recycle.Bin\S-1-5-21"))
        self.assertTrue(is_protected_path(r"C:\System Volume Information"))
        self.assertTrue(is_protected_path(r"C:\Custom\Path", custom_excludes=[r"C:\Custom\Path"]))
        self.assertTrue(is_protected_path(r"C:\folder\file.log", custom_excludes=["file.log"]))
        self.assertFalse(is_protected_path(r"C:\Users\User\AppData\Local\Temp\test.tmp"))

    def test_disk_clean_module_dry_run_and_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            temp_dir = tmp_path / "temp"
            temp_dir.mkdir()
            cache_dir = tmp_path / "cache"
            cache_dir.mkdir()
            logs_dir = tmp_path / "logs"
            logs_dir.mkdir()
            
            f1 = temp_dir / "test.tmp"
            f1.write_text("temp data")
            
            f2 = cache_dir / "data.cache"
            f2.write_text("cache data")
            
            f3 = logs_dir / "error.log"
            f3.write_text("log data")

            # Large old file
            large_file = tmp_path / "large.bin"
            large_file.write_bytes(b"0" * (150 * 1024 * 1024))
            old_time = time.time() - (40 * 24 * 3600)
            os.utime(large_file, (old_time, old_time))

            bus = EventBus()
            cancel = threading.Event()
            config = DiskCleanConfig(
                selected_drives=[str(tmp_path)],
                clean_temp=True,
                clean_cache=True,
                clean_logs=True,
                clean_large_files=True,
                large_file_size_mb=100.0,
                large_file_age_days=30.0,
            )
            ctx = Context(bus, dry_run=True, cancel=cancel, options={"disk_clean_config": config})

            module = DiskCleanModule()

            stats = module.analyze(ctx)
            self.assertIsNotNone(stats)
            self.assertGreaterEqual(stats.files, 4)
            self.assertTrue(f1.exists())
            self.assertTrue(f2.exists())
            self.assertTrue(f3.exists())
            self.assertTrue(large_file.exists())

            res_dry = module.execute(ctx)
            self.assertTrue(res_dry.success)
            self.assertTrue(f1.exists())

            ctx_real = Context(bus, dry_run=False, cancel=cancel, options={"disk_clean_config": config})
            res_real = module.execute(ctx_real)
            self.assertTrue(res_real.success)
            self.assertFalse(f1.exists())
            self.assertFalse(f2.exists())
            self.assertFalse(f3.exists())
            self.assertFalse(large_file.exists())

    def test_cancel_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            temp_dir = tmp_path / "temp"
            temp_dir.mkdir()
            for i in range(10):
                (temp_dir / f"file{i}.tmp").write_text("data")

            bus = EventBus()
            cancel = threading.Event()
            cancel.set()
            config = DiskCleanConfig(selected_drives=[str(tmp_path)])
            ctx = Context(bus, dry_run=True, cancel=cancel, options={"disk_clean_config": config})

            module = DiskCleanModule()
            stats = module.analyze(ctx)
            self.assertEqual(stats.files, 0)
