import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import config, create_profile, status, utils


class ProfileGroupsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profiles = Path(self.tmp.name) / "profiles"
        self.profiles.mkdir()
        patcher = patch.object(utils, "PROFILES_DIR", self.profiles)
        patcher.start()
        self.addCleanup(patcher.stop)

    def profile(self, name, group=None):
        return create_profile.create_profile(name, "", config_overrides={"group": group}, make_fingerprint=False)

    def test_create_group_and_show_in_order(self):
        self.profile("one", "Avito")
        self.profile("two", "Pinterest")
        self.profile("three")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(status.main([]), 0)
        text = out.getvalue()
        self.assertLess(text.index("Группа: Avito"), text.index("one"))
        self.assertLess(text.index("one"), text.index("Группа: Pinterest"))
        self.assertLess(text.index("Группа: Без группы"), text.index("three"))

    def test_change_group_preserves_other_config_and_lock(self):
        p = self.profile("one", "Avito")
        path = p / utils.CONFIG_FILENAME
        data = utils.read_json_file(path, what="test")
        data["future_key"] = "preserved"
        utils.atomic_write_json(path, data)
        lock = utils.ProfileLock(p)
        lock.acquire()
        try:
            with self.assertRaises(utils.ProfileBusy):
                status.set_group(p, "Other")
        finally:
            lock.release()
        status.set_group(p, " Other ")
        result = utils.read_json_file(path, what="test")
        self.assertEqual(result["group"], "Other")
        self.assertEqual(result["future_key"], "preserved")
        status.set_group(p, "")
        self.assertIsNone(utils.read_json_file(path, what="test")["group"])

    def test_menu_rename_reports_busy_and_keeps_other_profiles(self):
        p = self.profile("one", "Avito")
        q = self.profile("two", "Avito")
        lock = utils.ProfileLock(p)
        lock.acquire()
        out = io.StringIO()
        try:
            with patch("builtins.input", side_effect=["2", "Avito", "Work", ""]), contextlib.redirect_stdout(out):
                status._menu()
        finally:
            lock.release()
        self.assertIn("Обновлено профилей: 1 из 2", out.getvalue())
        self.assertEqual(status.profile_status(p)["group"], "Avito")
        self.assertEqual(status.profile_status(q)["group"], "Work")

    def test_invalid_group_rejected(self):
        for value in ("Без группы", "bad\nname", "x" * 81, 3):
            with self.subTest(value=value), self.assertRaises(utils.ConfigError):
                config.normalize_group(value)

    def test_rename_does_not_merge_or_overwrite_concurrent_move(self):
        p = self.profile("one", "Avito")
        self.profile("two", "Pinterest")
        out = io.StringIO()
        with patch("builtins.input", side_effect=["2", "Avito", "Pinterest", ""]), contextlib.redirect_stdout(out):
            status._menu()
        self.assertIn("уже существует", out.getvalue())
        with self.assertRaises(utils.ConfigError):
            status.set_group(p, "Work", expected_group="Old")
        self.assertEqual(status.profile_status(p)["group"], "Avito")
