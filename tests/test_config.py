"""Регрессионные тесты единой конфигурации (ревью 2.8/2.17)."""

import sys
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import config as app_config  # noqa: E402
from engine import create_profile, launcher, utils  # noqa: E402


class ValidateConfigTest(unittest.TestCase):
    def test_defaults_valid(self):
        cfg = app_config.validate_config({})
        self.assertEqual(cfg["window"], [1920, 1080])
        self.assertEqual(cfg["os"], "windows")
        self.assertNotIn("timezone", cfg)

    def test_window_out_of_range_rejected(self):
        with self.assertRaises(utils.ConfigError):
            app_config.validate_config({"window": [100, 100]})

    def test_window_bool_rejected(self):
        with self.assertRaises(utils.ConfigError):
            app_config.validate_config({"window": [True, 768]})

    def test_start_url_scheme_required(self):
        with self.assertRaises(utils.ConfigError):
            app_config.validate_config({"start_url": "ftp://example.com"})

    def test_unsupported_version_rejected(self):
        with self.assertRaises(utils.ConfigError):
            app_config.validate_config({"version": 99})

    def test_old_config_with_timezone_null_accepted_and_dropped(self):
        cfg = app_config.validate_config({"timezone": None, "window": [800, 600]})
        self.assertNotIn("timezone", cfg)
        self.assertEqual(cfg["window"], [800, 600])

    def test_existing_explicit_window_is_preserved(self):
        cfg = app_config.validate_config({"window": [1366, 768]})
        self.assertEqual(cfg["window"], [1366, 768])


class CreateProfileValidationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.profiles = Path(self.tmp.name) / "profiles"
        self.profiles.mkdir()
        patcher = mock.patch.object(utils, "PROFILES_DIR", self.profiles)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_invalid_window_creates_nothing(self):
        with self.assertRaises(utils.ConfigError):
            create_profile.create_profile("acc_bad", "", config_overrides={"window": [100, 100]})
        self.assertEqual(list(self.profiles.iterdir()), [])

    def test_valid_profile_config_passes_launcher_validation(self):
        profile = create_profile.create_profile("acc_ok", "", config_overrides={"window": [1200, 900]})
        data = utils.read_json_file(profile / "config.json", what="test")
        cfg = launcher._load_config(profile, logger=mock.Mock(warning=lambda *a: None, info=lambda *a: None))
        self.assertEqual(cfg["window"], (1200, 900))
        self.assertNotIn("timezone", data)

    def test_interactive_default_and_invalid_window(self):
        for answer in ("", "invalid"):
            with self.subTest(answer=answer), \
                    mock.patch("builtins.input", side_effect=["synthetic", "", "", answer, "3", "", "", ""]), \
                    mock.patch.object(create_profile, "create_profile", return_value=self.profiles / "synthetic") as create, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(create_profile._interactive(), 0)
                self.assertEqual(create.call_args.kwargs["config_overrides"]["window"], [1920, 1080])


class TransactionalCreateTest(CreateProfileValidationTest):
    def test_failure_midway_leaves_no_profile(self):
        real_write = utils.atomic_write_json
        calls = {"n": 0}

        def flaky(path, data):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("simulated disk failure")
            return real_write(path, data)

        with mock.patch.object(utils, "atomic_write_json", flaky):
            with self.assertRaises(OSError):
                create_profile.create_profile("acc_fail", "")
        # ни готового профиля, ни .tmp-остатков — повтор с тем же именем возможен
        self.assertEqual(list(self.profiles.iterdir()), [])
        profile = create_profile.create_profile("acc_fail", "")
        self.assertTrue((profile / "config.json").exists())


class MissingProfileTest(unittest.TestCase):
    def test_missing_profile_is_controlled_exit_2(self):
        # Раньше _resolve_profile() стоял до try — ConfigError улетал трейсбеком.
        with mock.patch.object(utils, "PROFILES_DIR", Path(tempfile.gettempdir()) / "no_such_profiles_dir_xyz"):
            code = launcher.run("definitely_missing_profile_xyz")
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
