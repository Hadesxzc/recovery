"""Read-only access to disk images, volumes (\\\\.\\E:) and physical drives (\\\\.\\PhysicalDrive1).

Windows raw devices only accept reads whose offset and length are multiples of the
sector size, so every read goes through an aligned, cached block reader.
The source is always opened read-only: nothing here ever writes to it.
"""
import os
import sys

SECTOR = 512
BLOCK = 1 << 20  # 1 MiB cache block (multiple of any common sector size)


def _windows_device_length(path):
    """Return the byte length of a raw Windows device via IOCTL, or None."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    GENERIC_READ = 0x80000000
    SHARE_RW = 0x1 | 0x2
    OPEN_EXISTING = 3
    IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
    INVALID = wintypes.HANDLE(-1).value

    h = k32.CreateFileW(path, GENERIC_READ, SHARE_RW, None, OPEN_EXISTING, 0, None)
    if h == INVALID or h is None:
        return None
    try:
        length = ctypes.c_longlong(0)
        returned = wintypes.DWORD(0)
        ok = k32.DeviceIoControl(
            wintypes.HANDLE(h), IOCTL_DISK_GET_LENGTH_INFO, None, 0,
            ctypes.byref(length), ctypes.sizeof(length), ctypes.byref(returned), None,
        )
        return length.value if ok else None
    finally:
        k32.CloseHandle(wintypes.HANDLE(h))


def normalize_source(src):
    """Accept 'E:', 'E', '\\\\.\\E:', 'PhysicalDrive1' or a file path."""
    s = src.strip()
    if sys.platform == "win32":
        if len(s) in (1, 2) and s[0].isalpha() and (len(s) == 1 or s[1] == ":"):
            return "\\\\.\\" + s[0].upper() + ":"
        if s.lower().startswith("physicaldrive"):
            return "\\\\.\\" + s
    return s


def is_raw_device(path):
    return path.startswith("\\\\.\\") or path.startswith("/dev/")


class Source:
    """Random-access, read-only, sector-aligned reader with a small block cache."""

    def __init__(self, path):
        self.path = normalize_source(path)
        self.raw = is_raw_device(self.path)
        try:
            self.f = open(self.path, "rb", buffering=0)
        except PermissionError:
            raise SystemExit(
                f"Access denied opening {self.path}. Raw drive access needs an "
                "Administrator terminal (Windows) or sudo (Linux/macOS)."
            )
        self.size = self._detect_size()
        self._cache = {}
        self.bad_sectors = 0          # unreadable sectors seen so far (zero-filled)

    def read_small(self, offset, length=512):
        """Uncached read of a few sectors (for probing many far-apart spots quickly)."""
        start = offset // SECTOR * SECTOR
        n = (offset + length - start + SECTOR - 1) // SECTOR * SECTOR
        try:
            self.f.seek(start)
            data = self.f.read(n)
        except OSError:
            self.bad_sectors += 1
            return b""
        return data[offset - start:offset - start + length]

    def read_strict(self, offset, length):
        """Uncached aligned read that raises OSError on a bad sector (used by rescue cloning)."""
        self.f.seek(offset)
        return self.f.read(length)

    def _detect_size(self):
        if not self.raw:
            return os.path.getsize(self.path)
        n = _windows_device_length(self.path)
        if n:
            return n
        try:  # Linux/macOS block devices support seeking to the end
            return self.f.seek(0, os.SEEK_END)
        except OSError:
            return None

    def _block(self, index):
        b = self._cache.get(index)
        if b is None:
            if len(self._cache) > 64:
                self._cache.clear()
            self.f.seek(index * BLOCK)
            want = BLOCK
            if self.size is not None:
                want = max(0, min(BLOCK, self.size - index * BLOCK))
                want = (want + SECTOR - 1) // SECTOR * SECTOR  # keep aligned
            try:
                b = self.f.read(want) if want else b""
            except OSError:
                b = self._read_salvage(index * BLOCK, want)
            self._cache[index] = b
        return b

    def _read_salvage(self, offset, length):
        """A bad sector fails the whole read; retry sector-by-sector, zero-filling bad ones."""
        out = bytearray()
        for pos in range(offset, offset + length, SECTOR):
            try:
                self.f.seek(pos)
                out += self.f.read(SECTOR) or b""
            except OSError:
                out += b"\0" * SECTOR
                self.bad_sectors += 1
        return bytes(out)

    def read(self, offset, length):
        if offset < 0 or length <= 0:
            return b""
        if self.size is not None:
            length = min(length, self.size - offset)
            if length <= 0:
                return b""
        out = bytearray()
        pos, end = offset, offset + length
        while pos < end:
            bi = pos // BLOCK
            blk = self._block(bi)
            if not blk:
                break
            start = pos - bi * BLOCK
            if start >= len(blk):
                break
            piece = blk[start:start + (end - pos)]
            out += piece
            pos += len(piece)
        return bytes(out)

    def close(self):
        self.f.close()
