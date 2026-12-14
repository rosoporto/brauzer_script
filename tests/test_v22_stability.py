"""Стабилизационные тесты v2.2 по аудиту GPT-6.2 (только обоснованные пункты).

Покрытие: fail-closed отсутствующий proxy.json, scrub секретов в
трассировках, строгий SOCKS5 (метод/версия/таймауты/loopback),
валидация fingerprint, backup --verify и место на диске, классификация
закрытия контекста, --close-after >= 0, парсер @/IPv6.
Sync-гарды (source!=dest, lock открытого профиля) проверяются вручную
живым прогоном sync_work.ps1 — они не юнит-тестируются.
"""

from __future__ import annotations

import json
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import backup, fingerprint_manager, launcher, proxy_checker, utils  # noqa: E402
from engine.socks_bridge import LocalSocks5Bridge  # noqa: E402

SECRET = "s3cr3t-value"


def valid_fp_cfg():
    return {
        "navigator.userAgent": "UA-test",
        "navigator.platform": "Win32",
        "webGl:vendor": "Vendor",
        "webGl:renderer": "Renderer",
        "screen.width": 1920,
        "screen.height": 1080,
        "navigator.hardwareConcurrency": 8,
    }


class MissingProxyFailClosedTest(unittest.TestCase):
    def test_missing_proxy_json_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(utils.ConfigError):
                utils.load_proxy(Path(tmp))

    def test_explicit_empty_proxy_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            (profile / "proxy.json").write_text('{"raw": "", "server": ""}', encoding="utf-8")
            self.assertIsNone(utils.load_proxy(profile))


class ScrubSecretsTest(unittest.TestCase):
    def test_scrub_removes_literal_secret_everywhere(self):
        text = f"http://user:{SECRET}@host:8080 failed; dict={{'password': '{SECRET}'}}"
        out = utils.scrub_secrets(text, [SECRET])
        self.assertNotIn(SECRET, out)
        self.assertIn("***", out)

    def test_masked_traceback_and_log_exception(self):
        try:
            raise ValueError(f"boom socks5h://user:{SECRET}@127.0.0.1:1080 refused")
        except ValueError as exc:
            tb = utils.masked_traceback(exc, [SECRET])
            self.assertNotIn(SECRET, tb)
            logger = mock.Mock()
            utils.log_exception(logger, "Сбой", exc, [SECRET])
            joined = " ".join(str(c) for c in logger.error.call_args_list)
            self.assertNotIn(SECRET, joined)


class ParseAtAndIpv6Test(unittest.TestCase):
    def test_password_with_at_in_url_form(self):
        proxy = utils.parse_proxy("socks5://user:p@ss@[::1]:1080")
        self.assertEqual(proxy["username"], "user")
        self.assertEqual(proxy["password"], "p@ss")
        self.assertEqual(proxy["server"], "socks5://[::1]:1080")

    def test_ipv6_host_url_form(self):
        proxy = utils.parse_proxy("http://user:pw@[2001:db8::1]:8000")
        self.assertEqual(proxy["server"], "http://[2001:db8::1]:8000")


class _Echo:
    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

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
                data = conn.recv(4096)
                if not data:
                    break
                conn.sendall(data)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.sock.close()


def _read_exact(conn, n):
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


class _VariantUpstream:
    """Фейковый upstream с вариантами нарушений протокола."""

    def __init__(self, mode: str):
        self.mode = mode
        self.echo = _Echo()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        target = None
        try:
            head = _read_exact(conn, 2)
            _read_exact(conn, head[1])
            if self.mode == "silent":
                time.sleep(20)
                return
            if self.mode == "choice00":
                conn.sendall(b"\x05\x00")
                return
            conn.sendall(b"\x05\x02")
            auth = _read_exact(conn, 2)
            _read_exact(conn, auth[1])
            plen = _read_exact(conn, 1)[0]
            _read_exact(conn, plen)
            if self.mode == "authver05":
                conn.sendall(b"\x05\x00")  # неверная версия RFC1929
                return
            conn.sendall(b"\x01\x00")
            req = _read_exact(conn, 4)
            _read_exact(conn, 4)
            port = struct.unpack("!H", _read_exact(conn, 2))[0]
            target = socket.create_connection(("127.0.0.1", port), timeout=5)
            conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                target.sendall(data)
        except (OSError, ConnectionError):
            pass
        finally:
            conn.close()
            if target is not None:
                target.close()

    def close(self):
        self.sock.close()
        self.echo.close()


def _connect_via(bridge_port, echo_port):
    sock = socket.create_connection(("127.0.0.1", bridge_port), timeout=5)
    sock.settimeout(25)  # молчащий upstream: мост отвечает по таймауту 10с
    sock.sendall(b"\x05\x01\x00")
    assert sock.recv(2) == b"\x05\x00"
    sock.sendall(
        b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", echo_port)
    )
    return sock


class BridgeStrictnessTest(unittest.TestCase):
    def _run_mode(self, mode):
        upstream = _VariantUpstream(mode)
        bridge = LocalSocks5Bridge("127.0.0.1", upstream.port, "alice", "s3cret")
        bridge.start()
        try:
            sock = _connect_via(bridge.local_port, upstream.echo.port)
            try:
                reply = sock.recv(10)
                return reply
            finally:
                sock.close()
        finally:
            bridge.stop()
            upstream.close()

    def test_loopback_guard(self):
        with self.assertRaises(ValueError):
            LocalSocks5Bridge("127.0.0.1", 1080, "u", "p", local_host="0.0.0.0")

    def test_unoffered_no_auth_choice_rejected(self):
        self.assertNotEqual(self._run_mode("choice00")[:2], b"\x05\x00")

    def test_wrong_auth_version_rejected(self):
        self.assertNotEqual(self._run_mode("authver05")[:2], b"\x05\x00")

    def test_silent_upstream_times_out(self):
        started = time.monotonic()
        reply = self._run_mode("silent")
        elapsed = time.monotonic() - started
        self.assertNotEqual(reply[:2], b"\x05\x00")
        self.assertLess(elapsed, 20)  # _read_exact: 10с, а не бесконечность


class FingerprintValidationTest(unittest.TestCase):
    def _write(self, profile: Path, payload):
        (profile / "fingerprint.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_missing_essential_key_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            cfg = valid_fp_cfg()
            del cfg["webGl:renderer"]
            self._write(profile, {"schema_version": 1, "camoufox_config": cfg})
            with self.assertRaises(fingerprint_manager.FingerprintError):
                fingerprint_manager.load_profile_fingerprint(profile)

    def test_unsupported_schema_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            self._write(profile, {"schema_version": 99, "camoufox_config": valid_fp_cfg()})
            with self.assertRaises(fingerprint_manager.FingerprintError):
                fingerprint_manager.load_profile_fingerprint(profile)

    def test_valid_payload_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            self._write(profile, {"schema_version": 1, "camoufox_config": valid_fp_cfg()})
            self.assertEqual(
                fingerprint_manager.load_profile_fingerprint(profile), valid_fp_cfg()
            )

    def test_v2_missing_fp_is_loss_not_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            (profile / "config.json").write_text('{"version": 2}', encoding="utf-8")
            with self.assertRaises(fingerprint_manager.FingerprintError):
                fingerprint_manager.load_or_migrate_fingerprint(profile)
            self.assertFalse((profile / "fingerprint.json").exists())

    def test_v1_missing_fp_migrates(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            (profile / "config.json").write_text('{"version": 1}', encoding="utf-8")

            def fake_save(profile_dir, target_os="windows", window_size="1920x1080"):
                utils.atomic_write_json(
                    Path(profile_dir) / "fingerprint.json",
                    {"schema_version": 1, "camoufox_config": valid_fp_cfg()},
                )
                return valid_fp_cfg()

            with mock.patch.object(fingerprint_manager, "save_profile_fingerprint", fake_save):
                cfg = fingerprint_manager.load_or_migrate_fingerprint(profile)
            self.assertEqual(cfg, valid_fp_cfg())


class BackupVerifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.profile = self.root / "acc_v"
        data = self.profile / "browser_data"
        data.mkdir(parents=True)
        (self.profile / "proxy.json").write_text('{"raw": "", "server": ""}', encoding="utf-8")
        (self.profile / "config.json").write_text('{"version": 2}', encoding="utf-8")
        (self.profile / "fingerprint.json").write_text(
            json.dumps({"schema_version": 1, "camoufox_config": valid_fp_cfg()}), encoding="utf-8"
        )
        (self.profile / "todo.md").write_text("# todo\n", encoding="utf-8")
        storage_file = data / "storage" / "default" / "sub" / "data.txt"
        storage_file.parent.mkdir(parents=True)
        storage_file.write_text("storage-data", encoding="utf-8")
        conn = sqlite3.connect(str(data / "cookies.sqlite"))
        conn.execute("CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, name TEXT)")
        conn.commit()
        conn.close()
        self.backups = self.root / "backups"
        patcher = mock.patch.object(backup, "BACKUPS_DIR", self.backups)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_verify_ok_and_tampered_archive_fails(self):
        result = backup.create_backup([self.profile])
        check = backup.verify_backup(result.path)
        self.assertTrue(check["ok"], check["problems"])

        tampered = self.root / "tampered.zip"
        with zipfile.ZipFile(result.path) as src, zipfile.ZipFile(tampered, "w") as dst:
            for name in src.namelist():
                if name.endswith("fingerprint.json"):
                    continue
                dst.writestr(name, src.read(name))
        check2 = backup.verify_backup(tampered)
        self.assertFalse(check2["ok"])
        self.assertTrue(any("fingerprint" in p for p in check2["problems"]), check2["problems"])

    def test_verify_cli_exit_codes(self):
        result = backup.create_backup([self.profile])
        with mock.patch.object(utils, "setup_logging", return_value=mock.Mock()):
            self.assertEqual(backup.main(["--verify", str(result.path)]), 0)
            self.assertEqual(backup.main(["--verify", str(self.root / "nope.zip")]), 1)

    def test_disk_space_precheck_blocks_archive(self):
        tiny = SimpleNamespace(total=10**9, used=10**9, free=1)
        with mock.patch.object(backup.shutil, "disk_usage", return_value=tiny):
            with self.assertRaises(OSError):
                backup.create_backup([self.profile])
        self.assertEqual(list(self.backups.glob("*.zip")), [])


class LauncherHelpersTest(unittest.TestCase):
    def test_context_closed_classification(self):
        closed = RuntimeError("Page.wait_for_timeout: Target page, context or browser has been closed")
        driver = RuntimeError("Connection closed while reading from the driver")
        self.assertTrue(launcher._is_context_closed_error(closed))
        self.assertFalse(launcher._is_context_closed_error(driver))

    def test_negative_close_after_rejected(self):
        with self.assertRaises(SystemExit) as ctx:
            launcher.main(["someprofile", "--close-after", "-5"])
        self.assertEqual(ctx.exception.code, 2)


class PinterestTransientRetryTest(unittest.TestCase):
    """Транзиентный отказ upstream к pinterest.com:443 не должен давать FAIL,
    если выходной IP уже получен (кейс cheese: ConnectTimeout на HEAD)."""

    def _fake_session(self, head_effects):
        ip_resp = SimpleNamespace(
            status_code=200, text="203.0.113.7", raise_for_status=lambda: None
        )
        sess = mock.Mock()
        sess.get.return_value = ip_resp
        sess.head.side_effect = head_effects
        return sess

    _PROXY = {"server": "socks5://1.2.3.4:1080", "username": "u", "password": "p"}

    def test_retry_then_success(self):
        sess = self._fake_session(
            [ConnectionError("refused"), SimpleNamespace(status_code=308)]
        )
        with mock.patch("requests.Session", return_value=sess):
            result = proxy_checker.check_proxy(self._PROXY)
        self.assertTrue(result["ok"])
        self.assertTrue(result["pinterest_ok"])
        self.assertEqual(sess.head.call_count, 2)

    def test_all_attempts_fail_is_partial_not_fail(self):
        sess = self._fake_session([ConnectionError("connect timed out")] * 3)
        with mock.patch("requests.Session", return_value=sess):
            result = proxy_checker.check_proxy(self._PROXY)
        self.assertTrue(result["ok"])
        self.assertFalse(result["pinterest_ok"])
        self.assertIsNone(result["pinterest_status"])
        self.assertIsNone(result["error"])
        self.assertIn("после 3 попыток", result["warning"])
        self.assertIn("PARTIAL", proxy_checker.format_result(result))
        self.assertEqual(sess.head.call_count, 3)


if __name__ == "__main__":
    unittest.main()
