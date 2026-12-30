import os
import io
import contextlib
import subprocess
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

    def test_preview_matches_full_execution_in_both_directions(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                source, dest = root / 'source', root / 'dest'
                for base in (source, dest):
                    (base / 'profiles').mkdir(parents=True)
                    (base / 'backups').mkdir()
                    (base / 'engine').mkdir()
                    (base / 'engine/launcher.py').write_text('app')
                    (base / 'sync_work.ps1').write_text('app')
                if reverse:
                    source, dest = dest, source
                for base, names in ((source, {'same': '1', 'changed': 'new', 'added': 'new'}),
                                    (dest, {'same': '1', 'changed': 'old', 'removed': 'old'})):
                    for name, value in names.items():
                        (base / 'profiles' / name).mkdir()
                        (base / 'profiles' / name / 'data').write_text(value)
                        (base / 'backups' / (name + '.zip')).write_text(value)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(sync_data.transfer(source, dest, full=True, mirror=True, dry_run=True), 0)
                preview = out.getvalue()
                for fragment in ('profiles/same: пропуск', 'profiles/added: добавление',
                                 'profiles/changed: замена', 'profiles/removed: перемещение в историю',
                                 'backups/changed.zip: замена', 'backups/removed.zip: перемещение в историю'):
                    self.assertIn(fragment, preview)
                self.assertEqual(sync_data.transfer(source, dest, full=True, mirror=True), 0)
                self.assertEqual((dest / 'profiles/changed/data').read_text(), 'new')
                self.assertEqual((dest / 'profiles/added/data').read_text(), 'new')
                self.assertFalse((dest / 'profiles/removed').exists())
                self.assertEqual((dest / 'backups/changed.zip').read_text(), 'new')
                self.assertFalse((dest / 'backups/removed.zip').exists())
                self.assertTrue(any(p.read_text() == 'old' for p in (dest / '.zwork/history').rglob('data')))
                self.assertTrue(any(p.read_text() == 'old' for p in (dest / '.zwork/history').rglob('removed.zip')))

    def test_insufficient_space_and_busy_profile_stop_before_application_copy(self):
        for root in (self.source, self.dest):
            (root / 'engine').mkdir(exist_ok=True)
            (root / 'engine/launcher.py').write_text('old' if root == self.dest else 'new')
            (root / 'sync_work.ps1').write_text('app')
        with patch.object(sync_data.shutil, 'disk_usage', return_value=type('Disk', (), {'free': 0})()):
            with self.assertRaisesRegex(OSError, 'Недостаточно места'):
                sync_data.transfer(self.source, self.dest, full=True, mirror=True)
        self.assertEqual((self.dest / 'engine/launcher.py').read_text(), 'old')
        self.assertFalse(self.b.exists())
        lock = utils.ProfileLock(self.a)
        lock.acquire()
        try:
            with self.assertRaises(OSError):
                sync_data.transfer(self.source, self.dest, full=True, mirror=True)
        finally:
            lock.release()
        self.assertEqual((self.dest / 'engine/launcher.py').read_text(), 'old')
        self.assertFalse(self.b.exists())

    def test_preview_conflict_matches_non_destructive_transfer(self):
        self.b.mkdir(parents=True)
        (self.b / 'marker').write_bytes(b'different')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(sync_data.transfer(self.source, self.dest, dry_run=True), 0)
        self.assertIn('profiles/acc: конфликт', out.getvalue())
        self.assertEqual(sync_data.transfer(self.source, self.dest), 2)
        self.assertEqual((self.b / 'marker').read_bytes(), b'different')
        self.assertEqual(next((self.dest / '.zwork/conflicts').rglob('marker')).read_bytes(), b'old')

    def test_backup_collision_and_reverse(self):
        for directory, payload in ((self.source, b"A"), (self.dest, b"B")):
            backups = directory / "backups"
            backups.mkdir()
            (backups / "example.zip").write_bytes(payload)
        self.assertEqual(sync_data.transfer(self.dest, self.source), 2)
        self.assertEqual((self.source / "backups/example.zip").read_bytes(), b"A")
        self.assertEqual(next((self.source / ".zwork/conflicts").rglob("example.zip")).read_bytes(), b"B")

    def test_full_application_copy_does_not_purge_or_touch_local_files(self):
        (self.source / 'code.py').write_text('new')
        (self.dest / 'extra.py').write_text('extra')
        (self.dest / '.env').write_text('private')
        sync_data.mirror_application(self.source, self.dest, False)
        self.assertEqual((self.dest / 'code.py').read_text(), 'new')
        self.assertEqual((self.dest / 'extra.py').read_text(), 'extra')
        self.assertEqual((self.dest / '.env').read_text(), 'private')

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
        (self.source / 'code.py').write_text('new')
        with patch.object(sync_data.app_transaction, '_apply', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                sync_data.mirror_application(self.source, self.dest, False)
        with self.assertRaises(OSError), utils.project_lease(self.dest):
            self.fail("interrupted application was exposed")
        sync_data.mirror_application(self.source, self.dest, False)
        with utils.project_lease(self.dest):
            pass

    def test_two_interrupted_retries_keep_original_snapshot_and_rollback(self):
        (self.dest / 'code.py').write_text('original')
        (self.source / 'code.py').write_text('updated')
        (self.source / 'new.py').write_text('new')
        marker = self.dest / '.zwork' / 'application.pending'
        original = sync_data.app_transaction._atomic_copy
        attempts = 0
        def interrupted(src, dst, temp_dir=None):
            nonlocal attempts
            if temp_dir is not None:
                attempts += 1
                if attempts in (2, 3):
                    raise KeyboardInterrupt()
            return original(src, dst, temp_dir)
        with patch.object(sync_data.app_transaction, '_atomic_copy', side_effect=interrupted):
            for i in range(2):
                with self.assertRaises(KeyboardInterrupt):
                    sync_data.mirror_application(self.source, self.dest, False)
                journal = utils.read_json_file(marker, what='test')
                if i == 0:
                    token = journal['transaction']
                self.assertEqual(journal['transaction'], token)
                folder = self.dest / '.zwork' / 'history' / ('application-' + token)
                self.assertEqual((folder / 'before/code.py').read_text(), 'original')
        sync_data.app_transaction.rollback(self.dest)
        self.assertEqual((self.dest / 'code.py').read_text(), 'original')
        self.assertFalse((self.dest / 'new.py').exists())
        self.assertFalse(marker.exists())

    def test_resume_rejects_changed_file_and_keeps_marker(self):
        (self.source / 'code.py').write_text('new')
        (self.dest / 'code.py').write_text('old')
        with patch.object(sync_data.app_transaction, '_apply', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                sync_data.mirror_application(self.source, self.dest, False)
        (self.dest / 'code.py').write_text('unexpected')
        with self.assertRaises(OSError):
            sync_data.mirror_application(self.source, self.dest, False)
        self.assertTrue((self.dest / '.zwork/application.pending').exists())
        self.assertEqual((self.dest / 'code.py').read_text(), 'unexpected')

    def test_code_modes_exclusions_and_merge(self):
        (self.source / 'code.py').write_text('new')
        (self.dest / 'extra.py').write_text('extra')
        (self.source / '.env').write_text('secret source')
        (self.dest / '.env').write_text('secret dest')
        (self.dest / 'python').mkdir()
        (self.dest / 'python/keep').write_text('runtime')
        sync_data.application_operation(self.source, self.dest, 'mirror')
        self.assertFalse((self.dest / 'extra.py').exists())
        self.assertEqual((self.dest / '.env').read_text(), 'secret dest')
        self.assertEqual((self.dest / 'python/keep').read_text(), 'runtime')
        (self.source / 'code.py').write_text('older')
        os.utime(self.source / 'code.py', (1_600_000_000, 1_600_000_000))
        sync_data.application_operation(self.source, self.dest, 'merge')
        self.assertEqual((self.dest / 'code.py').read_text(), 'new')

    def test_snapshot_corruption_prevents_copy_and_rollback(self):
        (self.source / 'code.py').write_text('new')
        (self.dest / 'code.py').write_text('old')
        with patch.object(sync_data.app_transaction, '_apply', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                sync_data.application_operation(self.source, self.dest, 'mirror')
        marker = self.dest / '.zwork/application.pending'
        data = utils.read_json_file(marker, what='test')
        folder = self.dest / '.zwork/history' / ('application-' + data['transaction'])
        (folder / 'after/code.py').write_text('corrupt')
        with self.assertRaises(OSError):
            sync_data.application_operation(self.source, self.dest, 'mirror')
        with self.assertRaises(OSError):
            sync_data.application_operation(self.source, self.dest, 'mirror', rollback=True)
        self.assertTrue(marker.exists())
        self.assertEqual((self.dest / 'code.py').read_text(), 'old')

    def test_process_termination_twice_then_rollback(self):
        for name in ('a.py', 'b.py'):
            (self.dest / name).write_text('old ' + name)
            (self.source / name).write_text('new ' + name)
        (self.source / 'c.py').write_text('new file')
        program = '''
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from engine import sync_data
original = sync_data.app_transaction._atomic_copy
def cut(source, target, temp_dir=None):
    original(source, target, temp_dir)
    if temp_dir is not None:
        os._exit(73)
sync_data.app_transaction._atomic_copy = cut
sync_data.application_operation(Path(sys.argv[2]), Path(sys.argv[3]), 'mirror')
'''
        marker = self.dest / '.zwork/application.pending'
        first_token = None
        for _ in range(2):
            result = subprocess.run([sys.executable, '-B', '-c', program,
                                     str(Path(__file__).resolve().parents[1]), str(self.source), str(self.dest)])
            self.assertEqual(result.returncode, 73)
            data = utils.read_json_file(marker, what='test')
            first_token = first_token or data['transaction']
            self.assertEqual(data['transaction'], first_token)
        sync_data.application_operation(self.source, self.dest, 'mirror', rollback=True)
        for name in ('a.py', 'b.py'):
            self.assertEqual((self.dest / name).read_text(), 'old ' + name)
        self.assertFalse((self.dest / 'c.py').exists())
        self.assertFalse(marker.exists())

    def test_process_termination_before_copy_and_after_verification(self):
        (self.source / 'code.py').write_text('new')
        (self.dest / 'code.py').write_text('old')
        program = '''
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from engine import sync_data
original = sync_data.app_transaction._apply
def cut(*args, **kwargs):
    if sys.argv[4] == 'after':
        original(*args, **kwargs)
    os._exit(73)
sync_data.app_transaction._apply = cut
sync_data.application_operation(Path(sys.argv[2]), Path(sys.argv[3]), 'mirror')
'''
        for phase in ('before', 'after'):
            (self.dest / 'code.py').write_text('old')
            result = subprocess.run([sys.executable, '-B', '-c', program,
                                     str(Path(__file__).resolve().parents[1]), str(self.source), str(self.dest), phase])
            self.assertEqual(result.returncode, 73)
            self.assertTrue((self.dest / '.zwork/application.pending').exists())
            sync_data.application_operation(self.source, self.dest, 'mirror')
            self.assertEqual((self.dest / 'code.py').read_text(), 'new')
            self.assertFalse((self.dest / '.zwork/application.pending').exists())
