import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import create_profile, launcher, utils


class LocaleSelectionTest(unittest.TestCase):
    def test_suggested_and_explicit_choice(self):
        for country, suggested, answer, expected in (
            ("RU", "ru-RU", "", "ru-RU"),
            ("LV", "lv-LV", "", "lv-LV"),
            ("RU", "ru-RU", "3", "en-US"),
            (None, None, "4", "en-GB"),
        ):
            with self.subTest(country=country, answer=answer), \
                    patch.object(create_profile, "_suggest_locale", return_value=(country, suggested)), \
                    patch("builtins.input", return_value=answer), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(create_profile._select_locale("proxy"), expected)

    def test_no_default_without_country_and_eof(self):
        with patch.object(create_profile, "_suggest_locale", return_value=(None, None)), \
                patch("builtins.input", side_effect=["", "2"]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(create_profile._select_locale("proxy"), "lv-LV")
        with patch.object(create_profile, "_suggest_locale", return_value=(None, None)), \
                patch("builtins.input", side_effect=EOFError), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(utils.ConfigError):
                create_profile._select_locale("proxy")

    def test_selection_persisted_and_sent_to_browser(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(utils, "PROFILES_DIR", Path(tmp) / "profiles"):
            profile = create_profile.create_profile("synthetic", "", config_overrides={"locale": "lv-LV"},
                                                    make_fingerprint=False)
            data = utils.read_json_file(profile / "config.json", what="test")
            self.assertEqual(data["locale"], "lv-LV")
            kwargs = launcher._launch_kwargs(profile, data, None, None, True)
            self.assertEqual(kwargs["locale"], "lv-LV")

    def test_no_proxy_does_not_query_network(self):
        with patch("requests.Session", side_effect=AssertionError("unexpected network")):
            self.assertEqual(create_profile._suggest_locale(""), (None, None))


if __name__ == "__main__":
    unittest.main()
