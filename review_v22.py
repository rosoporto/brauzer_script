"""Place next to engine/ and tests/. Offline acceptance tests. Red = unmet requirement."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from engine import backup, launcher, utils, proxy_checker, fingerprint_manager as fp
from tests.test_v22_stability import valid_fp_cfg


class Review(unittest.TestCase):
    def test_missing_proxy_launch_blocked(self):
        (self.p / "proxy.json").unlink()
        with self.assertRaises(utils.ConfigError):
            utils.load_proxy(self.p)

    def test_v2_missing_fp_blocked(self):
        (self.p / "fingerprint.json").unlink()
        with self.assertRaises(fp.FingerprintError):
            fp.load_or_migrate_fingerprint(self.p)

    def test_response_407(self):
        self.assertFalse(self.network("192.0.2.1", [SimpleNamespace(status_code=407)])["ok"])

    def test_runtime_error_exit(self):
        log = Mock()
        with patch.object(utils, "setup_logging", return_value=log), \
             patch.object(launcher.portable, "install_runtime", side_effect=ImportError("demo")), \
             contextlib.redirect_stdout(io.StringIO()):
            try:
                rc = launcher.run(str(self.p))
            except ImportError:
                rc = None
        self.assertNotEqual(log.info.call_args.args[2], 0)
        self.assertIsInstance(rc, int)
        self.assertNotEqual(rc, 0)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.p = self.root / "demo"
        self.p.mkdir()
        self.enterContext(patch.object(backup, "BACKUPS_DIR", self.root / "copies"))
        self.write("proxy.json", {"raw": ""})
        self.write("config.json", {"version": 2})
        self.write("fingerprint.json", {"schema_version": 1, "camoufox_config": valid_fp_cfg()})
        (self.p / "todo.md").touch()

    def write(self, name, value):
        (self.p / name).write_text(json.dumps(value), encoding="utf-8")

    def check_archive(self):
        return backup.verify_backup(backup.create_backup([self.p]).path)["ok"]

    def manifest(self, value):
        path = self.root / "probe.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("manifest.json", json.dumps(value))
        self.assertFalse(backup.verify_backup(path)["ok"])

    def test_valid_new(self):
        self.assertTrue(self.check_archive())

    def test_empty_manifest(self):
        self.manifest({})

    def test_null_profiles(self):
        self.manifest({"profiles": None})

    def test_missing_proxy(self):
        (self.p / "proxy.json").unlink()
        try:
            result = backup.create_backup([self.p])
        except OSError:
            return
        self.assertTrue(result.stats.partial)

    def test_invalid_proxy(self):
        self.write("proxy.json", {})
        with self.assertRaises(utils.ConfigError):
            utils.load_proxy(self.p)
        self.assertFalse(self.check_archive())

    def test_invalid_config(self):
        self.write("config.json", {"version": "2"})
        with self.assertRaises(utils.ConfigError):
            launcher._load_config(self.p, Mock())
        self.assertFalse(self.check_archive())

    def test_bom(self):
        f = self.p / "proxy.json"
        f.write_text(f.read_text(encoding="utf8"), encoding="utf-8-sig")
        utils.load_proxy(self.p)
        self.assertTrue(self.check_archive())

    def test_empty_cookie_database(self):
        data = self.p / "browser_data"
        data.mkdir()
        (data / "cookies.sqlite").touch()
        self.assertFalse(self.check_archive())

    def test_schema_bool(self):
        with self.assertRaises(fp.FingerprintError):
            fp._validate_payload({"schema_version": True, "camoufox_config": valid_fp_cfg()}, self.p)

    def test_repeated_migration(self):
        self.write("config.json", {"version": 1})
        def save(**kwargs):
            self.write("fingerprint.json", {"schema_version": 1, "camoufox_config": valid_fp_cfg()})
            return valid_fp_cfg()
        with patch.object(fp, "save_profile_fingerprint", side_effect=save) as saver:
            for _ in range(2):
                (self.p / "fingerprint.json").unlink()
                try:
                    fp.load_or_migrate_fingerprint(self.p)
                except fp.FingerprintError:
                    break
            self.assertEqual(saver.call_count, 1)

    def test_url_mask(self):
        secret = "demo@tail"
        self.assertNotIn("tail", utils.scrub_secrets("http://u:" + secret + "@example.invalid:80", [secret]))

    def test_short_mask(self):
        self.assertNotIn("xyz", utils.scrub_secrets(repr(dict(password="xyz")), ["xyz"]))

    def test_bad_colon_input(self):
        with self.assertRaises(utils.ProxyError) as caught:
            utils.parse_proxy("example.invalid:80:u:demo@tail")
        self.assertNotIn("tail", str(caught.exception))

    def test_ipv6_without_auth(self):
        self.assertEqual(utils.parse_proxy("http://[2001:db8::1]:8080")["server"], "http://[2001:db8::1]:8080")

    def network(self, body, error):
        session = Mock()
        session.get.return_value = SimpleNamespace(status_code=200, text=body, raise_for_status=lambda: None)
        session.head.side_effect = error
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        with patch("requests.Session", return_value=session), patch("time.sleep"):
            return proxy_checker.check_proxy({"server": "http://example.invalid:80"})

    def test_ip_body(self):
        self.assertFalse(self.network("<html>error</html>", [SimpleNamespace(status_code=200)])["ok"])

    def test_auth_exception(self):
        from requests.exceptions import ProxyError
        result = self.network("192.0.2.1", ProxyError("Tunnel connection failed: 407 Proxy Authentication Required"))
        self.assertFalse(result["ok"])

    def test_other_tab_survives(self):
        first, second, cm = Mock(), Mock(), MagicMock()
        ctx = cm.__enter__.return_value
        ctx.pages = [first, second]
        def close_first(*args):
            ctx.pages.remove(first)
            raise RuntimeError("Target page, context or browser has been closed")
        first.wait_for_timeout.side_effect = close_first
        second.wait_for_timeout.side_effect = lambda *args: ctx.pages.clear()
        self.enterContext(patch.dict(sys.modules, {"camoufox.sync_api": SimpleNamespace(Camoufox=Mock(return_value=cm))}))
        self.enterContext(patch.object(launcher.portable, "install_runtime"))
        self.enterContext(patch.object(launcher.portable, "find_browser", return_value=self.root / "demo.exe"))
        self.enterContext(patch.object(utils, "setup_logging", return_value=Mock()))
        self.enterContext(patch.object(proxy_checker, "check_proxy", return_value=dict(ok=True, exit_ip="demo", latency_ms=1, pinterest_status=200)))
        with contextlib.redirect_stdout(io.StringIO()):
            launcher.run(str(self.p), "about:blank", close_after=1)
        self.assertTrue(second.wait_for_timeout.called)


if __name__ == "__main__":
    unittest.main(verbosity=2)
