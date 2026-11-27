"""Undelete for FAT12/16/32, exFAT and NTFS volumes, folder rebuilding after a quick format,
and reading volumes whose main boot sector is damaged (drive shows as "RAW").

How deletion works, and why recovery is possible:
  FAT    : the first byte of the directory entry becomes 0xE5 and the file's FAT chain
           is zeroed. Name (minus 1st char of the 8.3 name), size, dates and start cluster
           survive, so we read the file back assuming it was stored contiguously.
  exFAT  : the "in use" bit of each directory entry is cleared. Name, size, dates, start
           cluster and the NoFatChain (contiguous) flag all survive intact.
  NTFS   : see ntfs.py - the MFT record is just flagged "not in use".
Quick format: only the FAT / root directory / bitmap are reset. Sub-folders still sit in
the data area, so we find them ("orphan folders") and rebuild the tree from there.
Data is only gone once something new is written over those clusters.
"""
import calendar
import os
import struct
import time

from carver import _fmt_bytes
from diag import log
from outputs import OutputFull, safe_name, set_times, unique, write_stream

SYSTEM_NAMES = {"system volume information", "$recycle.bin", "recycled", "recycler"}


# ------------------------------------------------------------------ boot sectors & partitions

def _fs_type(bs):
    if len(bs) < 512 or bs[510:512] != b"\x55\xaa":
        return None
    if bs[3:11] == b"EXFAT   ":
        return "exFAT"
    if bs[3:11] == b"NTFS    ":
        return "NTFS"
    bps = struct.unpack_from("<H", bs, 11)[0]
    spc = bs[13]
    if bps in (512, 1024, 2048, 4096) and spc and spc & (spc - 1) == 0 and bs[16] in (1, 2) \
            and struct.unpack_from("<H", bs, 14)[0] > 0:
        return "FAT"
    return None


def probe_volume(src, off, length=None):
    """Identify the filesystem at `off`. If the main boot sector is damaged, fall back to the
    backup copy (FAT32: sector 6, exFAT: sector 12, NTFS: last sector of the volume).
    Returns (fs, boot_sector_bytes, used_backup) or (None, None, False)."""
    bs = src.read(off, 512)
    fs = _fs_type(bs)
    if fs:
        return fs, bs, False
    for sec in (512, 4096):
        b = src.read(off + 6 * sec, 512)
        if _fs_type(b) == "FAT" and struct.unpack_from("<H", b, 22)[0] == 0:   # FAT32 only
            return "FAT", b, True
        b = src.read(off + 12 * sec, 512)
        if _fs_type(b) == "exFAT":
            return "exFAT", b, True
    if length:
        b = src.read(off + length - 512, 512)
        if _fs_type(b) == "NTFS":
            return "NTFS", b, True
    return None, None, False


def find_volumes(src):
    """Return [(byte_offset, fs_name, boot_bytes)] for every volume on a disk or image."""
    s0 = src.read(0, 512)
    if len(s0) < 512:
        return []
    fs, bs, _ = probe_volume(src, 0, src.size)
    is_mbr = s0[510:512] == b"\x55\xaa" and not _fs_type(s0)
    if fs and not is_mbr:
        return [(0, fs, bs)]
    vols = []
    if is_mbr:
        parts = [struct.unpack_from("<BBBBBBBBII", s0, 446 + 16 * i) for i in range(4)]
        if any(p[4] == 0xEE for p in parts):
            for off, length in _gpt_parts(src):
                vols.append(_volume_tuple(src, off, length))
        else:
            for p in parts:
                if p[4] and p[8] and p[4] not in (0x05, 0x0F, 0x85):
                    vols.append(_volume_tuple(src, p[8] * 512, p[9] * 512, f"type 0x{p[4]:02x}"))
    if not vols and fs:
        vols = [(0, fs, bs)]
    return vols


def _volume_tuple(src, off, length, label="unknown"):
    fs, bs, _ = probe_volume(src, off, length)
    return (off, fs or f"{label} (unsupported)", bs)


def _gpt_parts(src):
    hdr = src.read(512, 512)
    if hdr[:8] != b"EFI PART":
        return []
    lba, count, esize = struct.unpack_from("<QII", hdr, 72)
    table = src.read(lba * 512, min(count * esize, 1 << 20))
    out = []
    for i in range(min(count, len(table) // max(esize, 1))):
        e = table[i * esize:(i + 1) * esize]
        if len(e) < 48 or e[:16] == b"\0" * 16:
            continue
        first, last = struct.unpack_from("<QQ", e, 32)
        out.append((first * 512, (last - first + 1) * 512))
    return out


# ------------------------------------------------------------------ timestamps

def _dos_tuple(date, tm):
    if not date:
        return None
    y, mo, d = 1980 + (date >> 9), (date >> 5) & 15, date & 31
    h, mi, s = tm >> 11, (tm >> 5) & 63, (tm & 31) * 2
    if not (1 <= mo <= 12 and 1 <= d <= 31 and h < 24 and mi < 60 and s < 60):
        return None
    return (y, mo, d, h, mi, s, 0, 0, -1)


def dos_time(date, tm, extra=0.0):
    t = _dos_tuple(date, tm)
    if t is None:
        return None
    try:
        return time.mktime(t) + extra
    except (OverflowError, ValueError):
        return None


def exfat_time(ts, ms10=0, utc_off=0):
    t = _dos_tuple(ts >> 16, ts & 0xFFFF)
    if t is None:
        return None
    try:
        if utc_off & 0x80:
            o = utc_off & 0x7F
            o = o - 128 if o & 0x40 else o
            return calendar.timegm(t) - o * 900 + ms10 / 100
        return time.mktime(t) + ms10 / 100
    except (OverflowError, ValueError):
        return None


def _orphan_paths(dirs):
    """dirs: {cluster: [entry dicts with name/is_dir/first]} -> {cluster: path}."""
    parent, name = {}, {}
    for cl, entries in dirs.items():
        for e in entries:
            if e["is_dir"] and e["first"] in dirs and e["first"] != cl:
                parent[e["first"]], name[e["first"]] = cl, e["name"]
    paths = {}

    def path(cl, depth=0):
        if cl in paths:
            return paths[cl]
        if cl in parent and depth < 64:
            p = path(parent[cl], depth + 1) + "/" + name[cl]
        else:
            p = f"_lost_folders/Folder_{cl}"
        paths[cl] = p
        return p

    for cl in dirs:
        path(cl)
    return paths


def _merge(runs):
    out = []
    for o, n in runs:
        if out and o is not None and out[-1][0] is not None and out[-1][0] + out[-1][1] == o:
            out[-1] = (out[-1][0], out[-1][1] + n)
        else:
            out.append((o, n))
    return out


def _read_runs(src, runs):
    return b"".join(src.read(o, n) if o is not None else b"\0" * n for o, n in runs)


ERASED = "erased (data is all zeros - TRIM or wipe)"


def looks_erased(src, runs, size):
    """True if a deleted file's data now reads as zeros (SSD/VHD TRIM, or wiped).
    Checks the start and the middle of the file."""
    if not runs or size == 0:
        return False
    first = next(((o, n) for o, n in runs if o is not None), None)
    if first is None:
        return True
    o, n = first
    head = src.read(o, min(n, 4096))
    if head.count(0) != len(head):
        return False
    mid_run = runs[len(runs) // 2]
    if mid_run[0] is not None and mid_run[1] > 8192:
        mid = src.read(mid_run[0] + mid_run[1] // 2, 4096)
        return mid.count(0) == len(mid)
    return True


# ------------------------------------------------------------------ FAT12/16/32

class FatVolume:
    MAX_DIRS = 1_000_000

    def __init__(self, src, base, boot=None):
        self.src, self.base = src, base
        bs = boot or src.read(base, 512)
        (self.bps,) = struct.unpack_from("<H", bs, 11)
        self.spc = bs[13]
        reserved, = struct.unpack_from("<H", bs, 14)
        nfats = bs[16]
        root_entries, total16, = struct.unpack_from("<HH", bs, 17)
        fatsz16, = struct.unpack_from("<H", bs, 22)
        total32, fatsz32, = struct.unpack_from("<II", bs, 32)
        self.root_cluster, = struct.unpack_from("<I", bs, 44)
        fatsz = fatsz16 or fatsz32
        total = total16 or total32
        root_secs = (root_entries * 32 + self.bps - 1) // self.bps
        self.fat_off = base + reserved * self.bps
        self.root_off = base + (reserved + nfats * fatsz) * self.bps
        self.root_size = root_secs * self.bps
        self.data_off = self.root_off + self.root_size
        self.csize = self.spc * self.bps
        self.clusters = max(0, (total - (reserved + nfats * fatsz + root_secs)) // self.spc)
        self.size = total * self.bps
        self.kind = "FAT12" if self.clusters < 4085 else "FAT16" if self.clusters < 65525 else "FAT32"
        self.seen_dirs = set()
        self.user_root_entries = 0
        self.label = bs[71:82].decode("latin-1").strip() if self.kind == "FAT32" else bs[43:54].decode("latin-1").strip()

    def coff(self, c):
        return self.data_off + (c - 2) * self.csize

    def valid(self, c):
        return 2 <= c < self.clusters + 2

    def fat(self, c):
        if self.kind == "FAT32":
            return struct.unpack("<I", self.src.read(self.fat_off + c * 4, 4).ljust(4, b"\0"))[0] & 0x0FFFFFFF
        if self.kind == "FAT16":
            return struct.unpack("<H", self.src.read(self.fat_off + c * 2, 2).ljust(2, b"\0"))[0]
        v = struct.unpack("<H", self.src.read(self.fat_off + c * 3 // 2, 2).ljust(2, b"\0"))[0]
        return v >> 4 if c & 1 else v & 0xFFF

    def _eoc(self, v):
        return v >= {"FAT12": 0xFF8, "FAT16": 0xFFF8, "FAT32": 0x0FFFFFF8}[self.kind]

    def chain(self, c, limit=1 << 22):
        out, seen = [], set()
        while self.valid(c) and len(out) < limit and c not in seen:
            seen.add(c)
            out.append(c)
            n = self.fat(c)
            if self._eoc(n) or n < 2:
                break
            c = n
        return out

    def read_dir(self, cluster, deleted):
        if cluster == 0:                                  # FAT12/16 fixed root
            return self.src.read(self.root_off, self.root_size)
        if deleted:
            return self._read_contig_dir(cluster)
        return b"".join(self.src.read(self.coff(c), self.csize) for c in self.chain(cluster, 4096))

    def _read_contig_dir(self, cluster, max_clusters=64):
        out = b""
        for c in range(cluster, min(cluster + max_clusters, self.clusters + 2)):
            d = self.src.read(self.coff(c), self.csize)
            if c != cluster and (d[:11] == b".          " or not _looks_like_dir(d)):
                break
            out += d
            if 0 in d[::32]:
                break
        return out

    def parse_dir(self, data):
        lfn = []
        for i in range(0, len(data) - 31, 32):
            e = data[i:i + 32]
            if e[0] == 0x00:
                break
            attr = e[11]
            if attr == 0x0F:
                lfn.append(e)
                continue
            gone = e[0] == 0xE5
            name = self._name(e, lfn, gone)
            lfn = []
            if attr & 0x08 or name in (".", ".."):
                continue
            hi = struct.unpack_from("<H", e, 20)[0] if self.kind == "FAT32" else 0
            ct, cd, ad, mt, md = struct.unpack_from("<HHH", e, 14) + struct.unpack_from("<HH", e, 22)
            yield {"name": name, "is_dir": bool(attr & 0x10), "gone": gone,
                   "first": (hi << 16) | struct.unpack_from("<H", e, 26)[0],
                   "size": struct.unpack_from("<I", e, 28)[0],
                   "ctime": dos_time(cd, ct, e[13] / 100), "mtime": dos_time(md, mt),
                   "atime": dos_time(ad, 0)}

    def _entries(self, cl, deleted):
        try:
            return list(self.parse_dir(self.read_dir(cl, deleted)))
        except Exception as ex:                           # damaged folder: skip it, keep going
            log.warning("FAT: unreadable folder at cluster %s: %s", cl, ex)
            return []

    def walk(self, include_live=False):
        start = self.root_cluster if self.kind == "FAT32" else 0
        stack = [(start, "", False)]
        while stack and len(self.seen_dirs) < self.MAX_DIRS:
            cl, path, deleted = stack.pop()
            if cl in self.seen_dirs:
                continue
            self.seen_dirs.add(cl)
            for e in self._entries(cl, deleted):
                full = f"{path}/{e['name']}" if path else e["name"]
                if cl == start and not e["gone"] and e["name"].lower() not in SYSTEM_NAMES:
                    self.user_root_entries += 1
                if e["is_dir"]:
                    if self.valid(e["first"]):
                        stack.append((e["first"], full, e["gone"] or deleted))
                elif e["gone"] or deleted:
                    yield self._entry(full, e)
                elif include_live:
                    yield self._live_entry(full, e)

    def orphan_finder(self):
        return FatOrphanFinder(self)

    def scan_orphans(self, on_progress=None):
        finder = self.orphan_finder()
        step = 16 << 20
        end = self.coff(self.clusters + 2)
        for pos in range(self.data_off, end, step):
            finder.feed(pos, self.src.read(pos, min(step + 64, end - pos)))
            if on_progress:
                on_progress(min(pos + step, end) - self.data_off, end - self.data_off)
        yield from finder.entries()

    def _name(self, e, lfn, gone):
        if lfn:
            parts = []
            for le in reversed(lfn):
                raw = le[1:11] + le[14:26] + le[28:32]
                parts.append(raw.decode("utf-16-le", "replace"))
            n = "".join(parts).split("\x00")[0].replace("￿", "")
            if n:
                return n
        base = e[0:8].decode("latin-1").rstrip()
        ext = e[8:11].decode("latin-1").rstrip()
        if e[12] & 0x08:                                  # Windows "lowercase name" flag (no LFN)
            base = base.lower()
        if e[12] & 0x10:
            ext = ext.lower()
        if gone:
            base = "_" + base[1:]                         # 1st letter is lost when deleted
        return f"{base}.{ext}" if ext else base

    def _times(self, e):
        return {k: e.get(k) for k in ("ctime", "mtime", "atime")}

    def _entry(self, path, e, origin="deleted"):
        first, size = e["first"], e["size"]
        base = {"path": path, "size": size, "origin": origin, **self._times(e)}
        if size == 0:
            return {**base, "status": "empty", "runs": []}
        if not self.valid(first):
            return {**base, "status": "unrecoverable (no start cluster)", "runs": []}
        n = (size + self.csize - 1) // self.csize
        n_end = min(first + n, self.clusters + 2)
        reused = sum(1 for c in range(first, n_end) if self.fat(c) != 0)
        status = "good" if reused == 0 else f"partly overwritten ({reused}/{n} clusters reused)"
        runs = [(self.coff(first), size)]
        if looks_erased(self.src, runs, size):
            status = ERASED
        return {**base, "status": status, "runs": runs}

    def _live_entry(self, path, e):
        base = {"path": path, "size": e["size"], "origin": "live", **self._times(e)}
        if e["size"] == 0:
            return {**base, "status": "empty", "runs": []}
        ch = self.chain(e["first"])
        need = (e["size"] + self.csize - 1) // self.csize
        if len(ch) < need:                               # FAT damaged: assume contiguous
            return {**base, "status": "good (assumed contiguous)",
                    "runs": [(self.coff(e["first"]), e["size"])]}
        runs, left = [], e["size"]
        for c in ch[:need]:
            runs.append((self.coff(c), min(self.csize, left)))
            left -= self.csize
        return {**base, "status": "good", "runs": _merge(runs)}


class FatOrphanFinder:
    """Spots folder clusters ('.' + '..' entries) in raw data fed to it chunk by chunk."""
    MARKER = b".          "

    def __init__(self, vol):
        self.vol, self.found = vol, set()

    def feed(self, abs_off, data):
        v = self.vol
        i = data.find(self.MARKER)
        while i >= 0:
            p = abs_off + i
            if p >= v.data_off and (p - v.data_off) % v.csize == 0 and i + 43 <= len(data) \
                    and data[i + 11] & 0x10 and data[i + 32:i + 43] == b"..         ":
                c = (p - v.data_off) // v.csize + 2
                hi = struct.unpack_from("<H", data, i + 20)[0] if v.kind == "FAT32" else 0
                if v.valid(c) and c not in v.seen_dirs and \
                        ((hi << 16) | struct.unpack_from("<H", data, i + 26)[0]) == c:
                    self.found.add(c)
            i = data.find(self.MARKER, i + 1)

    def entries(self):
        v = self.vol
        dirs = {c: v._entries(c, True) for c in sorted(self.found)}
        paths = _orphan_paths(dirs)
        for cl, entries in dirs.items():
            for e in entries:
                if not e["is_dir"]:
                    yield v._entry(f"{paths[cl]}/{e['name']}", e,
                                   origin="formatted" if not e["gone"] else "formatted+deleted")


def _looks_like_dir(d):
    for i in range(0, min(len(d), 256), 32):
        if d[i] == 0:
            return i > 0
        if d[i + 11] & 0xC0:
            return False
    return True


# ------------------------------------------------------------------ exFAT

def _exfat_set_checksum(raw):
    chk = 0
    for i, b in enumerate(raw):
        if i in (2, 3):
            continue
        chk = (((chk << 15) | (chk >> 1)) + b) & 0xFFFF
    return chk


class ExFatVolume:
    MAX_DIRS = 1_000_000

    def __init__(self, src, base, boot=None):
        self.src, self.base = src, base
        bs = boot or src.read(base, 512)
        fat_off, fat_len, heap_off, self.clusters, self.root = struct.unpack_from("<IIIII", bs, 80)
        self.bps = 1 << bs[108]
        self.csize = self.bps << bs[109]
        self.fat_off = base + fat_off * self.bps
        self.heap = base + heap_off * self.bps
        self.size = struct.unpack_from("<Q", bs, 72)[0] * self.bps
        self.kind = "exFAT"
        self.label = ""
        self.seen_dirs = set()
        self.user_root_entries = 0

    def coff(self, c):
        return self.heap + (c - 2) * self.csize

    def valid(self, c):
        return 2 <= c < self.clusters + 2

    def fat(self, c):
        return struct.unpack("<I", self.src.read(self.fat_off + c * 4, 4).ljust(4, b"\0"))[0]

    def chain(self, c, limit=1 << 22):
        out, seen = [], set()
        while self.valid(c) and len(out) < limit and c not in seen:
            seen.add(c)
            out.append(c)
            c = self.fat(c)
            if c >= 0xFFFFFFF7 or c < 2:
                break
        return out

    def runs(self, first, length, contiguous):
        if length == 0 or not self.valid(first):
            return []
        if not contiguous:
            ch = self.chain(first)
            need = (length + self.csize - 1) // self.csize
            if len(ch) >= need:
                out, left = [], length
                for c in ch[:need]:
                    out.append((self.coff(c), min(self.csize, left)))
                    left -= self.csize
                return _merge(out)
        return [(self.coff(first), length)]

    def parse_dir(self, data):
        i = 0
        while i + 32 <= len(data):
            t = data[i]
            if t == 0x00:
                break
            if t & 0x7F == 0x03 and t & 0x80 and data[i + 1]:     # volume label
                self.label = data[i + 2:i + 2 + 2 * min(data[i + 1], 11)].decode("utf-16-le", "replace")
            if t & 0x7F != 0x05:
                i += 32
                continue
            count = data[i + 1]
            prim = data[i:i + 32]
            attrs = struct.unpack_from("<H", prim, 4)[0]
            cts, mts, ats = struct.unpack_from("<III", prim, 8)
            c10, m10, cof, mof, aof = prim[20], prim[21], prim[22], prim[23], prim[24]
            group = data[i + 32:i + 32 + count * 32]
            gone = not (t & 0x80)
            i += 32 * (count + 1)
            if len(group) < 64 or group[0] & 0x7F != 0x40:
                continue
            flags, namelen = group[1], group[3]
            vlen, = struct.unpack_from("<Q", group, 8)
            first, dlen = struct.unpack_from("<IQ", group, 20)
            name = b"".join(group[k + 2:k + 32] for k in range(32, len(group), 32)
                            if group[k] & 0x7F == 0x41).decode("utf-16-le", "replace")[:namelen]
            yield {"name": name, "is_dir": bool(attrs & 0x10), "gone": gone, "first": first,
                   "size": vlen or dlen, "dlen": dlen, "contig": bool(flags & 0x02),
                   "ctime": exfat_time(cts, c10, cof), "mtime": exfat_time(mts, m10, mof),
                   "atime": exfat_time(ats, 0, aof)}

    def _entries(self, data):
        try:
            return list(self.parse_dir(data))
        except Exception as ex:
            log.warning("exFAT: unreadable folder: %s", ex)
            return []

    def walk(self, include_live=False):
        stack = [(self.root, "", False, False, None)]
        while stack and len(self.seen_dirs) < self.MAX_DIRS:
            cl, path, deleted, contig, length = stack.pop()
            if cl in self.seen_dirs:
                continue
            self.seen_dirs.add(cl)
            if length is None:
                data = b"".join(self.src.read(self.coff(c), self.csize) for c in self.chain(cl, 65536))
            else:
                data = _read_runs(self.src, self.runs(cl, min(length, 64 << 20), contig))
            for e in self._entries(data):
                full = f"{path}/{e['name']}" if path else e["name"]
                if cl == self.root and not e["gone"] and e["name"].lower() not in SYSTEM_NAMES:
                    self.user_root_entries += 1
                if e["is_dir"]:
                    stack.append((e["first"], full, e["gone"] or deleted, e["contig"], e["dlen"]))
                elif e["gone"] or deleted:
                    yield self._entry(full, e)
                elif include_live:
                    yield self._entry(full, e, origin="live")

    def orphan_finder(self):
        return ExFatOrphanFinder(self)

    def scan_orphans(self, on_progress=None):
        finder = self.orphan_finder()
        step = 16 << 20
        end = self.coff(self.clusters + 2)
        for pos in range(self.heap, end, step):
            finder.feed(pos, self.src.read(pos, min(step, end - pos)))
            if on_progress:
                on_progress(min(pos + step, end) - self.heap, end - self.heap)
        yield from finder.entries()

    def _entry(self, path, e, origin="deleted"):
        size = e["size"]
        base = {"path": path, "size": size, "origin": origin,
                "ctime": e.get("ctime"), "mtime": e.get("mtime"), "atime": e.get("atime")}
        if size == 0:
            return {**base, "status": "empty", "runs": []}
        runs = self.runs(e["first"], size, e["contig"])
        if not runs:
            return {**base, "status": "unrecoverable (no start cluster)", "runs": []}
        status = "good" if e["contig"] or len(runs) > 1 or origin == "live" else "good (assumed contiguous)"
        if origin != "live" and looks_erased(self.src, runs, size):
            status = ERASED
        return {**base, "status": status, "runs": runs}


class ExFatOrphanFinder:
    """Spots exFAT folder clusters by their checksummed file entry sets."""

    def __init__(self, vol):
        self.vol, self.found = vol, set()

    def feed(self, abs_off, data):
        v = self.vol
        if abs_off + len(data) <= v.heap:
            return
        first = max(0, -(-(abs_off - v.heap) // v.csize))
        o = v.heap + first * v.csize - abs_off
        while o + 64 <= len(data):
            if data[o] in (0x85, 0x05):
                count = data[o + 1]
                c = (abs_off + o - v.heap) // v.csize + 2
                if 2 <= count <= 18 and data[o + 32] & 0x7F == 0x40 and v.valid(c) and c not in v.seen_dirs:
                    raw = bytearray(data[o:o + 32 * (count + 1)])
                    if len(raw) == 32 * (count + 1):
                        for j in range(0, len(raw), 32):
                            raw[j] |= 0x80
                        if _exfat_set_checksum(raw) == struct.unpack_from("<H", raw, 2)[0]:
                            self.found.add(c)
            o += v.csize

    def entries(self):
        v = self.vol
        dirs = {}
        for c in sorted(self.found):
            dd = b""
            for cc in range(c, min(c + 64, v.clusters + 2)):
                piece = v.src.read(v.coff(cc), v.csize)
                dd += piece
                if 0 in piece[::32]:
                    break
            dirs[c] = v._entries(dd)
        paths = _orphan_paths(dirs)
        for cl, entries in dirs.items():
            for e in entries:
                if not e["is_dir"]:
                    yield v._entry(f"{paths[cl]}/{e['name']}", e,
                                   origin="formatted" if not e["gone"] else "formatted+deleted")


# ------------------------------------------------------------------ writing

def open_volume(src, base, fs, boot=None):
    try:
        if fs == "FAT":
            return FatVolume(src, base, boot)
        if fs == "exFAT":
            return ExFatVolume(src, base, boot)
        if fs == "NTFS":
            from ntfs import NtfsVolume
            return NtfsVolume(src, base, boot)
    except (struct.error, ValueError, ZeroDivisionError) as ex:
        log.warning("cannot open %s volume at %s: %s", fs, base, ex)
    return None


def write_entry(src, entry, dest):
    """Write a recovered file from its byte runs (None offset = sparse zeros), then restore
    its original timestamps. Raises outputs.OutputFull when the output drive fills up."""
    def chunks():
        if "resident" in entry:
            yield entry["resident"]
            return
        for off, n in entry["runs"]:
            done = 0
            while done < n:
                k = min(8 << 20, n - done)
                piece = b"\0" * k if off is None else src.read(off + done, k)
                if not piece:
                    return
                yield piece
                done += len(piece)
    write_stream(dest, entry["size"], chunks())
    set_times(dest, entry.get("ctime"), entry.get("mtime"), entry.get("atime"))


def entry_dest(out_dir, entry):
    rel = [safe_name(p) for p in entry["path"].split("/")]
    origin = entry.get("origin", "deleted")
    if origin.startswith("formatted"):
        rel = ["_from_formatted"] + rel
    elif origin == "journal":
        rel = ["_from_journal"] + rel
    root = entry.get("root") or f"volume{entry['volume']}"
    return unique(os.path.join(out_dir, root, *rel))


# ------------------------------------------------------------------ session

class UndeleteSession:
    """Finds deleted files on every supported volume and (optionally) writes them.

    Orphan-folder search (after a format) reads the whole volume. It can run on its own
    (`orphans="scan"`) or piggy-back on the deep scan's single read pass
    (`orphans="defer"`, then call feed() with each chunk and finish() at the end).
    """

    def __init__(self, src, out_dir, list_only=False, verbose=True, on_entry=None, on_message=None,
                 select=None, include_live=False, volumes=None):
        self.src, self.out_dir, self.list_only = src, out_dir, list_only
        self.verbose, self.on_entry, self.select = verbose, on_entry, select
        self.say = on_message or print
        self.include_live, self.volumes = include_live, volumes
        self.results, self.pending = [], []

    def emit(self, idx, entry):
        entry.setdefault("volume", idx)
        self.results.append(entry)
        recoverable = (entry["runs"] or "resident" in entry) and entry["status"] != ERASED
        if self.on_entry:
            self.on_entry(entry)
        elif self.verbose:
            mark = "-" if not recoverable else ("list" if self.list_only else "+")
            print(f"  [{mark}] {_fmt_bytes(entry['size']):>10}  {entry['status']:<30} {entry['path']}")
        if not self.list_only and recoverable and (self.select is None or self.select(entry)):
            entry["out"] = entry_dest(self.out_dir, entry)
            write_entry(self.src, entry, entry["out"])

    def run(self, formatted="auto", orphans="scan", on_progress=None):
        vols = self.volumes if self.volumes is not None else find_volumes(self.src)
        if not vols:
            self.say("No supported filesystem found (formatted as something else, or damaged?). "
                     "Try 'Find lost partitions' or a deep scan.")
        for idx, (base, fs, boot) in enumerate(vols):
            vol = open_volume(self.src, base, fs, boot)
            if vol is None:
                self.say(f"Volume {idx} @ 0x{base:x}: {fs} - not readable; use a deep scan.")
                continue
            self.say(f"Volume {idx} @ 0x{base:x}: {vol.kind}, cluster {vol.csize} bytes"
                     + (f", label '{vol.label}'" if getattr(vol, "label", "") else ""))
            try:
                for entry in vol.walk(include_live=self.include_live):
                    self.emit(idx, entry)
                if hasattr(vol, "journal_entries"):
                    for entry in vol.journal_entries():
                        self.emit(idx, entry)
            except OutputFull:
                raise
            except Exception as ex:
                log.exception("walk failed on volume %s", idx)
                self.say(f"Volume {idx}: stopped reading folders early ({ex.__class__.__name__}); "
                         "a deep scan can still find files.")
            want = hasattr(vol, "orphan_finder") and (
                formatted is True or (formatted == "auto" and vol.user_root_entries == 0))
            if want and orphans == "scan":
                self.say("Root folder is empty - searching the whole volume for folders left behind by a format...")
                for entry in vol.scan_orphans(on_progress=on_progress):
                    self.emit(idx, entry)
            elif want and orphans == "defer":
                self.pending.append((idx, vol.orphan_finder()))
        return self.results

    def feed(self, abs_off, data):
        for _, finder in self.pending:
            finder.feed(abs_off, data)

    def finish(self):
        for idx, finder in self.pending:
            for entry in finder.entries():
                self.emit(idx, entry)
        self.pending = []
        return self.results


def undelete(src, out_dir, list_only=False, verbose=True, on_entry=None, on_message=None,
             formatted="auto", on_progress=None, select=None, include_live=False, volumes=None):
    """One-call form of UndeleteSession (orphan-folder search runs its own read pass)."""
    s = UndeleteSession(src, out_dir, list_only, verbose, on_entry, on_message, select,
                        include_live, volumes)
    return s.run(formatted=formatted, orphans="scan", on_progress=on_progress)
