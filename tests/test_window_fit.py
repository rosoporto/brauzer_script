import contextlib
import io
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from engine import launcher


class WindowFitTest(unittest.TestCase):
    def test_large_window_fits_without_changing_saved_fingerprint(self):
        fp = {"screen.width": 1920, "screen.height": 1080,
              "window.outerWidth": 1920, "window.outerHeight": 1080,
              "window.innerWidth": 1904, "window.innerHeight": 995}
        original = dict(fp)
        config = {"humanize": True, "headless": False, "locale": "en-US",
                  "window": (1920, 1080)}
        screen = SimpleNamespace(max_width=1536, max_height=864)
        with patch("camoufox.utils.get_screen_cons", return_value=screen), \
                patch("camoufox.utils._physical_scale", return_value=1), \
                contextlib.redirect_stdout(io.StringIO()):
            args = launcher._launch_kwargs(Path("test"), config, None, None, False, fp)
        self.assertEqual(fp, original)
        self.assertEqual(args["window"], (1536, 864))
        self.assertEqual(args["config"]["screen.width"], 1920)
        self.assertEqual(args["config"]["window.outerWidth"], 1536)
        self.assertEqual(args["config"]["window.innerWidth"], 1520)
        self.assertEqual(args["config"]["window.outerHeight"], 864)
        self.assertEqual(args["config"]["window.innerHeight"], 779)

    def test_headless_keeps_original_geometry(self):
        fp = {"window.outerWidth": 1920, "window.outerHeight": 1080}
        actual, window = launcher._fit_profile_window(fp, {"headless": True})
        self.assertEqual(actual, fp)
        self.assertIsNone(window)


if __name__ == "__main__":
    unittest.main()
