import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import sync_data, utils


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source, self.dest = self.root / "Источник А", self.root / "Копия Б"
        self.a = self.source / "profiles" / "acc"
        self.b = self.dest / "profiles" / "acc"
        self.a.mkdir(parents=True)
        self.dest.mkdir()
        (self.a / "marker").write_bytes(b"old")

    def test_retry_conflict_then_full_replace_with_history(self):
        self.assertEqual(sync_data.transfer(self.source, self.dest), 0)
        (self.a / "marker").write_bytes(b"new")
        (self.b / "stale-wal").touch()
        for _ in range(2):
            self.assertEqual(sync_data.transfer(self.source, self.dest), 2)
            self.assertEqual((self.b / "marker").read_bytes(), b"old")
        conflicts = list((self.dest / ".zwork/conflicts").rglob("marker"))
        self.assertEqual([f.read_bytes() for f in conflicts], [b"new"])
        self.assertEqual(sync_data.transfer(self.source, self.dest, full=True), 0)
        self.assertFalse((self.b / "stale-wal").exists())
        self.assertEqual((self.b / "marker").read_bytes(), b"new")
        self.assertEqual(next((self.dest / ".zwork/history").rglob("marker")).read_bytes(), b"old")

    def test_interrupted_publication_can_be_retried(self):
        self.assertEqual(sync_data.transfer(self.source, self.dest), 0)
        (self.a / "marker").write_bytes(b"new")
        original = Path.rename
        def interrupted(path, target):
            if path.parent.name.startswith("transfer-"):
                raise OSError("interrupted")
            return original(path, target)
        with patch.object(Path, "rename", interrupted), self.assertRaises(OSError):
            sync_data.transfer(self.source, self.dest, full=True)
        self.assertTrue((self.dest / ".zwork/pending.json").exists())
        with self.assertRaises(OSError), utils.project_lease(self.dest):
            self.fail("interrupted profile was exposed")
        self.assertEqual(sync_data.transfer(self.source, self.dest, full=True), 0)
        self.assertEqual((self.b / "marker").read_bytes(), b"new")

    def test_busy_copy_and_nested_root(self):
        lock = utils.ProfileLock(self.a)
        lock.acquire()
        try:
            with self.assertRaises(OSError):
                sync_data.transfer(self.source, self.dest)
            self.assertFalse(self.b.exists())
        finally:
            lock.release()
        with self.assertRaises(OSError):
            sync_data.transfer(self.source, self.a)

    def test_dry_run_preserves_both_roots(self):
        self.assertEqual(sync_data.transfer(self.source, self.dest, dry_run=True), 0)
        self.assertFalse(self.b.exists())
        self.assertFalse((self.dest / ".zwork").exists())
        self.assertFalse((self.source / ".zwork").exists())

    def test_backup_collision_and_reverse(self):
        for directory, payload in ((self.source, b"A"), (self.dest, b"B")):
            backups = directory / "backups"
            backups.mkdir()
            (backups / "example.zip").write_bytes(payload)
        self.assertEqual(sync_data.transfer(self.dest, self.source), 2)
        self.assertEqual((self.source / "backups/example.zip").read_bytes(), b"A")
        self.assertEqual(next((self.source / ".zwork/conflicts").rglob("example.zip")).read_bytes(), b"B")
