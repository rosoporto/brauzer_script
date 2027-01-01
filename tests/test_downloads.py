import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from engine import app_transaction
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

    def test_application_updates_neither_copy_nor_remove_downloads(self):
        with tempfile.TemporaryDirectory() as root:
            source, dest = Path(root) / 'source', Path(root) / 'dest'
            for base, content in ((source, b'source'), (dest, b'destination')):
                (base / 'download' / 'profile').mkdir(parents=True)
                (base / 'download' / 'profile' / 'file.py').write_bytes(content)
                (base / 'app.py').write_bytes(b'app')
            for mode in ('full', 'merge', 'mirror'):
                with self.subTest(mode=mode):
                    app_transaction.update(source, dest, mode)
                    self.assertEqual((dest / 'download/profile/file.py').read_bytes(), b'destination')
                    self.assertEqual((source / 'download/profile/file.py').read_bytes(), b'source')


if __name__ == '__main__':
    unittest.main()
