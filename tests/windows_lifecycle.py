"""Synthetic Windows acceptance for the launcher and the bundled Camoufox driver."""
import contextlib
import ctypes
import gc
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import create_profile, launcher, portable, utils


def descendants():
    # Select only descendants of this acceptance process.
    command = (
        f"$queue=@({os.getpid()}); while($queue.Count) {{ $parent=$queue[0]; "
        "$queue=@($queue | Select-Object -Skip 1); "
        'foreach($p in @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$parent")) { '
        "if($p.Name -ne 'powershell.exe'){ Write-Output ($p.ProcessId.ToString()+' '+$p.Name); "
        "$queue+=@($p.ProcessId) } } }"
    )
    output = subprocess.check_output(["powershell", "-NoProfile", "-NonInteractive", "-Command", command])
    return dict(line.split(maxsplit=1) for line in output.decode("ascii").splitlines() if line.strip())


def handle_count():
    count = ctypes.c_ulong()
    if not ctypes.windll.kernel32.GetProcessHandleCount(ctypes.c_void_p(-1), ctypes.byref(count)):
        raise ctypes.WinError()
    return count.value


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        portable.install_runtime()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="Тест запуска ")))
        self.enterContext(patch.object(utils, "PROFILES_DIR", self.root / "profiles"))
        self.profile = create_profile.create_profile("synthetic", "", config_overrides={"geoip": False, "headless": True})
        self.initial_children = descendants()
        self.log = self.enterContext(patch.object(utils, "setup_logging")).return_value
        self.enterContext(patch.object(launcher.proxy_checker, "check_proxy", return_value={
            "ok": True, "exit_ip": "127.0.0.1", "latency_ms": 0, "pinterest_status": 200,
        }))

    def launch(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return launcher.run(str(self.profile), "about:blank", close_after=4)

    def test_ten_failed_enters_then_start(self):
        from camoufox.sync_api import Camoufox
        def fail():
            with self.assertRaises(Exception) as failure:
                with Camoufox(from_options={"executable_path": str(self.root / "missing.exe"), "headless": True}):
                    pass
            self.assertIn("missing.exe", str(failure.exception))
        fail()  # Warm up imports and the Win32 event loop policy.
        gc.collect()
        initial = handle_count()
        children = descendants()
        for _ in range(10):
            fail()
        gc.collect()
        self.assertEqual(descendants(), children)
        self.assertLessEqual(handle_count(), initial + 2)
        self.assertEqual(self.launch(), 0)

    def test_geoip_failure_retries_once_and_releases_driver(self):
        from camoufox import sync_api
        from camoufox.exceptions import UnknownIPLocation
        config = self.profile / "config.json"
        data = utils.read_json_file(config, what="test")
        utils.atomic_write_json(config, {**data, "geoip": True})
        original = sync_api.NewBrowser
        modes = []

        def start(playwright, **kwargs):
            modes.append(kwargs.get("geoip"))
            if kwargs.get("geoip"):
                # Synchronize with the actual driver before the modeled lookup failure.
                _ = playwright.firefox.executable_path
                raise UnknownIPLocation("synthetic lookup failure")
            return original(playwright, **kwargs)

        with patch.object(sync_api, "NewBrowser", start):
            self.assertEqual(self.launch(), 0)
        self.assertEqual(modes, [True, False])
        self.assertEqual(descendants(), self.initial_children)
        self.assertFalse(launcher._is_geoip_error(PermissionError("D:/geoip-project/prefs.js")))

    def test_close_first_page_then_last(self):
        from playwright.sync_api import Page
        original_wait = Page.wait_for_timeout
        pages = []
        def wait(page, timeout):
            pages.append(page)
            if len(pages) == 1:
                page.context.new_page()
            page.close()
            return original_wait(page, timeout)
        with patch.object(Page, "wait_for_timeout", wait):
            self.assertEqual(self.launch(), 0)
        self.assertEqual(len(set(pages)), 2)
        self.assertEqual(descendants(), self.initial_children)

    def test_terminate_only_test_browser_then_reopen(self):
        from playwright.sync_api import Page
        original_wait = Page.wait_for_timeout
        stopped = []
        def terminate(page, timeout):
            if not stopped:
                # Partition the tree using the driver as the parent of the browser process.
                tree = descendants()
                node, = [pid for pid, name in tree.items() if name.lower() == "node.exe"]
                cmd = f"(Get-CimInstance Win32_Process -Filter \"ParentProcessId={int(node)} AND Name='camoufox.exe'\").ProcessId"
                pid = int(subprocess.check_output(["powershell", "-NoProfile", "-Command", cmd]).strip())
                self.assertIn(str(pid), tree)
                subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, check=True)
                stopped.append(pid)
            return original_wait(page, timeout)
        with patch.object(Page, "wait_for_timeout", terminate):
            code = self.launch()
        self.assertEqual(len(stopped), 1)
        self.assertIn(code, (0, 1))
        if code == 0:
            self.assertIn("причина неизвестна", self.log.info.call_args.args[-1])
        self.assertEqual(self.launch(), 0)
        self.assertEqual(descendants(), self.initial_children)


if __name__ == "__main__":
    unittest.main(verbosity=2)
