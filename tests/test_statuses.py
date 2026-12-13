"""Регрессионные тесты честных статусов (ревью 2.13/2.14)."""

import io
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import proxy_checker, status, utils  # noqa: E402


def fake_session(pinterest_status: int):
    ip_resp = types.SimpleNamespace(status_code=200, text="203.0.113.7", raise_for_status=lambda: None)
    head_resp = types.SimpleNamespace(status_code=pinterest_status)
    session = mock.Mock()
    session.get.return_value = ip_resp
    session.head.return_value = head_resp
    return session


class ProxyCheckerStatusTest(unittest.TestCase):
    def test_http_403_is_partial_not_plain_ok(self):
        with mock.patch("requests.Session", return_value=fake_session(403)):
            result = proxy_checker.check_proxy(None)
        self.assertTrue(result["ok"])  # сеть работает
        self.assertFalse(result["pinterest_ok"])
        self.assertIn("403", result["warning"])
        self.assertIn("PARTIAL", proxy_checker.format_result(result))

    def test_http_308_is_ok(self):
        with mock.patch("requests.Session", return_value=fake_session(308)):
            result = proxy_checker.check_proxy(None)
        self.assertTrue(result["ok"])
        self.assertTrue(result["pinterest_ok"])
        self.assertIsNone(result["warning"])
        self.assertIn("OK", proxy_checker.format_result(result))


class StatusWordingTest(unittest.TestCase):
    def test_cookies_label_is_file_fact_not_login_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            profiles = Path(tmp) / "profiles"
            (profiles / "acc_empty").mkdir(parents=True)
            with_cookies = profiles / "acc_full" / "browser_data"
            with_cookies.mkdir(parents=True)
            (with_cookies / "cookies.sqlite").write_bytes(b"")
            out = io.StringIO()
            with mock.patch.object(utils, "PROFILES_DIR", profiles):
                with redirect_stdout(out):
                    code = status.main([])
            text = out.getvalue()
            self.assertEqual(code, 0)
            self.assertIn("cookies: нет", text)
            self.assertIn("cookies: есть", text)
            self.assertNotIn("сессия есть", text)


if __name__ == "__main__":
    unittest.main()
