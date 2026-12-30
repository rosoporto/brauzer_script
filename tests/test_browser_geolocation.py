import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import config, launcher, utils


class BrowserGeolocationTests(unittest.TestCase):
    def test_explicit_setting_and_legacy_behavior(self):
        for value in (True, False, None):
            data = config.validate_config({"browser_geolocation": value})
            args = launcher._launch_kwargs(Path("profile"), data, None, None, True)
            if value is None:
                self.assertNotIn("firefox_user_prefs", args)
            else:
                self.assertEqual(args["firefox_user_prefs"]["geo.enabled"], value)
        with self.assertRaises(utils.ConfigError):
            config.validate_config({"browser_geolocation": "false"})

    def test_choice_is_saved_and_enter_preserves_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            path = profile / utils.CONFIG_FILENAME
            utils.atomic_write_json(path, {"custom_key": "preserve"})
            data = config.validate_config({})
            with patch("builtins.input", side_effect=["bad", "2"]), contextlib.redirect_stdout(io.StringIO()):
                launcher._choose_geolocation(profile, data)
            self.assertFalse(data["browser_geolocation"])
            self.assertEqual(utils.read_json_file(path, what="test"), {"custom_key": "preserve", "browser_geolocation": False})
            with patch("builtins.input", return_value=""), contextlib.redirect_stdout(io.StringIO()):
                launcher._choose_geolocation(profile, data)
            self.assertFalse(data["browser_geolocation"])
            with patch("builtins.input", return_value="1"), contextlib.redirect_stdout(io.StringIO()):
                launcher._choose_geolocation(profile, data)
            self.assertTrue(utils.read_json_file(path, what="test")["browser_geolocation"])


if __name__ == "__main__":
    unittest.main()
