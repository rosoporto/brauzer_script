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
                raise KeyboardInterrupt("interrupted")
            return original(path, target)
        with patch.object(Path, "rename", interrupted), self.assertRaises(KeyboardInterrupt):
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
        self.assertEqual({p.name for p in (self.dest / ".zwork").iterdir()}, {"transfer.lock"})
        self.assertEqual({p.name for p in (self.source / ".zwork").iterdir()}, {"transfer.lock"})

    def test_backup_collision_and_reverse(self):
        for directory, payload in ((self.source, b"A"), (self.dest, b"B")):
            backups = directory / "backups"
            backups.mkdir()
            (backups / "example.zip").write_bytes(payload)
        self.assertEqual(sync_data.transfer(self.dest, self.source), 2)
        self.assertEqual((self.source / "backups/example.zip").read_bytes(), b"A")
        self.assertEqual(next((self.source / ".zwork/conflicts").rglob("example.zip")).read_bytes(), b"B")

    def test_full_application_copy_does_not_purge_or_touch_local_files(self):
        with patch.object(sync_data.subprocess, "run") as run:
            run.return_value.returncode = 1
            sync_data.mirror_application(self.source, self.dest, False)
        args = run.call_args.args[0]
        self.assertIn("/E", args)
        self.assertNotIn("/MIR", args)
        self.assertIn(".env*", args)
        self.assertIn(str(self.source / "logs"), args)
        self.assertNotIn("/XC", args)
        self.assertEqual(run.call_count, 2)

    def test_invalid_source_fails_before_mirror(self):
        with patch.object(sync_data, "mirror_application") as mirror:
            with self.assertRaises(OSError):
                sync_data.transfer(self.source, self.dest, full=True, mirror=True)
        mirror.assert_not_called()

    def test_source_profile_lock_held_during_publish(self):
        original = sync_data.publish
        def observe(source, destination, state, *, full):
            with self.assertRaises(OSError):
                sync_data.check_idle(source)
            return original(source, destination, state, full=full)
        with patch.object(sync_data, "publish", side_effect=observe):
            self.assertEqual(sync_data.transfer(self.source, self.dest), 0)

    def test_corrupt_journal_reports_history_without_traceback(self):
        state = self.dest / ".zwork"
        state.mkdir()
        (state / "pending.json").write_text('{"kind":1,"name":null,"version":{}}')
        with self.assertRaisesRegex(ValueError, "history"):
            sync_data.transfer(self.source, self.dest)
        with self.assertRaisesRegex(OSError, "Прерван перенос"):
            sync_data.transfer(self.source, self.dest, dry_run=True)


    def test_recovery_refuses_unexpected_live_profile(self):
        self.assertEqual(sync_data.transfer(self.source, self.dest), 0)
        (self.a / "marker").write_bytes(b"new")
        original = Path.rename
        def interrupted(path, target):
            if path.parent.name.startswith("transfer-"):
                raise KeyboardInterrupt()
            return original(path, target)
        with patch.object(Path, "rename", interrupted), self.assertRaises(KeyboardInterrupt):
            sync_data.transfer(self.source, self.dest, full=True)
        self.b.mkdir()
        (self.b / "marker").write_bytes(b"unexpected")
        with self.assertRaisesRegex(OSError, "Непроверенная версия"):
            sync_data.transfer(self.source, self.dest)
        self.assertEqual((self.b / "marker").read_bytes(), b"unexpected")
        self.assertEqual(next((self.dest / ".zwork/history").rglob("marker")).read_bytes(), b"old")
        self.assertTrue((self.dest / ".zwork/pending.json").exists())

    def test_incomplete_application_cannot_be_sent_back_to_original(self):
        self.assertEqual(sync_data.transfer(self.source, self.dest), 0)
        (self.a / "marker").write_bytes(b"new")
        for root in (self.source, self.dest):
            (root / "engine").mkdir()
            (root / "engine/launcher.py").touch()
            (root / "sync_work.ps1").touch()
        state = self.dest / ".zwork"
        utils.atomic_write_json(state / "application.pending", {"source": str(self.source)})
        with patch.object(sync_data, "mirror_application") as mirror:
            with self.assertRaisesRegex(OSError, "application.pending"):
                sync_data.transfer(self.dest, self.source, full=True, mirror=True)
            with self.assertRaisesRegex(OSError, "application.pending"):
                sync_data.transfer(self.source, self.dest)
            mirror.assert_not_called()
        self.assertTrue((state / "application.pending").exists())
        self.assertEqual((self.b / "marker").read_bytes(), b"old")

    def test_interrupted_application_copy_blocks_launch_until_retry(self):
        with patch.object(sync_data.subprocess, "run") as run:
            run.side_effect = [type("Result", (), {"returncode": code})() for code in (1, 8)]
            with self.assertRaises(OSError):
                sync_data.mirror_application(self.source, self.dest, False)
        with self.assertRaises(OSError), utils.project_lease(self.dest):
            self.fail("interrupted application was exposed")
        with patch.object(sync_data.subprocess, "run") as run:
            run.return_value.returncode = 1
            sync_data.mirror_application(self.source, self.dest, False)
        with utils.project_lease(self.dest):
            pass
