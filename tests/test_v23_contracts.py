import contextlib
import http.server
import io
import json
import socket
import time
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import config, create_profile, fingerprint_manager as fp, launcher, proxy_checker, status, utils
from tests.test_v22_stability import valid_fp_cfg


class MigrationTest(unittest.TestCase):
    def test_interrupted_migration_retry_retains_original(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        original = {"version": 1, "custom_field": "preserve"}
        config_path = folder / "config.json"
        utils.atomic_write_json(config_path, original)
        self.enterContext(patch.object(launcher.portable, "install_runtime"))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        def save(profile_dir, **kwargs):
            utils.atomic_write_json(profile_dir / "fingerprint.json", {"schema_version": 1, "camoufox_config": valid_fp_cfg()})
        generate = self.enterContext(patch.object(fp, "save_profile_fingerprint", side_effect=save))
        write = utils.atomic_write_json
        def fail_version(path, obj):
            if path == config_path:
                raise OSError("simulated interruption")
            write(path, obj)
        with patch.object(utils, "atomic_write_json", fail_version):
            self.assertEqual(create_profile.main(["--migrate-fp", str(folder)]), 1)
        saved = (folder / "fingerprint.json").read_bytes()
        self.assertEqual(create_profile.main(["--migrate-fp", str(folder)]), 0)
        self.assertEqual(generate.call_count, 1)
        self.assertEqual(json.loads(config_path.read_bytes()), {**original, "version": 2})
        self.assertEqual((folder / "fingerprint.json").read_bytes(), saved)
        (folder / "fingerprint.json").unlink()
        self.assertEqual(create_profile.main(["--migrate-fp", str(folder)]), 1)

    def test_launch_requires_existing_fingerprint_even_for_v1(self):
        profile = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(utils, "setup_logging", return_value=Mock()))
        self.enterContext(patch.object(launcher.portable, "install_runtime"))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        utils.atomic_write_json(profile / "proxy.json", {"raw": ""})
        for data in ({}, {"version": 1}, {"version": 2}, None):
            path = profile / "config.json"
            if data is None:
                path.unlink()
            else:
                utils.atomic_write_json(path, data)
            self.assertEqual(launcher.run(str(profile)), 3)
            self.assertFalse((profile / "fingerprint.json").exists())

    def test_schema_matrix(self):
        for v in (True, 1.0, None, 2):
            with self.assertRaises(fp.FingerprintError):
                fp._validate_payload({"schema_version": v, "camoufox_config": valid_fp_cfg()}, Path("fp"))
        with self.assertRaises(fp.FingerprintError):
            fp._validate_payload({"camoufox_config": valid_fp_cfg()}, Path("fp"))
        self.assertEqual(fp._validate_payload(valid_fp_cfg(), Path("fp")), valid_fp_cfg())

    def test_url_and_invalid_encoding(self):
        for url in ("https://", "http://site:invalid/", "http://[::1"):
            with self.assertRaises(utils.ConfigError):
                config.validate_config({"start_url": url})
        for url in ("http://localhost:8000", "https://[::1]/?x=1"):
            self.assertEqual(config.validate_config({"start_url": url})["start_url"], url)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(utils, "PROFILES_DIR", root))
        for name in ("first", "second"):
            (root / name).mkdir()
        (root / "first/proxy.json").write_bytes(b"\xff")
        utils.atomic_write_json(root / "second/proxy.json", {"raw": ""})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(status.main([]), 0)
        self.assertIn("second", out.getvalue())
        self.assertFalse(proxy_checker.check_profile(root / "first")["ok"])


class LocalProxy(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"192.0.2.7")

    def do_CONNECT(self):
        self.server.connect_attempts += 1
        self.send_error(407, "Proxy Authentication Required")

    def log_message(self, *args):
        pass


class NetworkContractTest(unittest.TestCase):
    def test_real_connect_407_has_no_retry_and_no_secret_in_diagnostics(self):
        server = self.enterContext(http.server.ThreadingHTTPServer(("127.0.0.1", 0), LocalProxy))
        server.connect_attempts = 0
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.enterContext(patch.object(proxy_checker, "IP_URL", "http://ip.invalid"))
        self.enterContext(patch.object(proxy_checker, "PINTEREST_URL", "https://target.invalid"))
        marker = "s@cret23"
        proxy = utils.parse_proxy(f"http://test:{marker}@127.0.0.1:{server.server_port}")
        logger = Mock()
        result = proxy_checker.check_proxy(proxy, logger=logger)
        self.assertEqual(server.connect_attempts, 1)
        self.assertFalse(result["ok"])
        self.assertIn("407", result["error"])
        self.assertNotIn(marker, str(result) + str(logger.mock_calls))


class BridgeDeadlineTest(unittest.TestCase):
    def test_partial_handshake_or_stop_closes_connection(self):
        from engine import socks_bridge
        self.enterContext(patch.object(socks_bridge, "HANDSHAKE_TIMEOUT", 0.25))
        bridge = socks_bridge.LocalSocks5Bridge("127.0.0.1", 1, "test", "test", local_host="localhost")
        with bridge:
            self.assertEqual(bridge.local_host, "127.0.0.1")
            for stop in (False, True):
                with socket.create_connection((bridge.local_host, bridge.local_port), timeout=3) as conn:
                    conn.sendall(bytes([5, 1]))
                    if stop:
                        bridge.stop()
                    try:
                        self.assertEqual(conn.recv(2), b"")
                    except ConnectionResetError:
                        pass
        self.assertIsNone(bridge._thread)

    def test_established_connection_survives_handshake_budget(self):
        from engine import socks_bridge
        from tests.test_v21_socks_fingerprint import _EchoServer, _FakeUpstreamSocks5, _socks5_connect_via_bridge
        self.enterContext(patch.object(socks_bridge, "HANDSHAKE_TIMEOUT", 0.5))
        echo = _EchoServer()
        self.addCleanup(echo.close)
        upstream = _FakeUpstreamSocks5("test", "test")
        self.addCleanup(upstream.close)
        with socks_bridge.LocalSocks5Bridge("127.0.0.1", upstream.port, "test", "test") as bridge:
            with _socks5_connect_via_bridge(bridge.local_port, 1, "127.0.0.1", echo.port) as connection:
                time.sleep(0.6)
                connection.sendall(b"hello")
                self.assertEqual(connection.recv(5), b"hello")
