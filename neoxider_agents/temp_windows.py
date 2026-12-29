"""Delete by Windows file handle after checking the exact inventoried path and inode."""
from contextlib import contextmanager
import os


@contextmanager
def hold_file(path, expected, deleting=False):
    import ctypes as c
    from ctypes import wintypes as w
    import msvcrt
    from .temp_storage import _regular, _stamp

    kernel = c.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    create.restype = w.HANDLE
    final = kernel.GetFinalPathNameByHandleW
    final.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD]
    final.restype = w.DWORD
    mark = kernel.SetFileInformationByHandle
    mark.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
    mark.restype = w.BOOL
    close = kernel.CloseHandle
    close.argtypes = [w.HANDLE]
    close.restype = w.BOOL
    # DELETE | GENERIC_READ, share read only, OPEN_EXISTING, OPEN_REPARSE_POINT.
    handle = create(str(path), 0x80010000 if deleting else 0x80000000, 1, None, 3, 0x00200000, None)
    if handle == w.HANDLE(-1).value:
        raise c.WinError(c.get_last_error())
    fd = None
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        st = os.fstat(fd)
        buf = c.create_unicode_buffer(32768)
        size = final(handle, buf, len(buf), 0)
        if not size or size >= len(buf):
            raise c.WinError(c.get_last_error())
        actual = buf.value
        if actual.startswith("\\\\?\\"):
            actual = actual[4:]
        # Windows path stat and fstat may report creation vs change time as
        # ctime. Compare the full path stamp with lstat again, and the handle
        # by volume, file ID, size and mtime while replacements are denied.
        if (os.path.normcase(actual) != os.path.normcase(str(path)) or not st.st_ino
                or not _regular(st) or _stamp(st)[:4] != expected[:4]
                or _stamp(path.lstat()) != expected):
            raise ValueError("file or parent changed")
        yield fd
        if deleting:
            if _stamp(path.lstat()) != expected or not _regular(os.fstat(fd)):
                raise ValueError("file changed while verifying contents")
            disposition = w.BOOL(True)
            if not mark(handle, 4, c.byref(disposition), c.sizeof(disposition)):
                raise c.WinError(c.get_last_error())
    finally:
        if fd is None:
            close(handle)
        else:
            os.close(fd)


def remove_file(path, expected, digest):
    from .temp_storage import _check_fd
    with hold_file(path, expected, deleting=True) as fd:
        _check_fd(fd, digest)
