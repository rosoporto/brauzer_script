"""Прочие регрессии из ревью: lock-файл, битый JSON, имена, кириллица, cwd check_uv."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import create_profile, utils  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class ProfileLockSizeTest(unittest.TestCase):
    def test_lock_file_does_not_grow_on_each_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "acc_lock"
            profile.mkdir()
            for _ in range(3):
                lock = utils.ProfileLock(profile)
                lock.acquire()
                lock.release()
            size = (profile / utils.SESSION_LOCK_NAME).stat().st_size
            self.assertEqual(size, 1)


class BadJsonTest(unittest.TestCase):
    def test_broken_json_raises_and_file_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            original = "{broken json,,,"
            path.write_text(original, encoding="utf-8")
            with self.assertRaises(utils.ConfigError):
                utils.read_json_file(path, what="test")
            self.assertEqual(path.read_text(encoding="utf-8"), original)


class BadNamesAndCyrillicTest(unittest.TestCase):
    def test_invalid_names_rejected_before_any_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            profiles = Path(tmp) / "profiles"
            profiles.mkdir()
            with mock.patch.object(utils, "PROFILES_DIR", profiles):
                for bad in ("CON", "../evil", "acc:1", "acc "):
                    with self.assertRaises(utils.ProfileNameError, msg=bad):
                        create_profile.create_profile(bad, "")
            self.assertEqual(list(profiles.iterdir()), [])

    def test_profile_in_cyrillic_path_with_spaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            profiles = Path(tmp) / "Тест Проекты А Б" / "profiles"
            profiles.mkdir(parents=True)
            with mock.patch.object(utils, "PROFILES_DIR", profiles):
                profile = create_profile.create_profile("acc_cyr", "")
            self.assertTrue((profile / "config.json").exists())
            self.assertTrue((profile / "start.bat").exists())


class CheckUvForeignCwdTest(unittest.TestCase):
    def test_check_uv_lock_from_other_directory(self):
        script = ROOT / "engine" / "check_uv_lock.ps1"
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=180,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("in sync", proc.stdout)


if __name__ == "__main__":
    unittest.main()
