"""End-to-end regressions for portable profile creation and backup."""
import contextlib
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import backup, create_profile, utils
from tests.test_backup import make_profile


class ProfileDataTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(backup, "BACKUPS_DIR", self.root / "archives"))
        self.enterContext(patch.object(utils, "PROFILES_DIR", self.root / "profiles"))

    def test_cookie_row_survives_uri_characters(self):
        original = make_profile(self.root)
        profile = original.rename(self.root / "Тест #1 %25")
        result = backup.create_backup([profile])
        self.assertFalse(result.stats.partial)
        self.assertTrue(backup.verify_backup(result.path)["ok"])
        restored = self.root / "restored.sqlite"
        with zipfile.ZipFile(result.path) as archive:
            restored.write_bytes(archive.read(f"profiles/{profile.name}/browser_data/cookies.sqlite"))
        with contextlib.closing(sqlite3.connect(restored)) as conn:
            self.assertEqual(conn.execute("SELECT name FROM moz_cookies").fetchall(), [("test-cookie",)])

    def test_existing_profile_survives_staging_name_collision(self):
        first = create_profile.create_profile(f".tmp-demo-{os.getpid()}", "", make_fingerprint=False)
        sentinel = first / "notes.txt"
        sentinel.write_bytes(b"original contents")
        create_profile.create_profile("demo", "", make_fingerprint=False)
        self.assertEqual(sentinel.read_bytes(), b"original contents")

    def test_online_sqlite_snapshot_excludes_source_journals(self):
        profile = make_profile(self.root)
        data = profile / "browser_data"
        with contextlib.closing(sqlite3.connect(data / "cookies.sqlite")) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            conn.execute("INSERT INTO moz_cookies(name) VALUES ('committed-in-wal')")
            conn.commit()
            self.assertTrue((data / "cookies.sqlite-wal").exists())
            result = backup.create_backup([profile])
            with zipfile.ZipFile(result.path) as archive:
                self.assertFalse(any(n.endswith(("-wal", "-shm")) for n in archive.namelist()))
                db = self.root / "restored"
                db.write_bytes(archive.read(f"profiles/{profile.name}/browser_data/cookies.sqlite"))
        with contextlib.closing(sqlite3.connect(db)) as restored:
            self.assertEqual(restored.execute("SELECT count(*) FROM moz_cookies").fetchone()[0], 2)

    def test_simultaneous_publication_and_out_of_space(self):
        from concurrent.futures import ThreadPoolExecutor
        from datetime import datetime
        import errno
        first = make_profile(self.root)
        second = make_profile(self.root / "second")
        when = datetime(2026, 12, 15, 0, 0)
        with ThreadPoolExecutor(2) as pool:
            copies = [f.result() for f in [pool.submit(backup.create_backup, [p], when=when) for p in (first, second)]]
        self.assertEqual(len({c.path for c in copies}), 2)
        for c in copies:
            self.assertTrue(backup.verify_backup(c.path)["ok"])
        before = {p.name: p.read_bytes() for p in backup.BACKUPS_DIR.iterdir()}
        with patch.object(zipfile.ZipFile, "write", side_effect=OSError(errno.ENOSPC, "disk full")), self.assertRaises(OSError):
            backup.create_backup([first], when=when)
        self.assertEqual(before, {p.name: p.read_bytes() for p in backup.BACKUPS_DIR.iterdir()})

    def test_ambiguous_archives_and_malformed_manifest(self):
        import json
        profile = make_profile(self.root)
        source = backup.create_backup([profile]).path
        with zipfile.ZipFile(source) as archive:
            entries = {n: archive.read(n) for n in archive.namelist()}
        name = f"profiles/{profile.name}/todo.md"
        for item in (name.upper(), name, name + "/child", "../todo.md", "unlisted.txt"):
            with self.subTest(item=item):
                path = self.root / "probe.zip"
                with zipfile.ZipFile(path, "w") as archive:
                    for n, data in entries.items():
                        archive.writestr(n, data)
                    archive.writestr(item, b"synthetic")
                self.assertFalse(backup.verify_backup(path)["ok"])
        for field, value in (("profiles", None), ("files", {}), ("files", [None]), ("added", True)):
            manifest = json.loads(entries["manifest.json"])
            manifest[field] = value
            with zipfile.ZipFile(path, "w") as archive:
                for n, data in entries.items():
                    archive.writestr(n, json.dumps(manifest) if n == "manifest.json" else data)
            self.assertFalse(backup.verify_backup(path)["ok"])

    def test_sqlite_copy_failure_leaves_no_temp_file(self):
        path = self.root / "damaged.sqlite"
        path.write_bytes(b"not-a-database")
        with patch.object(tempfile, "tempdir", str(self.root)), self.assertRaises(sqlite3.Error):
            backup._sqlite_backup_to_temp(path)
        self.assertEqual(list(self.root.glob("cookies-backup-*")), [])

    def test_build_is_invisible_and_name_can_be_published_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from engine import proxy_checker
        barrier = Barrier(2)
        def prepare(*args):
            self.assertEqual(proxy_checker.iter_profiles(), [])
            barrier.wait(timeout=10)
        with patch.object(create_profile, "_generate_profile_fingerprint", side_effect=prepare), ThreadPoolExecutor(2) as pool:
            attempts = [pool.submit(create_profile.create_profile, "shared", "") for _ in range(2)]
            results = [future.exception() for future in attempts]
        self.assertEqual(results.count(None), 1)
        self.assertEqual([p.name for p in proxy_checker.iter_profiles()], ["shared"])
