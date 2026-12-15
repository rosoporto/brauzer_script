"""One project-wide shared lease for normal use, exclusive for data transfer."""
import os
import time
from contextlib import contextmanager
from pathlib import Path


class TransferBusy(OSError):
    pass


@contextmanager
def project_lease(root: Path, *, exclusive=False):
    state = root / ".zwork"
    if state.is_symlink() or state.is_junction():
        raise TransferBusy("Недопустимый каталог служебного состояния")
    state.mkdir(exist_ok=True, parents=True)
    path = state / "transfer.lock"
    if path.is_symlink() or path.is_junction():
        raise TransferBusy("Недопустимый файл блокировки")
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        open_file = kernel.CreateFileW
        open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        open_file.restype = wintypes.HANDLE
        for attempt in range(4):
            handle = open_file(str(path), 0xC0000000, 0 if exclusive else 3, None, 4, 0x80, None)
            if handle != ctypes.c_void_p(-1).value or ctypes.get_last_error() != 32 or attempt == 3:
                break
            time.sleep(0.15)
        if handle == ctypes.c_void_p(-1).value:
            raise TransferBusy(f"Копия занята или недоступна (Windows {ctypes.get_last_error()}): {root}")
        def release():
            kernel.CloseHandle(wintypes.HANDLE(handle))
    else:
        import fcntl
        fh = path.open("a+b")
        try:
            fcntl.flock(fh, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise TransferBusy("Копия занята переносом или запуском") from exc
        release = fh.close
    try:
        if not exclusive and any((state / name).exists() for name in ("pending.json", "application.pending")):
            raise TransferBusy("Прерван перенос. Повторите перенос для восстановления.")
        yield
    finally:
        release()
