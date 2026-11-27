"""Tests for: NTFS undelete, folder rebuild after format (FAT + exFAT), new carving formats,
partial-photo salvage, validation/dedupe, resume, and rescue cloning.

    python tests/test_features.py
"""
import hashlib
import io
import os
import shutil
import struct
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from device import Source                                   # noqa: E402
from carver import carve, MB                                # noqa: E402
from fat import undelete, _exfat_set_checksum               # noqa: E402
from postprocess import finalize                            # noqa: E402
from rescue import rescue_image                             # noqa: E402
import test_recovery as base                                # noqa: E402

RESULTS = []


def md5(b):
    return hashlib.md5(b).hexdigest()


def ok(label, cond, detail=""):
    RESULTS.append(cond)
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))


def tree_hashes(root):
    got = {}
    for d, _, names in os.walk(root):
        for n in names:
            if n.startswith(".") or n.endswith(".csv"):
                continue
            p = os.path.join(d, n)
            with open(p, "rb") as f:
                got[md5(f.read())] = os.path.relpath(p, root)
    return got


# ------------------------------------------------------------------ extra sample formats

def new_format_samples():
    from PIL import Image
    import random
    random.seed(7)
    img = Image.new("RGB", (200, 150))
    img.putdata([(random.randrange(256), (x * 3) % 256, 40) for x in range(200 * 150)])
    out = {}
    b = io.BytesIO()
    img.save(b, "TIFF", tiffinfo={271: "NIKON CORPORATION", 272: "D750"})
    out["DSC_0001.nef"] = b.getvalue()

    # MP3: ID3v2 tag + 40 MPEG1 Layer III 128 kbps 44.1 kHz frames (417 bytes each)
    tag = b"ID3\x03\x00\x00" + bytes([0, 0, 0, 20]) + b"TIT2" + b"\0\0\0\x0a\0\0" + b"\0" + b"my song!!"
    tag = tag[:10 + 20].ljust(30, b"\0")
    frame = b"\xff\xfb\x90\x00" + os.urandom(413)
    out["song.mp3"] = tag + frame * 40

    # MKV/WebM: EBML header (DocType webm) + Segment of known size
    doctype = b"\x42\x82\x84webm"
    ebml_body = b"\x42\x86\x81\x01" + doctype
    ebml = b"\x1a\x45\xdf\xa3" + bytes([0x80 | len(ebml_body)]) + ebml_body
    seg_body = os.urandom(20000)
    seg = b"\x18\x53\x80\x67" + b"\x01" + (len(seg_body)).to_bytes(7, "big") + seg_body
    out["clip.webm"] = ebml + seg

    # RAR5: signature + main header + end-of-archive header
    def rar_block(htype, flags=0, body=b""):
        hdr = bytes([htype, flags]) + body
        return b"\0\0\0\0" + bytes([len(hdr)]) + hdr
    out["backup.rar"] = b"Rar!\x1a\x07\x01\x00" + rar_block(1, 0, b"\x00") + os.urandom(0) + rar_block(5, 0, b"\x00")
    # pad RAR to be > min size by adding a service block with data area
    data = os.urandom(3000)
    svc = bytes([3, 2]) + bytes([0xB8, 0x17])           # type 3, flags=2 (has data), data size vint 3000
    svc_blk = b"\0\0\0\0" + bytes([len(svc)]) + svc + data
    out["backup.rar"] = b"Rar!\x1a\x07\x01\x00" + rar_block(1, 0, b"\x00") + svc_blk + rar_block(5, 0, b"\x00")

    # 7z: signature header pointing at a "next header" after packed data
    packed, nxt = os.urandom(5000), os.urandom(60)
    out["photos.7z"] = (b"7z\xbc\xaf\x27\x1c\x00\x04" + b"\0" * 4 +
                        struct.pack("<QQ", len(packed), len(nxt)) + b"\0" * 4 + packed + nxt)

    # OLE (old .doc): header + FAT sector + directory sector + 8 data sectors
    ss = 512
    hdr = bytearray(512)
    hdr[0:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    struct.pack_into("<HHH", hdr, 24, 0x3E, 3, 0xFFFE)
    struct.pack_into("<H", hdr, 30, 9)
    struct.pack_into("<I", hdr, 44, 1)                 # one FAT sector
    struct.pack_into("<I", hdr, 48, 1)                 # directory starts at sector 1
    struct.pack_into("<II", hdr, 68, 0xFFFFFFFE, 0)
    difat = [0] + [0xFFFFFFFF] * 108
    struct.pack_into("<109I", hdr, 76, *difat)
    fat = [0xFFFFFFFD, 0xFFFFFFFE] + list(range(3, 10)) + [0xFFFFFFFE] + [0xFFFFFFFF] * (128 - 10)
    dir_sec = bytearray(512)
    name = "WordDocument".encode("utf-16-le")
    dir_sec[0:len(name)] = name
    out["letter.doc"] = bytes(hdr) + struct.pack("<128I", *fat) + bytes(dir_sec) + os.urandom(8 * ss)
    return out


def build_raw_disk(files, size=8 << 20, cluster=4096):
    """Plain image with each file at its own cluster-aligned offset (no filesystem)."""
    img = bytearray(os.urandom(size))
    pos = 64 * 1024
    for data in files.values():
        img[pos:pos + len(data)] = data
        pos += (len(data) + cluster - 1) // cluster * cluster + cluster
        img[pos - cluster:pos] = os.urandom(cluster)
    return img


# ------------------------------------------------------------------ formatted FAT16

def build_formatted_fat16(files):
    """Write files (last two in a sub-folder) and then quick-format the volume."""
    img = base.build_fat16(files)                       # entries are deleted; folder alive
    # Undo the deletion of the sub-folder's files (so they're live files that a format orphaned)
    bs = img[:512]
    bps, spc, res, nfats, rootn = struct.unpack_from("<HBHBH", bs, 11)
    fatsz = struct.unpack_from("<H", bs, 22)[0]
    root_off = (res + nfats * fatsz) * bps
    data_off = root_off + rootn * 32
    for i in range(data_off, len(img) - 32, spc * bps):
        if img[i:i + 11] == b".          ":
            for j in range(i + 64, i + spc * bps, 32):
                if img[j] == 0xE5:
                    img[j] = ord("F") if img[j + 11] != 0x0F else 0x41
            break
    # quick format: blank both FATs and the root directory, keep the data area
    fat_off = res * bps
    img[fat_off:root_off] = b"\0" * (root_off - fat_off)
    for k in range(nfats):
        img[fat_off + k * fatsz * bps:fat_off + k * fatsz * bps + 4] = b"\xf8\xff\xff\xff"
    img[root_off:data_off] = b"\0" * (data_off - root_off)
    return img


# ------------------------------------------------------------------ formatted exFAT

def build_formatted_exfat(files, size=32 << 20):
    img = base.build_exfat({})                          # empty exFAT skeleton
    bps, csize = 512, 4096
    heap = 256 * bps

    def coff(c):
        return heap + (c - 2) * csize

    def entry_set(name, attrs, first, length):
        u = name.encode("utf-16-le")
        nn = -(-len(name) // 15)
        f = bytearray(32)
        f[0], f[1] = 0x85, 1 + nn
        struct.pack_into("<H", f, 4, attrs)
        st = bytearray(32)
        st[0], st[1], st[3] = 0xC0, 0x03, len(name)
        struct.pack_into("<Q", st, 8, length)
        struct.pack_into("<IQ", st, 20, first, length)
        raw = bytes(f) + bytes(st)
        for k in range(nn):
            e = bytearray(32)
            e[0] = 0xC1
            chunk = u[k * 30:(k + 1) * 30]
            e[2:2 + len(chunk)] = chunk
            raw += bytes(e)
        raw = bytearray(raw)
        struct.pack_into("<H", raw, 2, _exfat_set_checksum(raw))
        return bytes(raw)

    camera_cl, nxt, ents = 6, 10, b""
    for name, data in files.items():
        img[coff(nxt):coff(nxt) + len(data)] = data
        ents += entry_set(name, 0x20, nxt, len(data))
        nxt += -(-len(data) // csize) + 1
    img[coff(camera_cl):coff(camera_cl) + len(ents)] = ents
    # root (cluster 4) pointed at the folder - the quick format wipes it:
    img[coff(4):coff(4) + csize] = b"\0" * csize
    return img


# ------------------------------------------------------------------ NTFS

def _ntfs_record(flags, attrs, seq=1):
    rec = bytearray(1024)
    rec[0:4] = b"FILE"
    struct.pack_into("<HHQHHHH", rec, 4, 48, 3, 0, seq, 1, 56, flags)
    off = 56
    for a in attrs:
        rec[off:off + len(a)] = a
        off += len(a)
    rec[off:off + 4] = b"\xff\xff\xff\xff"
    struct.pack_into("<II", rec, 24, off + 8, 1024)
    usn = b"\x01\x00"
    rec[48:50] = usn
    for i in (1, 2):
        p = i * 512 - 2
        rec[48 + 2 * i:50 + 2 * i] = rec[p:p + 2]
        rec[p:p + 2] = usn
    return bytes(rec)


def _attr_filename(parent, name):
    u = name.encode("utf-16-le")
    val = struct.pack("<Q", parent | (1 << 48)) + b"\0" * 32 + b"\0" * 16 + b"\0" * 8
    val += bytes([len(name), 1]) + u
    a = bytearray(24) + val
    a += b"\0" * (-len(a) % 8)
    struct.pack_into("<IIBBHHH", a, 0, 0x30, len(a), 0, 0, 0, 0, 2)
    struct.pack_into("<IH", a, 16, len(val), 24)
    return bytes(a)


def _encode_runs(runs):
    out, prev = b"", 0
    for lcn, n in runs:
        ln = n.to_bytes((n.bit_length() + 7) // 8 or 1, "little")
        delta = lcn - prev
        nbytes = 1
        while not -(1 << (8 * nbytes - 1)) <= delta < (1 << (8 * nbytes - 1)):
            nbytes += 1
        ob = delta.to_bytes(nbytes, "little", signed=True)
        out += bytes([(len(ob) << 4) | len(ln)]) + ln + ob
        prev = lcn
    return out + b"\0"


def _attr_data_nonres(runs, real_size, csize):
    rl = _encode_runs(runs)
    a = bytearray(64) + rl
    a += b"\0" * (-len(a) % 8)
    clusters = sum(n for _, n in runs)
    struct.pack_into("<IIBBHHH", a, 0, 0x80, len(a), 1, 0, 0, 0, 3)
    struct.pack_into("<QQHH", a, 16, 0, clusters - 1, 64, 0)
    struct.pack_into("<QQQ", a, 40, clusters * csize, real_size, real_size)
    return bytes(a)


def _attr_data_res(data):
    a = bytearray(24) + data
    a += b"\0" * (-len(a) % 8)
    struct.pack_into("<IIBBHHH", a, 0, 0x80, len(a), 0, 0, 0, 0, 3)
    struct.pack_into("<IH", a, 16, len(data), 24)
    return bytes(a)


def build_ntfs(files, size=8 << 20):
    """files: {name: bytes}. First file is stored in 2 fragments, a tiny file is resident."""
    csize, mft_lcn, nrec = 4096, 4, 64
    img = bytearray(size)
    bs = bytearray(512)
    bs[0:3], bs[3:11] = b"\xebR\x90", b"NTFS    "
    struct.pack_into("<HB", bs, 11, 512, 8)
    struct.pack_into("<QQQ", bs, 40, size // 512, mft_lcn, 2)
    struct.pack_into("<b", bs, 64, -10)
    bs[510:512] = b"\x55\xaa"
    img[0:512] = bs
    recs = {}
    mft_clusters = nrec * 1024 // csize
    recs[0] = _ntfs_record(1, [_attr_filename(5, "$MFT"),
                               _attr_data_nonres([(mft_lcn, mft_clusters)], nrec * 1024, csize)])
    recs[5] = _ntfs_record(3, [_attr_filename(5, ".")])
    bitmap_lcn = mft_lcn + mft_clusters
    bm = bytearray(size // csize // 8)
    for c in range(bitmap_lcn + 1):
        bm[c // 8] |= 1 << (c % 8)
    img[bitmap_lcn * csize:bitmap_lcn * csize + len(bm)] = bm
    recs[6] = _ntfs_record(1, [_attr_filename(5, "$Bitmap"), _attr_data_nonres([(bitmap_lcn, 1)], len(bm), csize)])
    recs[30] = _ntfs_record(2, [_attr_filename(5, "Photos")])           # deleted folder
    lcn, rn = bitmap_lcn + 4, 31
    for i, (name, data) in enumerate(files.items()):
        n = -(-len(data) // csize)
        if i == 0 and n >= 2:                                           # fragmented: 2 extents
            a = n // 2
            runs = [(lcn, a), (lcn + a + 7, n - a)]
            img[lcn * csize:lcn * csize + a * csize] = data[:a * csize]
            o2 = (lcn + a + 7) * csize
            img[o2:o2 + len(data) - a * csize] = data[a * csize:]
            img[(lcn + a) * csize:(lcn + a + 7) * csize] = os.urandom(7 * csize)
            lcn += n + 8
        else:
            runs = [(lcn, n)]
            img[lcn * csize:lcn * csize + len(data)] = data
            lcn += n + 1
        parent = 30 if i % 2 else 5
        recs[rn] = _ntfs_record(0, [_attr_filename(parent, name), _attr_data_nonres(runs, len(data), csize)])
        rn += 1
    recs[rn] = _ntfs_record(0, [_attr_filename(5, "note.txt"), _attr_data_res(b"remember the milk\r\n")])
    for k, r in recs.items():
        o = mft_lcn * csize + k * 1024
        img[o:o + 1024] = r
    return img


# ------------------------------------------------------------------ tests

def main():
    files = base.sample_files()
    tmp = tempfile.mkdtemp(prefix="recovery_feat_")
    try:
        # --- 1. NTFS undelete (fragmented + resident + deleted folder)
        ntfs_files = dict(files)
        p = os.path.join(tmp, "ntfs.img")
        open(p, "wb").write(build_ntfs(ntfs_files))
        out = os.path.join(tmp, "ntfs_out")
        rows = undelete(Source(p), out, verbose=False)
        got = tree_hashes(out)
        want = {md5(v) for v in ntfs_files.values()} | {md5(b"remember the milk\r\n")}
        ok("NTFS undelete: all files byte-identical (incl. 2-fragment & resident)",
           want <= set(got), f"{len(want & set(got))}/{len(want)}")
        ok("NTFS undelete: deleted folder path kept",
           any(r["path"].startswith("Photos/") for r in rows), ", ".join(sorted(r["path"] for r in rows))[:120])
        ok("NTFS undelete: fragment count reported", any("2 fragments" in r["status"] for r in rows))

        # --- 2. Folder rebuild after quick format (FAT16)
        p = os.path.join(tmp, "fmt_fat.img")
        open(p, "wb").write(build_formatted_fat16(files))
        out = os.path.join(tmp, "fmt_fat_out")
        rows = undelete(Source(p), out, verbose=False)
        names = sorted(r["path"] for r in rows)
        sub = list(files)[-2:]
        got = tree_hashes(out)
        ok("FAT after format: sub-folder files recovered with names",
           all(any(n.endswith("/" + s) for n in names) for s in sub) and
           all(md5(files[s]) in got for s in sub), "; ".join(names))

        # --- 3. Folder rebuild after quick format (exFAT)
        cam = {"IMG_0001.jpg": files["Vacation Photo 2026.jpg"], "IMG_0002.png": files["screenshot.png"]}
        p = os.path.join(tmp, "fmt_exfat.img")
        open(p, "wb").write(build_formatted_exfat(cam))
        out = os.path.join(tmp, "fmt_exfat_out")
        rows = undelete(Source(p), out, verbose=False)
        got = tree_hashes(out)
        ok("exFAT after format: orphan folder found, names + data intact",
           all(md5(v) in got for v in cam.values()) and all(any(r["path"].endswith(k) for r in rows) for k in cam),
           "; ".join(r["path"] for r in rows))

        # --- 4. New carving formats
        nf = new_format_samples()
        p = os.path.join(tmp, "raw.img")
        open(p, "wb").write(build_raw_disk(nf))
        out = os.path.join(tmp, "raw_out")
        found = carve(Source(p), out, verbose=False)
        got = tree_hashes(out)
        exts = {r["ext"] for r in found}
        for name, data in nf.items():
            ext = name.rsplit(".", 1)[1]
            ok(f"carve {ext:5}: found, right type, byte-identical", md5(data) in got and ext in exts)

        # --- 5. Partial photo salvage (JPEG cut off by another file)
        jpg = files["Vacation Photo 2026.jpg"]
        cut = len(jpg) * 6 // 10 // 4096 * 4096
        disk = {"a": jpg[:cut], "b": files["screenshot.png"]}
        img = bytearray(4 << 20)
        img[65536:65536 + cut] = jpg[:cut]
        img[65536 + cut:65536 + cut + len(files["screenshot.png"])] = files["screenshot.png"]
        p = os.path.join(tmp, "partial.img")
        open(p, "wb").write(img)
        out = os.path.join(tmp, "partial_out")
        found = carve(Source(p), out, verbose=False)
        part = [r for r in found if r.get("partial")]
        ok("partial JPEG kept in _partial/ and the PNG after it still found",
           bool(part) and "_partial" in part[0]["path"] and any(r["ext"] == "png" for r in found))
        from PIL import Image, ImageFile
        ImageFile.LOAD_TRUNCATED_IMAGES = True
        try:
            Image.open(part[0]["path"]).load()
            opened = True
        except Exception:
            opened = False
        ok("partial JPEG opens in an image viewer", opened)

        # --- 6. Validation + dedupe + name restore (full scan on the deleted-FAT image)
        p = os.path.join(tmp, "fat.img")
        open(p, "wb").write(base.build_fat16(files))
        out = os.path.join(tmp, "full_out")
        src = Source(p)
        named = undelete(src, out, verbose=False)
        carved = carve(src, os.path.join(out, "carved"), verbose=False)
        # corrupt one named file to check it lands in _broken
        bad = next(r for r in named if r["path"].endswith(".png"))
        with open(bad["out"], "r+b") as f:
            f.seek(40)
            f.write(b"\0" * 2000)
        s = finalize(named, carved, out)
        ok("dedupe: identical deep-scan copies removed", s["duplicates"] == len(files) - 1, str(s))
        ok("validate: damaged file moved to _broken", "_broken" in bad["out"] and s["broken"] >= 1)
        ok("rename: deep copy of the damaged file got its original name",
           any(r.get("restored_name", "").endswith(".png") for r in carved))

        # --- 7. Resume an interrupted deep scan
        p = os.path.join(tmp, "big.img")
        open(p, "wb").write(bytes(build_raw_disk(nf, size=64 << 20)))
        out = os.path.join(tmp, "resume_out")
        calls = {"n": 0}

        def stop_after_one():
            calls["n"] += 1
            return calls["n"] > 1
        src = Source(p)
        first = carve(src, out, verbose=False, chunk_size=16 * MB, should_stop=stop_after_one)
        rest = carve(src, out, verbose=False, chunk_size=16 * MB, resume=True)
        full = carve(src, os.path.join(tmp, "noresume"), verbose=False, chunk_size=16 * MB)
        ok("resume: continued scan gives the same files as one full scan",
           sorted(r["offset"] for r in rest) == sorted(r["offset"] for r in full),
           f"first pass {len(first)}, after resume {len(rest)}, full {len(full)}")

        # --- 8. Rescue clone (with an injected bad region) + map resume
        p = os.path.join(tmp, "src.img")
        data = os.urandom(6 << 20)
        open(p, "wb").write(data)
        src = Source(p)
        real = src.read_strict
        bad_lo, bad_hi = (2 << 20) + 4096, (2 << 20) + 8192

        def flaky(off, n):
            if off < bad_hi and off + n > bad_lo:
                raise OSError("simulated bad sector")
            return real(off, n)
        src.read_strict = flaky
        dest = os.path.join(tmp, "clone.img")
        m = rescue_image(src, dest, retries=1)
        cloned = open(dest, "rb").read()
        good = cloned[:bad_lo] == data[:bad_lo] and cloned[bad_hi:] == data[bad_hi:]
        ok("rescue clone: all good sectors copied around a bad spot", good and m["bad_sectors"] == 8,
           f"bad sectors {m['bad_sectors']}")
        ok("rescue clone: map marks the damaged block", m["status"].count("x") == 1)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{sum(RESULTS)}/{len(RESULTS)} passed")
    sys.exit(0 if all(RESULTS) else 1)


if __name__ == "__main__":
    main()
