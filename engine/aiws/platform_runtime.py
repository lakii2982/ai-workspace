"""Primitives shared by the workspace service and its launcher."""
from contextlib import contextmanager
import hashlib
import ntpath
import os
from pathlib import Path, PureWindowsPath
import stat
from string import ascii_letters
import sys
import time


if os.name == 'nt':
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class Overlapped(ctypes.Structure):
        # The offset fields select the first byte of the lock file.
        _fields_ = [('Internal', ctypes.c_size_t), ('InternalHigh', ctypes.c_size_t),
                    ('Offset', wintypes.DWORD), ('OffsetHigh', wintypes.DWORD),
                    ('hEvent', wintypes.HANDLE)]

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    lock_range = kernel32.LockFileEx
    lock_range.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                           wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(Overlapped)]
    lock_range.restype = wintypes.BOOL
    unlock_range = kernel32.UnlockFileEx
    unlock_range.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                             wintypes.DWORD, ctypes.POINTER(Overlapped)]
    unlock_range.restype = wintypes.BOOL
    move_file = kernel32.MoveFileExW
    move_file.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    move_file.restype = wintypes.BOOL
    create_file = kernel32.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    GENERIC_READ = 0x80000000
    FILE_SHARE_READ = 0x0001
    FILE_SHARE_WRITE = 0x0002
    FILE_SHARE_DELETE = 0x0004
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x0080
    LOCKFILE_EXCLUSIVE_LOCK = 0x0002
    MOVEFILE_REPLACE_EXISTING = 0x0001
    MOVEFILE_WRITE_THROUGH = 0x0008
    IO_REPARSE_TAG_NAME_SURROGATE = 0x20000000
else:
    import fcntl

WINDOWS_REPLACE_RETRY = {5, 32, 33}  # access denied, sharing violation, lock violation


@contextmanager
def file_lock(path, *, exclusive=True):
    """Take a blocking shared or exclusive lock across processes."""
    with open(path, 'a+b') as stream:
        if os.name == 'nt':
            handle = msvcrt.get_osfhandle(stream.fileno())
            offset = Overlapped()
            flags = LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0
            if not lock_range(handle, flags, 0, 1, 0, ctypes.byref(offset)):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                yield stream
            finally:
                if not unlock_range(handle, 0, 1, 0, ctypes.byref(offset)):
                    raise ctypes.WinError(ctypes.get_last_error())
        else:
            fcntl.flock(stream, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield stream
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)


def replace_file(source, target):
    if os.name != 'nt':
        os.replace(source, target)
        return

    # Win32 readers may briefly deny delete sharing. Retry the atomic rename
    # for short-lived readers, keeping the old target intact on failure.
    deadline = time.monotonic() + 0.25
    flags = MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH
    while not move_file(os.fspath(source), os.fspath(target), flags):
        error = ctypes.get_last_error()
        if error not in WINDOWS_REPLACE_RETRY or time.monotonic() >= deadline:
            raise ctypes.WinError(error)
        time.sleep(0.01)


def replace_directory(source, target):
    """Move a directory to a fresh destination.

    Win32 MoveFileEx cannot use MOVEFILE_REPLACE_EXISTING (or write-through)
    when a directory is involved; callers verify the destination does not
    exist, so a plain rename is both atomic and safe on Windows.
    """
    if os.name != 'nt':
        os.replace(source, target)
        return
    for attempt in range(5):
        if move_file(os.fspath(source), os.fspath(target), 0):
            return
        error = ctypes.get_last_error()
        if error in (80, 183):  # ERROR_FILE_EXISTS / ERROR_ALREADY_EXISTS
            raise FileExistsError(error)
        if error not in WINDOWS_REPLACE_RETRY or attempt == 4:
            raise ctypes.WinError(error)
        time.sleep(0.02 * (2 ** attempt))


def move_file_no_replace(source, target):
    """Move one file without replacing an existing destination.

    Win32 provides an atomic no-replace rename. The portable fallback uses a
    hard link followed by unlink; callers can recognize an interrupted fallback
    because source and target then refer to the same inode.
    """
    if os.name == 'nt':
        if not move_file(os.fspath(source), os.fspath(target), MOVEFILE_WRITE_THROUGH):
            error = ctypes.get_last_error()
            if error in (80, 183):  # ERROR_FILE_EXISTS / ERROR_ALREADY_EXISTS
                raise FileExistsError(error)
            raise ctypes.WinError(error)
        return
    os.link(source, target, follow_symlinks=False)
    try:
        Path(source).unlink()
    except BaseException:
        Path(target).unlink(missing_ok=True)
        raise


@contextmanager
def open_shared_read(path):
    """Open a file for reading without denying a concurrent Windows replace.

    Plain ``open(..., 'rb')`` on Windows does not share delete access, so an
    atomic rename racing with a streaming reader (backup, migration) can fail
    with WinError 32. Every streamed read of a replaceable file should use
    this helper, mirroring ``read_shared_bytes`` for whole-file reads.
    """
    if os.name != 'nt':
        with Path(path).open('rb') as stream:
            yield stream
        return

    share = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
    handle = create_file(os.fspath(path), GENERIC_READ, share, None,
                         OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
    if handle == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        close_handle(handle)
        raise
    # The descriptor now owns the Windows handle.
    with os.fdopen(descriptor, 'rb') as stream:
        yield stream


def _read_file_bytes(path):
    """Platform read seam: tests patch this to simulate a concurrent replace.

    Split from ``read_shared_bytes`` so a single monkeypatch intercepts every
    caller even though modules import the public helper by name.
    """
    with open_shared_read(path) as stream:
        return stream.read()


def read_shared_bytes(path):
    """Read bytes without denying a concurrent atomic replace on Windows.

    A plain read opens the file without FILE_SHARE_DELETE on Windows, so a
    ``replace_file`` racing with it can fail with WinError 32.  Every read of a
    file that ``atomic()`` may rewrite should go through this helper.
    """
    return _read_file_bytes(path)


def read_utf8(path):
    """Read an atomically replaced file without denying a rename on Windows."""
    # Text mode used to translate universal newlines here; keep that behaviour
    # now that the bytes are decoded explicitly.
    return read_shared_bytes(path).decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')


def is_path_alias(path):
    """Detect symlinks and Windows name surrogates, including junctions."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return is_alias_stat(info)


def is_alias_stat(info):
    if stat.S_ISLNK(info.st_mode):
        return True
    return os.name == 'nt' and bool(info.st_reparse_tag & IO_REPARSE_TAG_NAME_SURROGATE)


def windows_reserved_name(component):
    """Detect Windows device names (CON, NUL, COM1...) on every platform."""
    if hasattr(ntpath, 'isreserved'):
        return ntpath.isreserved(component)
    return PureWindowsPath(component).is_reserved()


def _invalid_windows_component(component):
    return (component.endswith((' ', '.')) or windows_reserved_name(component)
            or any(char in '<>:"|?*' or ord(char) < 32 for char in component))


def invalid_windows_component(component):
    return os.name == 'nt' and _invalid_windows_component(component)


def resolve_path(path):
    """Resolve a path and remove incidental Windows extended-length prefixes."""
    resolved = path.resolve()
    if not isinstance(resolved, PureWindowsPath) or path.drive.startswith('\\\\?\\'):
        return resolved
    ordinary = comparison_path(resolved)
    # Keep the extended spelling for I/O past the Win32 mkdir limit.
    if ordinary is not resolved and len(str(ordinary).encode('utf-16-le', errors='surrogatepass')) > 248 * 2:
        return resolved
    return ordinary


def comparison_path(resolved):
    """Compare ordinary and extended drive/UNC paths without reinterpreting special names."""
    prefix = '\\\\?\\'
    if not isinstance(resolved, PureWindowsPath) or not resolved.drive.startswith(prefix) or not resolved.root:
        return resolved
    drive = resolved.drive[len(prefix):]
    components = resolved.parts[1:]
    if drive[:4].upper() == 'UNC\\':
        share = drive[4:]
        unc_parts = share.split('\\')
        if len(unc_parts) != 2 or not all(unc_parts):
            return resolved
        drive = '\\\\' + share
        components = (*unc_parts, *components)
    elif len(drive) != 2 or drive[0] not in ascii_letters or drive[1] != ':':
        return resolved

    if any(part in ('.', '..') or _invalid_windows_component(part) for part in components):
        return resolved
    ordinary = drive + str(resolved)[len(resolved.drive):]
    return type(resolved)(ordinary)


def directory_label(label):
    """Make a directory label for use after a generated project or job ID."""
    if os.name != 'nt':
        return label
    return ''.join('_' if char in '<>:"/\\|?*' or ord(char) < 32 else char
                   for char in label).rstrip(' .')


def workspace_release_key(workspace):
    canonical = os.path.normcase(resolve_path(Path(workspace)))
    return hashlib.sha256(os.fsencode(canonical)).hexdigest()


def configure_utf8_stdio():
    # On Windows, redirected Python streams default to the active code page.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')


def bind_child_process_lifetime():
    """On Windows, release a process tree when its supervising process exits."""
    if os.name != 'nt':
        return

    import win32api
    import win32job

    # Attach before spawning, so descendants start inside the job. The OS
    # closes this non-inheritable handle after the supervisor has exited.
    job = win32job.CreateJobObject(None, '')
    try:
        limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        limits['BasicLimitInformation']['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
        win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
    except Exception:
        job.Close()
        raise
    job.Detach()
