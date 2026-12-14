"""Тесты v2.1: SOCKS5 с авторизацией (мост) и переносимый fingerprint.json.

Живые проверки (реальный прокси из .env, браузер) здесь не выполняются —
мост тестируется против локального фейкового upstream с RFC 1929 авторизацией,
fingerprint — на реальном генераторе camoufox 0.5.9.
"""

from __future__ import annotations

import json
import socket
import struct
import sys
import threading
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import backup, create_profile, fingerprint_manager, launcher, proxy_checker, utils  # noqa: E402
from engine.socks_bridge import LocalSocks5Bridge  # noqa: E402


# --------------------------------------------------------------------------- #
# Парсер прокси
# --------------------------------------------------------------------------- #
class ParseSocks5AuthTest(unittest.TestCase):
    def test_colon_form(self):
        proxy = utils.parse_proxy("socks5://1.2.3.4:1080:alice:s3cret")
        self.assertEqual(proxy["server"], "socks5://1.2.3.4:1080")
        self.assertEqual(proxy["username"], "alice")
        self.assertEqual(proxy["password"], "s3cret")

    def test_url_form_with_colon_in_password(self):
        proxy = utils.parse_proxy("socks5://alice:p:a:ss@1.2.3.4:1080")
        self.assertEqual(proxy["server"], "socks5://1.2.3.4:1080")
        self.assertEqual(proxy["username"], "alice")
        self.assertEqual(proxy["password"], "p:a:ss")

    def test_no_auth_and_socks5h(self):
        self.assertEqual(
            utils.parse_proxy("socks5://1.2.3.4:1080"),
            {"server": "socks5://1.2.3.4:1080"},
        )
        proxy = utils.parse_proxy("socks5h://bob:pw@1.2.3.4:1080")
        self.assertEqual(proxy["username"], "bob")

    def test_http_unaffected_and_mask(self):
        proxy = utils.parse_proxy("http://1.2.3.4:8000:alice:s3cret")
        self.assertEqual(proxy["server"], "http://1.2.3.4:8000")
        masked = utils.mask_proxy(utils.parse_proxy("socks5://1.2.3.4:1080:alice:s3cret"))
        self.assertIn("alice:***@", masked)
        self.assertNotIn("s3cret", masked)


class ProxyCheckerSocksTest(unittest.TestCase):
    def test_socks5_becomes_socks5h_with_quoted_auth(self):
        proxies = proxy_checker._requests_proxies(
            {"server": "socks5://1.2.3.4:1080", "username": "u@x", "password": "p:ss"}
        )
        self.assertTrue(proxies["https"].startswith("socks5h://u%40x:p%3Ass@1.2.3.4:1080"))
        self.assertEqual(proxies["http"], proxies["https"])


# --------------------------------------------------------------------------- #
# Мост: фейковый upstream SOCKS5 с авторизацией + echo-сервер
# --------------------------------------------------------------------------- #
class _EchoServer:
    def __init__(self):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._echo, args=(conn,), daemon=True).start()

    @staticmethod
    def _echo(conn):
        try:
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                conn.sendall(data)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.sock.close()


class _FakeUpstreamSocks5:
    """Минимальный SOCKS5-сервер: требует RFC 1929 с заданной парой, CONNECT."""

    def __init__(self, username: str, password: str):
        self.username = username
        self.password = password
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    @staticmethod
    def _read_exact(conn, n):
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("closed")
            buf += chunk
        return buf

    def _handle(self, conn):
        target = None
        try:
            head = self._read_exact(conn, 2)
            self._read_exact(conn, head[1])
            conn.sendall(b"\x05\x02")
            auth = self._read_exact(conn, 2)
            user = self._read_exact(conn, auth[1]).decode()
            plen = self._read_exact(conn, 1)[0]
            passwd = self._read_exact(conn, plen).decode()
            if (user, passwd) != (self.username, self.password):
                conn.sendall(b"\x01\x01")
                return
            conn.sendall(b"\x01\x00")
            req = self._read_exact(conn, 4)
            atyp = req[3]
            if atyp == 0x01:
                host = socket.inet_ntoa(self._read_exact(conn, 4))
            elif atyp == 0x03:
                dlen = self._read_exact(conn, 1)[0]
                host = self._read_exact(conn, dlen).decode()
            else:
                conn.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            port = struct.unpack("!H", self._read_exact(conn, 2))[0]
            target = socket.create_connection((host, port), timeout=5)
            conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            self._pipe_both(conn, target)
        except (OSError, ConnectionError):
            pass
        finally:
            conn.close()
            if target is not None:
                target.close()

    @staticmethod
    def _pipe_both(a, b):
        def pump(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        threads = [
            threading.Thread(target=pump, args=(a, b), daemon=True),
            threading.Thread(target=pump, args=(b, a), daemon=True),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

    def close(self):
        self.sock.close()


def _socks5_connect_via_bridge(bridge_port: int, atyp: int, host: str, port: int) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", bridge_port), timeout=5)
    sock.sendall(b"\x05\x01\x00")
    assert sock.recv(2) == b"\x05\x00"
    if atyp == 0x01:
        addr = socket.inet_aton(host)
    else:
        raw = host.encode()
        addr = bytes([len(raw)]) + raw
    sock.sendall(b"\x05\x01\x00" + bytes([atyp]) + addr + struct.pack("!H", port))
    reply = sock.recv(10)
    assert reply[:2] == b"\x05\x00", reply
    return sock


class SocksBridgeTest(unittest.TestCase):
    def setUp(self):
        self.echo = _EchoServer()
        self.upstream = _FakeUpstreamSocks5("alice", "s3cret")
        self.bridge = LocalSocks5Bridge(
            "127.0.0.1", self.upstream.port, "alice", "s3cret"
        )
        self.bridge.start()

    def tearDown(self):
        self.bridge.stop()
        self.upstream.close()
        self.echo.close()

    def test_domain_atyp_proxied(self):
        sock = _socks5_connect_via_bridge(self.bridge.local_port, 0x03, "localhost", self.echo.port)
        try:
            sock.sendall(b"ping-domain")
            self.assertEqual(sock.recv(4096), b"ping-domain")
        finally:
            sock.close()

    def test_ipv4_atyp_proxied(self):
        sock = _socks5_connect_via_bridge(self.bridge.local_port, 0x01, "127.0.0.1", self.echo.port)
        try:
            sock.sendall(b"ping-ipv4")
            self.assertEqual(sock.recv(4096), b"ping-ipv4")
        finally:
            sock.close()

    def test_wrong_upstream_password_rejected(self):
        bad = LocalSocks5Bridge("127.0.0.1", self.upstream.port, "alice", "wrong")
        bad.start()
        try:
            sock = socket.create_connection(("127.0.0.1", bad.local_port), timeout=5)
            sock.sendall(b"\x05\x01\x00")
            self.assertEqual(sock.recv(2), b"\x05\x00")
            sock.sendall(b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", self.echo.port))
            reply = sock.recv(10)
            self.assertNotEqual(reply[:2], b"\x05\x00")
            sock.close()
        finally:
            bad.stop()

    def test_parallel_bridges_get_distinct_ports(self):
        other = LocalSocks5Bridge("127.0.0.1", self.upstream.port, "alice", "s3cret")
        other.start()
        try:
            self.assertNotEqual(other.local_port, self.bridge.local_port)
            self.assertGreater(other.local_port, 0)
        finally:
            other.stop()


# --------------------------------------------------------------------------- #
# Fingerprint
# --------------------------------------------------------------------------- #
class FingerprintTest(unittest.TestCase):
    def test_generate_pinned_geometry_and_no_geo_keys(self):
        from engine import portable

        portable.install_runtime()
        payload = fingerprint_manager.generate_portable_fingerprint("windows", (1366, 768))
        cfg = payload["camoufox_config"]
        self.assertEqual(payload["target_os"], "windows")
        self.assertEqual(cfg["screen.width"], 1366)
        self.assertEqual(cfg["screen.height"], 768)
        self.assertEqual(cfg["window.outerWidth"], 1366)
        self.assertEqual(cfg["window.outerHeight"], 768)
        self.assertIsInstance(cfg["navigator.hardwareConcurrency"], int)
        self.assertTrue(cfg["webGl:renderer"])
        self.assertTrue(cfg["fonts"])
        for key in cfg:
            self.assertFalse(
                key.startswith(("geolocation:", "locale:", "webrtc:")) or key == "timezone",
                key,
            )
        json.dumps(payload)  # сериализуемо в fingerprint.json

    def test_roundtrip_and_migration_and_corrupt_not_overwritten(self):
        with TemporaryDirectory() as tmp:
            profile = Path(tmp) / "acc_fp"
            profile.mkdir()
            utils.atomic_write_json(profile / "config.json", {"version": 1})
            fake_cfg = {
                "navigator.userAgent": "UA",
                "navigator.platform": "Win32",
                "webGl:vendor": "Vendor",
                "webGl:renderer": "Renderer",
                "screen.width": 1920,
                "screen.height": 1080,
                "navigator.hardwareConcurrency": 8,
            }

            def fake_save(profile_dir, target_os="windows", window_size="1920x1080"):
                utils.atomic_write_json(
                    Path(profile_dir) / "fingerprint.json",
                    {
                        "schema_version": 1,
                        "target_os": target_os,
                        "window_size": str(window_size),
                        "camoufox_config": fake_cfg,
                    },
                )
                return fake_cfg

            with mock.patch.object(fingerprint_manager, "save_profile_fingerprint", fake_save):
                cfg = fingerprint_manager.load_or_migrate_fingerprint(profile, "windows", "1920x1080")
            self.assertEqual(cfg, fake_cfg)
            self.assertTrue((profile / "fingerprint.json").exists())

            # Повреждённый файл: ошибка и файл байт-в-байт как был.
            broken = "{broken json,,,"
            (profile / "fingerprint.json").write_text(broken, encoding="utf-8")
            with self.assertRaises(fingerprint_manager.FingerprintError):
                fingerprint_manager.load_or_migrate_fingerprint(profile)
            self.assertEqual((profile / "fingerprint.json").read_text(encoding="utf-8"), broken)

            # Неверная структура — тоже контролируемая ошибка без перезаписи.
            (profile / "fingerprint.json").write_text('{"foo": 1}', encoding="utf-8")
            with self.assertRaises(fingerprint_manager.FingerprintError):
                fingerprint_manager.load_profile_fingerprint(profile)
            self.assertEqual(
                (profile / "fingerprint.json").read_text(encoding="utf-8"), '{"foo": 1}'
            )


# --------------------------------------------------------------------------- #
# create_profile + backup + launcher kwargs
# --------------------------------------------------------------------------- #
class CreateProfileV21Test(unittest.TestCase):
    def test_socks5_auth_profile_and_fingerprint_file(self):
        with TemporaryDirectory() as tmp:
            profiles = Path(tmp) / "profiles"
            profiles.mkdir()

            def fake_generate(profile_dir, config):
                utils.atomic_write_json(
                    Path(profile_dir) / "fingerprint.json",
                    {"schema_version": 1, "camoufox_config": {"navigator.userAgent": "UA"}},
                )
                return {"navigator.userAgent": "UA"}

            with mock.patch.object(utils, "PROFILES_DIR", profiles), \
                    mock.patch.object(create_profile, "_generate_profile_fingerprint", fake_generate):
                profile = create_profile.create_profile(
                    "acc_socks", "socks5://1.2.3.4:1080:alice:s3cret"
                )
            proxy_data = json.loads((profile / "proxy.json").read_text(encoding="utf-8"))
            self.assertEqual(proxy_data["raw"], "socks5://1.2.3.4:1080:alice:s3cret")
            self.assertEqual(proxy_data["server"], "socks5://1.2.3.4:1080")
            self.assertTrue((profile / "fingerprint.json").exists())


class BackupFingerprintTest(unittest.TestCase):
    def test_fingerprint_in_archive(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "acc_bk"
            (profile / "browser_data").mkdir(parents=True)
            (profile / "proxy.json").write_text('{"server": ""}', encoding="utf-8")
            (profile / "config.json").write_text('{"version": 1}', encoding="utf-8")
            (profile / "fingerprint.json").write_text('{"camoufox_config": {}}', encoding="utf-8")
            with mock.patch.object(backup, "BACKUPS_DIR", root / "backups"):
                result = backup.create_backup([profile])
            with zipfile.ZipFile(result.path) as zf:
                names = zf.namelist()
            self.assertIn("profiles/acc_bk/fingerprint.json", names)


class LauncherKwargsTest(unittest.TestCase):
    def test_socks_auth_detection_and_fp_config_passed(self):
        self.assertTrue(launcher._is_socks_auth(
            {"server": "socks5://1.2.3.4:1080", "username": "a", "password": "b"}
        ))
        self.assertFalse(launcher._is_socks_auth(
            {"server": "socks5://1.2.3.4:1080"}
        ))
        self.assertFalse(launcher._is_socks_auth(
            {"server": "http://1.2.3.4:8000", "username": "a", "password": "b"}
        ))
        config = {
            "humanize": True, "headless": False, "geoip": True,
            "os": "windows", "window": (1366, 768), "locale": "en-US",
        }
        fp = {"navigator.userAgent": "UA", "screen.width": 1366}
        kwargs = launcher._launch_kwargs(
            Path("profiles/x"), config, {"server": "socks5://127.0.0.1:9999"},
            None, True, fp_config=fp,
        )
        self.assertEqual(kwargs["config"], fp)
        self.assertIsNot(kwargs["config"], fp)  # копия, не оригинал
        self.assertTrue(kwargs["i_know_what_im_doing"])


if __name__ == "__main__":
    unittest.main()
