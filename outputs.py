"""Safe writing of recovered files.

- Never write to the drive (or the physical disk) being recovered from.
- Check free space before every file and stop cleanly when the output fills up.
- Handle Windows long paths (> 260 chars), reserved names (CON, NUL, ...) and bad characters.
- Put original timestamps back on recovered files.
"""
import errno
import os
import re
import shutil
import sys

RESERVE = 64 << 20                       # always leave this much free on the output drive
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
             *(f"LPT{i}" for i in range(1, 10))}


class OutputFull(Exception):
    """The output drive ran out of space."""


# ------------------------------------------------------------------ which disk is this on?

def _device_number(dev_path):
    """(device_type, disk_number) for \\\\.\\X: or \\\\.\\PhysicalDriveN, or None."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    h = k32.CreateFileW(dev_path, 0, 3, None, 3, 0, None)          # access 0: no admin needed
    if h in (None, wintypes.HANDLE(-1).value):
        return None
    try:
        buf = (ctypes.c_ulong * 3)()
        ret = wintypes.DWORD()
        ok = k32.DeviceIoControl(wintypes.HANDLE(h), 0x2D1080, None, 0, buf, ctypes.sizeof(buf),
                                 ctypes.byref(ret), None)        # IOCTL_STORAGE_GET_DEVICE_NUMBER
        return (buf[0], buf[1]) if ok else None
    finally:
        k32.CloseHandle(wintypes.HANDLE(h))


def disk_of(path):
    """Physical disk number that holds a file/folder path, a drive letter or a raw device."""
    if sys.platform != "win32":
        return None
    p = path
    if p.lower().startswith("\\\\.\\physicaldrive"):
        try:
            return int(p[len("\\\\.\\physicaldrive"):])
        except ValueError:
            return None
    if p.startswith("\\\\.\\"):
        p = p[4:]
    drive = os.path.splitdrive(os.path.abspath(p))[0]
    if len(drive) != 2:
        return None
    dn = _device_number("\\\\.\\" + drive.upper())
    return dn[1] if dn else None


def output_problem(source_path, out_dir):
    """Return a message if writing to out_dir could overwrite the source, else None."""
    src = source_path
    out_abs = os.path.abspath(out_dir)
    out_drive = os.path.splitdrive(out_abs)[0].upper()
    if src.startswith("\\\\.\\") and len(src) == 6 and src[4:6].upper() == out_drive:
        return (f"The output folder is on {out_drive}, the drive you are recovering from. "
                "Writing there could overwrite the deleted files - choose a folder on another drive.")
    if src.startswith("\\\\.\\"):
        s_disk, o_disk = disk_of(src), disk_of(out_abs)
        if s_disk is not None and s_disk == o_disk:
            return (f"The output folder is on the same physical disk (disk {s_disk}) as the source. "
                    "Writing there could overwrite the deleted files - use a different disk.")
    elif os.path.isfile(src):
        img = os.path.abspath(src)
        if os.path.commonpath([img, out_abs]) == img:
            return "The output folder can't be inside the image file."
    return None


# ------------------------------------------------------------------ names and paths

def safe_name(name, limit=180):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if not name:
        name = "_unnamed"
    stem, ext = os.path.splitext(name)
    if stem.upper() in _RESERVED:
        stem = "_" + stem
    if len(stem) + len(ext) > limit:
        stem = stem[:max(1, limit - len(ext))]
    return stem + ext


def long_path(p):
    """Windows: prefix with \\\\?\\ so paths longer than 260 characters work."""
    p = os.path.abspath(p)
    if sys.platform == "win32" and len(p) > 240 and not p.startswith("\\\\?\\"):
        return "\\\\?\\UNC\\" + p[2:] if p.startswith("\\\\") else "\\\\?\\" + p
    return p


def unique(path):
    base, ext = os.path.splitext(path)
    n, p = 1, path
    while os.path.exists(long_path(p)):
        p = f"{base} ({n}){ext}"
        n += 1
    return p


# ------------------------------------------------------------------ space

def free_space(folder):
    while folder and not os.path.exists(long_path(folder)):
        parent = os.path.dirname(folder)
        if parent == folder:
            break
        folder = parent
    try:
        return shutil.disk_usage(long_path(folder)).free
    except OSError:
        return None


def ensure_space(folder, need):
    free = free_space(folder)
    if free is not None and free < need + RESERVE:
        raise OutputFull(f"Not enough free space on the output drive: need {need >> 20} MB more "
                         f"(only {max(free - RESERVE, 0) >> 20} MB usable). Free some space or pick "
                         "another drive, then resume.")


def is_disk_full(err):
    return isinstance(err, OSError) and (err.errno == errno.ENOSPC or getattr(err, "winerror", 0) in (39, 112))


def open_for_write(path, size):
    """Create folders, check space, open (long-path safe). Raises OutputFull."""
    folder = os.path.dirname(os.path.abspath(path))
    ensure_space(folder, size)
    try:
        os.makedirs(long_path(folder), exist_ok=True)
        return open(long_path(path), "wb")
    except OSError as e:
        if is_disk_full(e):
            raise OutputFull("The output drive is full.") from e
        raise


def write_stream(path, size, chunks):
    """Write an iterable of byte chunks to path; converts disk-full errors to OutputFull."""
    f = open_for_write(path, size)
    try:
        for c in chunks:
            f.write(c)
    except OSError as e:
        f.close()
        try:
            os.remove(long_path(path))
        except OSError:
            pass
        if is_disk_full(e):
            raise OutputFull("The output drive is full.") from e
        raise
    f.close()


# ------------------------------------------------------------------ timestamps

def set_times(path, ctime=None, mtime=None, atime=None):
    """Apply original created / modified / accessed times (epoch seconds) when known."""
    if mtime is None and ctime is None:
        return
    lp = long_path(path)
    try:
        os.utime(lp, (atime or mtime or ctime, mtime or ctime))
    except (OSError, ValueError, OverflowError):
        pass
    if sys.platform == "win32" and ctime:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        h = k32.CreateFileW(lp, 0x100, 7, None, 3, 0x02000000, None)   # FILE_WRITE_ATTRIBUTES
        if h in (None, wintypes.HANDLE(-1).value):
            return
        try:
            ft = int((ctime + 11644473600) * 10_000_000)
            ftc = wintypes.FILETIME(ft & 0xFFFFFFFF, ft >> 32)
            k32.SetFileTime(wintypes.HANDLE(h), ctypes.byref(ftc), None, None)
        finally:
            k32.CloseHandle(wintypes.HANDLE(h))
