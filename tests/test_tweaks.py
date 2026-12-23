"""Тесты твиков оптимизации, пресетов, эталонного бэкапа и отката (с моками, без изменений системы)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pcoptimizer.core import tweaks_backup as tb  # noqa: E402
from pcoptimizer.core.events import EventBus  # noqa: E402
from pcoptimizer.modules import tweaks  # noqa: E402
from pcoptimizer.modules.base import Context  # noqa: E402


class FakeSystem:
    """In-memory имитация реестра, служб, powercfg, netsh и системных флагов."""

    def __init__(self) -> None:
        self.registry: dict[str, tuple[object, str]] = {
            tb.reg_entry_id(
                "HKLM",
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile",
                "SystemResponsiveness",
            ): (20, "REG_DWORD"),
            tb.reg_entry_id("HKCU", r"Control Panel\Desktop", "MenuShowDelay"): ("400", "REG_SZ"),
        }
        self.services: dict[str, dict[str, object]] = {
            "diagtrack": {"exists": True, "name": "DiagTrack", "start_type": "Automatic", "status": "Running"},
            "sysmain": {"exists": True, "name": "SysMain", "start_type": "Automatic", "status": "Running"},
            "wsearch": {"exists": True, "name": "WSearch", "start_type": "Automatic", "status": "Running"},
        }
        self.active_scheme = {"guid": "381b4222-f694-41f0-9685-ff5bb260df2e", "name": "Balanced"}
        self.schemes = [dict(self.active_scheme, active=True)]
        self.power_settings: dict[tuple[str, str], dict[str, int]] = {
            (tweaks.SUB_PCIEXPRESS, tweaks.SET_PCIE_ASPM): {"ac": 1, "dc": 2},
            (tweaks.SUB_USB, tweaks.SET_USB_SUSPEND): {"ac": 1, "dc": 1},
        }
        self.autotuning = "restricted"
        self.last_access = 0
        self.active_ifaces = [r"SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces\{TEST-GUID-1}"]
        self.pci_devices = [r"SYSTEM\CurrentControlSet\Enum\PCI\VEN_10DE&DEV_2684\4&123456&0&0008"]
        self.gpu_subkeys = [r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\0000"]
        self.net_subkeys = [r"SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}\0001"]
        self.memory_compression = True
        self.dynamic_tick_disabled = False
        self.hibernation = True
        self.teredo_disabled = False
        self.writes: list[tuple[str, object]] = []

    def run_cmd(self, cmd, timeout=None):
        self.writes.append(("run", list(cmd)))
        if "query" in cmd and "DisableLastAccess" in cmd:
            return 0, f"DisableLastAccess = {self.last_access}"
        if "set" in cmd and "DisableLastAccess" in cmd:
            self.last_access = 1
            return 0, "ok"
        if "autotuninglevel=normal" in cmd:
            self.autotuning = "normal"
            return 0, "ok"
        return 0, "ok"

    def read_reg(self, hive: str, path: str, name: str):
        key = tb.reg_entry_id(hive, path, name)
        if key not in self.registry:
            return False, tb.NOT_EXIST, None
        val, tname = self.registry[key]
        return True, val, tname

    def write_reg(self, hive: str, path: str, name: str, value, type_name: str):
        key = tb.reg_entry_id(hive, path, name)
        self.writes.append(("reg_write", key, value, type_name))
        self.registry[key] = (value, type_name)

    def delete_reg(self, hive: str, path: str, name: str):
        key = tb.reg_entry_id(hive, path, name)
        self.writes.append(("reg_delete", key))
        self.registry.pop(key, None)
        return True

    def query_svc(self, name: str):
        return dict(self.services.get(name.lower(), {
            "exists": False, "name": name, "start_type": tb.NOT_EXIST, "status": tb.NOT_EXIST
        }))

    def set_svc(self, name: str, start_type: str, *, stop: bool = False, start: bool = False):
        self.writes.append(("svc_set", name, start_type, stop, start))
        entry = self.services.get(name.lower())
        if not entry:
            return False, "MISSING"
        entry["start_type"] = start_type
        if stop:
            entry["status"] = "Stopped"
        if start:
            entry["status"] = "Running"
        return True, "OK"

    def get_scheme(self):
        return dict(self.active_scheme)

    def list_schemes(self):
        return [dict(s) for s in self.schemes]

    def set_scheme(self, guid: str):
        self.writes.append(("scheme_set", guid))
        self.active_scheme = {
            "guid": guid,
            "name": "Ultimate Performance" if guid != "381b4222-f694-41f0-9685-ff5bb260df2e" else "Balanced",
        }
        return True, "ok"

    def dup_scheme(self, source_guid: str):
        self.writes.append(("scheme_dup", source_guid))
        new_guid = "aaaa1111-2222-3333-4444-555566667777"
        self.schemes.append({"guid": new_guid, "name": "Ultimate Performance", "active": False})
        return new_guid, "ok"

    def get_ps(self, subgroup: str, setting: str):
        return dict(self.power_settings[(subgroup.lower(), setting.lower())])

    def set_ps(self, subgroup: str, setting: str, ac: int, dc=None):
        self.writes.append(("ps_set", subgroup, setting, ac, dc))
        cur = self.power_settings[(subgroup.lower(), setting.lower())]
        cur["ac"] = ac
        if dc is not None:
            cur["dc"] = dc
        return True, "ok"

    def get_autotuning(self):
        return self.autotuning

    def set_autotuning(self, level: str):
        self.writes.append(("netsh_set", level))
        self.autotuning = level
        return True, "ok"


class TweaksBackupAndPresetsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.backup_path = self.root / "optimization_backup.json"
        self.bus = EventBus(log_dir=self.root / "logs")
        self.fake = FakeSystem()

        f = self.fake
        patches = [
            mock.patch.object(tb, "read_reg_value", f.read_reg),
            mock.patch.object(tb, "write_reg_value", f.write_reg),
            mock.patch.object(tb, "delete_reg_value", f.delete_reg),
            mock.patch.object(tb, "query_service_state", f.query_svc),
            mock.patch.object(tb, "set_service_state", f.set_svc),
            mock.patch.object(tb, "get_active_power_scheme", f.get_scheme),
            mock.patch.object(tb, "set_active_power_scheme", f.set_scheme),
            mock.patch.object(tb, "get_power_setting_index", f.get_ps),
            mock.patch.object(tb, "set_power_setting_index", f.set_ps),
            mock.patch.object(tb, "get_tcp_autotuning", f.get_autotuning),
            mock.patch.object(tb, "set_tcp_autotuning", f.set_autotuning),
            mock.patch.object(tb, "get_memory_compression_enabled", lambda: f.memory_compression),
            mock.patch.object(tb, "set_memory_compression_enabled", lambda v: setattr(f, "memory_compression", v) or (True, "ok")),
            mock.patch.object(tb, "get_bcd_dynamic_tick_disabled", lambda: f.dynamic_tick_disabled),
            mock.patch.object(tb, "set_bcd_dynamic_tick_disabled", lambda v: setattr(f, "dynamic_tick_disabled", v) or (True, "ok")),
            mock.patch.object(tb, "get_hibernation_enabled", lambda: f.hibernation),
            mock.patch.object(tb, "set_hibernation_enabled", lambda v: setattr(f, "hibernation", v) or (True, "ok")),
            mock.patch.object(tb, "get_teredo_disabled", lambda: f.teredo_disabled),
            mock.patch.object(tb, "set_teredo_disabled", lambda v: setattr(f, "teredo_disabled", v) or (True, "ok")),
            mock.patch.object(tweaks, "read_reg_value", f.read_reg),
            mock.patch.object(tweaks, "write_reg_value", f.write_reg),
            mock.patch.object(tweaks, "query_service_state", f.query_svc),
            mock.patch.object(tweaks, "set_service_state", f.set_svc),
            mock.patch.object(tweaks, "get_active_power_scheme", f.get_scheme),
            mock.patch.object(tweaks, "list_power_schemes", f.list_schemes),
            mock.patch.object(tweaks, "set_active_power_scheme", f.set_scheme),
            mock.patch.object(tweaks, "duplicate_power_scheme", f.dup_scheme),
            mock.patch.object(tweaks, "get_power_setting_index", f.get_ps),
            mock.patch.object(tweaks, "set_power_setting_index", f.set_ps),
            mock.patch.object(tweaks, "list_active_tcp_interfaces", lambda: list(f.active_ifaces)),
            mock.patch.object(tweaks, "list_pci_high_speed_devices", lambda: list(f.pci_devices)),
            mock.patch.object(tweaks, "list_class_subkeys", lambda g: list(f.gpu_subkeys if g == tweaks.GPU_CLASS_GUID else f.net_subkeys)),
            mock.patch.object(tweaks, "get_tcp_autotuning", f.get_autotuning),
            mock.patch.object(tweaks, "set_tcp_autotuning", f.set_autotuning),
            mock.patch.object(tweaks, "get_memory_compression_enabled", lambda: f.memory_compression),
            mock.patch.object(tweaks, "set_memory_compression_enabled", lambda v: f.writes.append(("mc", v)) or setattr(f, "memory_compression", v) or (True, "ok")),
            mock.patch.object(tweaks, "get_bcd_dynamic_tick_disabled", lambda: f.dynamic_tick_disabled),
            mock.patch.object(tweaks, "set_bcd_dynamic_tick_disabled", lambda v: f.writes.append(("dt", v)) or setattr(f, "dynamic_tick_disabled", v) or (True, "ok")),
            mock.patch.object(tweaks, "get_hibernation_enabled", lambda: f.hibernation),
            mock.patch.object(tweaks, "set_hibernation_enabled", lambda v: f.writes.append(("hib", v)) or setattr(f, "hibernation", v) or (True, "ok")),
            mock.patch.object(tweaks, "get_teredo_disabled", lambda: f.teredo_disabled),
            mock.patch.object(tweaks, "set_teredo_disabled", lambda v: f.writes.append(("teredo", v)) or setattr(f, "teredo_disabled", v) or (True, "ok")),
            mock.patch.object(tweaks, "run", f.run_cmd),
            mock.patch.object(tweaks, "purge_standby_list", lambda: f.writes.append(("purge_standby",)) or (True, "ok")),
            mock.patch.object(tweaks, "shader_cache_dirs", lambda: []),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self.bus.shutdown()
        self.tmp.cleanup()

    def ctx(self, dry_run: bool) -> Context:
        return Context(self.bus, dry_run=dry_run, cancel=threading.Event())

    def test_categories_and_tweaks_integrity(self):
        cat_keys = {k for k, _ in tweaks.CATEGORIES}
        self.assertEqual(cat_keys, {"cpu_kernel", "gpu_gaming", "memory_storage", "input_ui", "network"})
        ids = [t.id for t in tweaks.TWEAKS]
        self.assertEqual(len(ids), len(set(ids)), "ID твиков должны быть уникальны")
        for t in tweaks.TWEAKS:
            self.assertIn(t.category, cat_keys)
            self.assertIn(t.level, ("safe", "moderate", "aggressive", "extreme"))
            self.assertTrue(t.title.strip())
            self.assertTrue(t.description.strip())

    def test_presets_and_custom_detection(self):
        light = tweaks.PRESETS[tweaks.PRESET_LIGHT]
        bal = tweaks.PRESETS[tweaks.PRESET_BALANCED]
        mx = tweaks.PRESETS[tweaks.PRESET_MAX]
        ext = tweaks.PRESETS[tweaks.PRESET_EXTREME]

        self.assertTrue(light < bal < mx < ext)
        self.assertTrue(all(tweaks.TWEAKS_BY_ID[i].level == "safe" for i in light))
        self.assertTrue(all(tweaks.TWEAKS_BY_ID[i].level in ("safe", "moderate") for i in bal))
        self.assertTrue(all(tweaks.TWEAKS_BY_ID[i].level in ("safe", "moderate", "aggressive") for i in mx))
        self.assertEqual(ext, frozenset(tweaks.TWEAKS_BY_ID))

        self.assertEqual(tweaks.preset_for_selection(light), tweaks.PRESET_LIGHT)
        self.assertEqual(tweaks.preset_for_selection(bal), tweaks.PRESET_BALANCED)
        self.assertEqual(tweaks.preset_for_selection(mx), tweaks.PRESET_MAX)
        self.assertEqual(tweaks.preset_for_selection(ext), tweaks.PRESET_EXTREME)
        self.assertEqual(tweaks.preset_for_selection(set(light) | {"gpu_hags"}), tweaks.PRESET_CUSTOM)

    def test_dry_run_apply_and_restore_mutate_nothing(self):
        res = tweaks.apply_tweaks(list(tweaks.PRESETS[tweaks.PRESET_EXTREME]), self.ctx(True), backup_path=self.backup_path)
        self.assertTrue(res.success)
        self.assertEqual(self.fake.writes, [])
        self.assertFalse(self.backup_path.exists())

        b = tb.TweaksBackup(self.backup_path)
        b.record_registry("HKCU", r"Control Panel\Desktop", "MenuShowDelay")
        b.record_service("DiagTrack")
        b.record_power_scheme()
        b.save()
        res_r = tweaks.restore_defaults(self.ctx(True), backup_path=self.backup_path)
        self.assertTrue(res_r.success)
        self.assertEqual(self.fake.writes, [])

    def test_backup_preserves_initial_reference_and_appends_new_keys(self):
        res1 = tweaks.apply_tweaks(list(tweaks.PRESETS[tweaks.PRESET_LIGHT]), self.ctx(False), backup_path=self.backup_path)
        self.assertTrue(res1.success)
        data1 = json.loads(self.backup_path.read_text(encoding="utf-8"))
        menu_key = tb.reg_entry_id("HKCU", r"Control Panel\Desktop", "MenuShowDelay")
        self.assertEqual(data1["registry"][menu_key]["value"], "400")
        hags_key = tb.reg_entry_id("HKLM", r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers", "HwSchMode")
        self.assertNotIn(hags_key, data1["registry"])

        self.fake.registry[menu_key] = ("999", "REG_SZ")
        res2 = tweaks.apply_tweaks(list(tweaks.PRESETS[tweaks.PRESET_EXTREME]), self.ctx(False), backup_path=self.backup_path)
        self.assertTrue(res2.success)
        data2 = json.loads(self.backup_path.read_text(encoding="utf-8"))

        self.assertEqual(data2["registry"][menu_key]["value"], "400")
        self.assertIn(hags_key, data2["registry"])
        self.assertFalse(data2["registry"][hags_key]["exists"])
        self.assertEqual(data2["registry"][hags_key]["value"], tb.NOT_EXIST)

    def test_apply_analyze_and_full_rollback(self):
        statuses_before = tweaks.analyze_tweaks(self.ctx(True))
        self.assertEqual(statuses_before["ui_responsiveness"], "default")
        self.assertEqual(statuses_before["gpu_hags"], "default")
        self.assertEqual(statuses_before["vbs_hvci_off"], "default")

        res = tweaks.apply_tweaks(list(tweaks.PRESETS[tweaks.PRESET_EXTREME]), self.ctx(False), backup_path=self.backup_path)
        self.assertTrue(res.success)

        statuses_after = tweaks.analyze_tweaks(self.ctx(True))
        for tid, st in statuses_after.items():
            if tweaks.TWEAKS_BY_ID[tid].special in ("shader_cache_clean", "purge_standby"):
                self.assertEqual(st, "unknown", f"{tid} должен быть unknown")
            else:
                self.assertEqual(st, "applied", f"{tid} не применился: {st}")

        self.assertFalse(self.fake.memory_compression)
        self.assertTrue(self.fake.dynamic_tick_disabled)
        self.assertFalse(self.fake.hibernation)
        self.assertTrue(self.fake.teredo_disabled)

        res_restore = tweaks.restore_defaults(self.ctx(False), backup_path=self.backup_path)
        self.assertTrue(res_restore.success)

        self.assertEqual(self.fake.registry[tb.reg_entry_id("HKCU", r"Control Panel\Desktop", "MenuShowDelay")][0], "400")
        self.assertNotIn(tb.reg_entry_id("HKLM", r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers", "HwSchMode"), self.fake.registry)
        self.assertNotIn(tb.reg_entry_id("HKLM", r"SYSTEM\CurrentControlSet\Control\DeviceGuard", "EnableVirtualizationBasedSecurity"), self.fake.registry)
        self.assertEqual(self.fake.services["diagtrack"]["start_type"], "Automatic")
        self.assertEqual(self.fake.services["diagtrack"]["status"], "Running")
        self.assertEqual(self.fake.active_scheme["guid"], "381b4222-f694-41f0-9685-ff5bb260df2e")
        self.assertEqual(self.fake.power_settings[(tweaks.SUB_PCIEXPRESS, tweaks.SET_PCIE_ASPM)]["ac"], 1)
        self.assertEqual(self.fake.autotuning, "restricted")
        self.assertTrue(self.fake.memory_compression)
        self.assertFalse(self.fake.dynamic_tick_disabled)
        self.assertTrue(self.fake.hibernation)
        self.assertFalse(self.fake.teredo_disabled)

    def test_partial_status_detection(self):
        self.fake.registry[tb.reg_entry_id("HKCU", r"Control Panel\Desktop", "MenuShowDelay")] = ("0", "REG_SZ")
        self.assertEqual(tweaks.check_tweak_status(tweaks.TWEAKS_BY_ID["ui_responsiveness"]), "partial")

    def test_performance_tweaks_module_wrapper(self):
        mod = tweaks.PerformanceTweaksModule()
        ctx = Context(self.bus, dry_run=True, cancel=threading.Event(), options={"tweak_ids": ["game_mode_on_dvr_off"]})
        res = mod.execute(ctx)
        self.assertTrue(res.success)
        self.assertEqual(self.fake.writes, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
