"""Windows acceptance: restore a signed-out synthetic profile using the bundled runtime."""
import contextlib
import http.server
import logging
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import backup, create_profile, fingerprint_manager, launcher, portable, utils


class LocalPage(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<title>Portable acceptance</title>")

    def log_message(self, *args):
        pass


class BrowserRestoreTest(unittest.TestCase):
    def open_profile(self, profile):
        from camoufox.sync_api import Camoufox
        config = launcher._load_config(profile, logging.getLogger("test"))
        fingerprint = fingerprint_manager.load_profile_fingerprint(profile)
        return Camoufox(**launcher._launch_kwargs(profile, config, None, portable.find_browser(), False, fingerprint))

    def test_persistent_cookie_and_storage(self):
        portable.install_runtime()
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="Тест восстановления ")))
        self.enterContext(patch.object(utils, "PROFILES_DIR", root / "profiles"))
        self.enterContext(patch.object(backup, "BACKUPS_DIR", root / "backups"))
        server = self.enterContext(http.server.ThreadingHTTPServer(("127.0.0.1", 0), LocalPage))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/"
        profile = create_profile.create_profile("пример #1", "", config_overrides={"geoip": False, "headless": True})
        fingerprint = (profile / "fingerprint.json").read_bytes()
        with self.open_profile(profile) as context:
            page = context.pages[0]
            page.goto(url)
            page.evaluate("document.cookie='portable_test=present; Max-Age=172800; Path=/'")
            page.evaluate("localStorage.setItem('portable_test','persisted')")
            second = context.new_page()
            page.close()
            second.goto(url)
            self.assertIn("portable_test=present", second.evaluate("document.cookie"))
        result = backup.create_backup([profile])
        self.assertFalse(result.stats.partial, result.stats)
        self.assertTrue(backup.verify_backup(result.path)["ok"])
        restored = root / "восстановлено"
        with zipfile.ZipFile(result.path) as archive:
            archive.extractall(restored)
        profile = restored / "profiles" / profile.name
        self.assertEqual((profile / "fingerprint.json").read_bytes(), fingerprint)
        with self.open_profile(profile) as context:
            page = context.pages[0]
            page.goto(url)
            self.assertIn("portable_test=present", page.evaluate("document.cookie"))
            self.assertEqual(page.evaluate("localStorage.getItem('portable_test')"), "persisted")


if __name__ == "__main__":
    unittest.main(verbosity=2)
