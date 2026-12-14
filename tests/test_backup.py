"""Регрессионные тесты backup (ревью 2.1/2.2): частичность не маскируется под успех."""

import json
import logging
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import backup, utils  # noqa: E402
from tests.test_v22_stability import valid_fp_cfg


def make_profile(root: Path) -> Path:
    profile = root / "acc_test"
    data = profile / "browser_data"
    data.mkdir(parents=True)
    (profile / "proxy.json").write_text('{"raw": ""}', encoding="utf-8")
    (profile / "config.json").write_text('{"version": 1}', encoding="utf-8")
    (profile / "fingerprint.json").write_text(json.dumps({"schema_version": 1, "camoufox_config": valid_fp_cfg()}), encoding="utf-8")
    (profile / "todo.md").write_text("# todo\n", encoding="utf-8")
    (data / "prefs.js").write_text("// prefs\n", encoding="utf-8")
    conn = sqlite3.connect(str(data / "cookies.sqlite"))
    conn.execute("CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO moz_cookies (name) VALUES ('test-cookie')")
    conn.commit()
    conn.close()
    return profile


class BackupTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.backups_dir = self.root / "backups"
        self.profile = make_profile(self.root)
        patcher = mock.patch.object(backup, "BACKUPS_DIR", self.backups_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_full_backup_ok_and_manifest(self):
        result = backup.create_backup([self.profile], logger=logging.getLogger("t"))
        self.assertEqual(result.stats.missed, [])
        self.assertEqual(result.stats.degraded, [])
        self.assertGreaterEqual(result.stats.added, 5)
        with zipfile.ZipFile(result.path) as zf:
            self.assertIsNone(zf.testzip())
            manifest = zf.read("manifest.json").decode("utf-8")
            self.assertIn('"added"', manifest)
            self.assertIn("cookies.sqlite", manifest)

    def test_sqlite_fallback_is_degraded_not_ok(self):
        with mock.patch.object(backup, "_sqlite_backup_to_temp", side_effect=sqlite3.Error("boom")):
            result = backup.create_backup([self.profile])
        self.assertTrue(result.stats.partial)
        self.assertTrue(any("cookies.sqlite" in d for d in result.stats.degraded), result.stats.degraded)
        self.assertEqual(result.stats.missed, [])

    def test_missed_file_marks_partial(self):
        orig_write = zipfile.ZipFile.write

        def flaky_write(self_zip, source, arcname=None, *a, **k):
            if arcname and str(arcname).endswith("prefs.js"):
                raise OSError("simulated read failure")
            return orig_write(self_zip, source, arcname, *a, **k)

        with mock.patch.object(zipfile.ZipFile, "write", flaky_write):
            result = backup.create_backup([self.profile])
        self.assertTrue(result.stats.partial)
        self.assertTrue(any("prefs.js" in m for m in result.stats.missed), result.stats.missed)

    def test_main_returns_3_on_partial(self):
        with mock.patch.object(utils, "setup_logging", return_value=logging.getLogger("t")):
            with mock.patch.object(backup, "_sqlite_backup_to_temp", side_effect=sqlite3.Error("boom")):
                code = backup.main([str(self.profile)])
        self.assertEqual(code, backup.EXIT_PARTIAL)


if __name__ == "__main__":
    unittest.main()
