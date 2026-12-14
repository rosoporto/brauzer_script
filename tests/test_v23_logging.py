import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class RotationTest(unittest.TestCase):
    def test_parallel_windows_rotation_preserves_records(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            script = """
import sys, time
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from engine import utils
utils.LOGS_DIR = Path(sys.argv[2])
utils.LOG_FILE = utils.LOGS_DIR / 'launcher.log'
utils.LOG_MAX_BYTES = 1300
logger = utils.setup_logging(sys.argv[3])
for i in range(30):
    logger.info("marker-%s-%03d",sys.argv[3],i)
    time.sleep(0.01)
"""
            procs = [subprocess.Popen([sys.executable, "-B", "-c", script, str(root), directory, name],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) for name in ("A", "B")]
            for proc in procs:
                out, err = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, 0, err)
                self.assertEqual(err, b"")
            files = [Path(directory) / "launcher.log", *Path(directory).glob("launcher.log.[0-9]*")]
            self.assertGreater(len(files), 1)
            text = "".join(p.read_text(encoding="utf-8") for p in files)
            for name in ("A", "B"):
                for i in range(30):
                    self.assertEqual(text.count(f"marker-{name}-{i:03d}"), 1)
