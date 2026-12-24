"""Юнит-тесты для модуля автообновления pcoptimizer.core.updater."""

from __future__ import annotations

import io
import json
import unittest
from unittest import mock
from urllib.error import URLError

from pcoptimizer.core.updater import (
    APP_VERSION,
    check_for_updates,
    is_newer_version,
    parse_version,
)


class _FakeResponse(io.BytesIO):
    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


class UpdaterTests(unittest.TestCase):
    def test_parse_and_compare_versions(self) -> None:
        self.assertEqual(parse_version("v2.1.3"), (2, 1, 3))
        self.assertEqual(parse_version("2.0"), (2, 0, 0))
        self.assertEqual(parse_version("V2.10.0-beta"), (2, 10, 0))
        self.assertTrue(is_newer_version("v2.0.1", "2.0.0"))
        self.assertTrue(is_newer_version("2.10.0", "2.2.9"))
        self.assertFalse(is_newer_version("v2.0.0", "2.0.0"))
        self.assertFalse(is_newer_version("1.9.9", "2.0.0"))

    def test_check_for_updates_returns_release_when_newer(self) -> None:
        payload = {
            "tag_name": "v2.1.0",
            "body": "- Новые твики\n- Исправления UI",
            "html_url": "https://github.com/miQa0/pcopti/releases/tag/v2.1.0",
            "assets": [
                {"name": "checksums.txt", "browser_download_url": "https://example.com/checksums.txt"},
                {"name": "PCOptimizer.exe", "browser_download_url": "https://example.com/PCOptimizer.exe"},
            ],
        }
        fake_resp = _FakeResponse(json.dumps(payload).encode("utf-8"))
        with mock.patch("pcoptimizer.core.updater.urllib.request.urlopen", return_value=fake_resp) as mocked:
            info = check_for_updates(APP_VERSION)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info["version"], "2.1.0")
            self.assertEqual(info["download_url"], "https://example.com/PCOptimizer.exe")
            self.assertEqual(info["html_url"], payload["html_url"])
            self.assertIn("Новые твики", info["notes"])
            req = mocked.call_args[0][0]
            self.assertEqual(req.get_header("User-agent"), "PCOptimizer")

    def test_check_for_updates_returns_none_when_up_to_date(self) -> None:
        payload = {"tag_name": f"v{APP_VERSION}", "body": "", "assets": []}
        fake_resp = _FakeResponse(json.dumps(payload).encode("utf-8"))
        with mock.patch("pcoptimizer.core.updater.urllib.request.urlopen", return_value=fake_resp):
            self.assertIsNone(check_for_updates(APP_VERSION))

    def test_check_for_updates_silently_handles_network_errors(self) -> None:
        with mock.patch("pcoptimizer.core.updater.urllib.request.urlopen", side_effect=URLError("offline")):
            self.assertIsNone(check_for_updates(APP_VERSION))


if __name__ == "__main__":
    unittest.main()
