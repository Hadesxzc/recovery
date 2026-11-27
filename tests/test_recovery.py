"""End-to-end test: build FAT16, exFAT and MBR disk images, write files, delete them the
way Windows does, then check that undelete and carve bring back byte-identical files.

    python tests/test_recovery.py
"""
import hashlib
import io
import os
import shutil
import struct
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from device import Source          # noqa: E402
from carver import carve           # noqa: E402
from fat import undelete           # noqa: E402


def sample_files():
    from PIL import Image
    import random
    random.seed(1)
    img = Image.new("RGB", (320, 240))
    img.putdata([(random.randrange(256), x % 256, 90) for x in range(320 * 240)])
    out = {}
    b = io.BytesIO(); img.save(b, "JPEG", quality=85); out["Vacation Photo 2026.jpg"] = b.getvalue()
    b = io.BytesIO(); img.save(b, "PNG"); out["screenshot.png"] = b.getvalue()
    b = io.BytesIO(); img.resize((80, 60)).save(b, "GIF"); out["anim.gif"] = b.getvalue()
    b = io.BytesIO(); img.resize((64, 48)).save(b, "BMP"); out["icon.bmp"] = b.getvalue()
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", "<w:document>" + "thesis text " * 4000 + "</w:document>")
    out["Thesis Final v3.docx"] = b.getvalue()
    out["report.pdf"] = (b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n" + os.urandom(9000)
                         + b"\ntrailer<<>>\nstartxref\n9\n%%EOF\n")
    return out


def _put(img, off, data):
    img[off:off + len(data)] = data


# ------------------------------------------------------------------ FAT16 builder

def _lfn_entries(name, short):
    csum = 0
    for ch in short:
        csum = (((csum & 1) << 7) + (csum >> 1) + ch) & 0xFF
    u = name.encode("utf-16-le") + b"\0\0"
    u += b"\xff" * (-len(u) % 26)
    parts = [u[i:i + 26] for i in range(0, len(u), 26)]
    ents = []
    for n, p in enumerate(parts, 1):
        e = bytearray(32)
        e[0] = n | (0x40 if n == len(parts) else 0)
        e[1:11], e[11], e[13] = p[0:10], 0x0F, csum
        e[14:26], e[28:32] = p[10:22], p[22:26]
        ents.append(bytes(e))
    return list(reversed(ents))


def _sfn(short, attr, cluster, size):
    e = bytearray(32)
    e[0:11], e[11] = short, attr
    struct.pack_into("<HI", e, 26, cluster, size)
    return bytes(e)


def build_fat16(files, size=16 << 20):
    bps, spc, res, nfats, rootn = 512, 4, 4, 2, 512
    total = size // bps
    fatsz = 33
    img = bytearray(size)
    bs = bytearray(512)
    bs[0:3], bs[3:11] = b"\xeb\x3c\x90", b"MSDOS5.0"
    struct.pack_into("<HBHBHHBH", bs, 11, bps, spc, res, nfats, rootn, total, 0xF8, fatsz)
    bs[54:62], bs[510:512] = b"FAT16   ", b"\x55\xaa"
    _put(img, 0, bs)
    fat_off = res * bps
    root_off = fat_off + nfats * fatsz * bps
    data_off = root_off + rootn * 32
    csize = spc * bps
    fat = [0xFFF8, 0xFFFF] + [0] * 9000
    root, sub, nxt = [], [], 2
    layout = {}

    def alloc(data):
        nonlocal nxt
        n = max(1, -(-len(data) // csize))
        first = nxt
        for c in range(first, first + n):
            fat[c] = c + 1 if c < first + n - 1 else 0xFFFF
        _put(img, data_off + (first - 2) * csize, data)
        nxt += n + 1                                   # leave a gap cluster
        return first

    names = list(files)
    in_sub = names[-2:]                                # last two go in a subfolder
    for i, name in enumerate(names):
        short = f"FILE{i:04d}".encode() + name.rsplit(".", 1)[1][:3].upper().ljust(3).encode()
        ents = _lfn_entries(name, short) + [_sfn(short, 0x20, alloc(files[name]), len(files[name]))]
        (sub if name in in_sub else root).extend(ents)
        layout[name] = ents
    subcl = alloc(b"\0" * csize)
    dot = [_sfn(b".          ", 0x10, subcl, 0), _sfn(b"..         ", 0x10, 0, 0)]
    _put(img, data_off + (subcl - 2) * csize, b"".join(dot + sub))
    root.extend(_lfn_entries("School Docs", b"SCHOOL~1   ") + [_sfn(b"SCHOOL~1   ", 0x10, subcl, 0)])
    _put(img, root_off, b"".join(root))

    def write_fat():
        raw = struct.pack(f"<{fatsz * 256}H", *(fat + [0] * (fatsz * 256 - len(fat)))[:fatsz * 256])
        for k in range(nfats):
            _put(img, fat_off + k * fatsz * bps, raw)
    write_fat()

    # --- delete everything like Windows: E5 the entries, zero the chains
    for region_off, ents in ((root_off, root), (data_off + (subcl - 2) * csize + 64, sub)):
        for k in range(len(ents)):
            o = region_off + k * 32
            if img[o + 11] == 0x10:
                continue                               # keep the folder itself alive
            img[o] = 0xE5
    for c in range(2, len(fat)):
        if c != subcl:
            fat[c] = 0
    write_fat()
    return img


# ------------------------------------------------------------------ exFAT builder

def build_exfat(files, size=32 << 20):
    bps, spc_shift = 512, 3                            # 4 KiB clusters
    csize = bps << spc_shift
    fat_off_s, fat_len_s, heap_s = 128, 64, 256
    clusters = (size // bps - heap_s) // (1 << spc_shift)
    img = bytearray(size)
    bs = bytearray(512)
    bs[0:3], bs[3:11] = b"\xeb\x76\x90", b"EXFAT   "
    struct.pack_into("<QQIIIII", bs, 64, 0, size // bps, fat_off_s, fat_len_s, heap_s, clusters, 4)
    bs[108], bs[109], bs[110] = 9, spc_shift, 1
    bs[510:512] = b"\x55\xaa"
    _put(img, 0, bs)
    heap = heap_s * bps
    fat_off = fat_off_s * bps
    _put(img, fat_off, struct.pack("<II", 0xFFFFFFF8, 0xFFFFFFFF))  # media descriptor entries
    _put(img, fat_off + 4 * 4, struct.pack("<I", 0xFFFFFFFF))   # root dir = cluster 4, 1 cluster
    nxt, dirents = 8, b""
    for name, data in files.items():
        n = -(-len(data) // csize)
        _put(img, heap + (nxt - 2) * csize, data)
        u = name.encode("utf-16-le")
        nnames = -(-len(name) // 15)
        f = bytearray(32); f[0], f[1] = 0x05, 1 + nnames; struct.pack_into("<H", f, 4, 0x20)
        st = bytearray(32); st[0], st[1], st[3] = 0x40, 0x03, len(name)
        struct.pack_into("<Q", st, 8, len(data)); struct.pack_into("<IQ", st, 20, nxt, len(data))
        ents = bytes(f) + bytes(st)
        for k in range(nnames):
            e = bytearray(32); e[0] = 0x41
            chunk = u[k * 30:(k + 1) * 30]
            e[2:2 + len(chunk)] = chunk
            ents += bytes(e)
        dirents += ents                                # 0x05/0x40/0x41 = deleted set
        nxt += n + 2
    _put(img, heap + (4 - 2) * csize, dirents)
    return img


def build_mbr_disk(volume, lba=2048):
    disk = bytearray(lba * 512) + volume
    struct.pack_into("<BBBBBBBBII", disk, 446, 0x80, 0, 0, 0, 0x0E, 0, 0, 0, lba, len(volume) // 512)
    disk[510:512] = b"\x55\xaa"
    return disk


# ------------------------------------------------------------------ checks

def md5(b): return hashlib.md5(b).hexdigest()


def check(label, recovered, files):
    want = {md5(v): k for k, v in files.items()}
    got = {}
    for root, _, names in os.walk(recovered):
        for n in names:
            if not n.endswith(".csv"):
                with open(os.path.join(root, n), "rb") as fh:
                    got[md5(fh.read())] = os.path.relpath(os.path.join(root, n), recovered)
    missing = [want[h] for h in want if h not in got]
    print(f"{'PASS' if not missing else 'FAIL'}  {label}: {len(want) - len(missing)}/{len(want)} byte-identical"
          + (f"  missing: {missing}" if missing else ""))
    return not missing


def main():
    files = sample_files()
    tmp = tempfile.mkdtemp(prefix="recovery_test_")
    ok = True
    try:
        images = {
            "fat16.img": build_fat16(files),
            "exfat.img": build_exfat(files),
        }
        images["disk_mbr.img"] = build_mbr_disk(images["fat16.img"])
        for name, data in images.items():
            path = os.path.join(tmp, name)
            with open(path, "wb") as fh:
                fh.write(data)
            for mode in ("undelete", "carve"):
                out = os.path.join(tmp, f"out_{name}_{mode}")
                src = Source(path)
                print(f"\n--- {mode} {name}")
                if mode == "undelete":
                    undelete(src, out)
                else:
                    carve(src, out)
                src.close()
                ok &= check(f"{mode:8} {name}", out, files)
                if mode == "undelete" and name == "fat16.img":
                    sub = os.path.join(out, "volume0", "School Docs")
                    print(f"      subfolder + long names preserved: {sorted(os.listdir(sub))}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nALL PASS" if ok else "\nSOME FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
