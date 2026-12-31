import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from engine.launcher import _download_filename, _save_download


class DownloadTest(unittest.TestCase):
    def test_unsafe_names(self):
        self.assertEqual(_download_filename(r'..\CON.txt'), '_CON.txt')
        self.assertEqual(_download_filename('../../a:b?.png'), 'a_b_.png')
        self.assertEqual(_download_filename('...'), 'download')

    def test_preserves_existing_and_removes_failed_partial(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            (folder / 'image.png').write_bytes(b'existing')
            download = Mock(suggested_filename='image.png')
            download.save_as.side_effect = lambda path: Path(path).write_bytes(b'new')
            _save_download(download, folder, logging.getLogger('test'))
            self.assertEqual((folder / 'image.png').read_bytes(), b'existing')
            self.assertEqual((folder / 'image (1).png').read_bytes(), b'new')
            def fail(path):
                Path(path).write_bytes(b'partial')
                raise OSError('synthetic')
            download.save_as.side_effect = fail
            _save_download(download, folder, logging.getLogger('test'))
            self.assertFalse((folder / 'image (2).png').exists())
            self.assertEqual((folder / 'image (1).png').read_bytes(), b'new')


if __name__ == '__main__':
    unittest.main()
