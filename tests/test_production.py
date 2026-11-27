"""Tests for the production features: original dates, NTFS attribute lists + USN journal,
lost-partition / backup-boot-sector recovery, output safety, parser time limits,
split-photo rejoining, video index repair and the one-pass full scan.

    python tests/test_production.py
"""
import hashlib
import io
import os
import shutil
import struct
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import carver                                                   # noqa: E402
import outputs                                                  # noqa: E402
from device import Source                                       # noqa: E402
from fat import UndeleteSession, dos_time, find_volumes, undelete  # noqa: E402
from partitions import scan_partitions                          # noqa: E402
import test_recovery as base                                    # noqa: E402
import test_features as feat                                    # noqa: E402

RESULTS = []


def ok(label, cond, detail=""):
    RESULTS.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  ({detail})" if detail else ""))


def md5(b):
    return hashlib.md5(b).hexdigest()


def fmd5(p):
    with open(p, "rb") as f:
        return md5(f.read())


def write(path, data):
    with open(path, "wb") as f:
        f.write(data)
    return path


# ------------------------------------------------------------------ photo-like test images

def photo(w=480, h=360, seed=3, rst=False, quality=90):
    import numpy as np
    from PIL import Image
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:h, 0:w]
    r = 128 + 80 * np.sin(x / 37.0) + 30 * np.cos(y / 23.0)
    g = 120 + 70 * np.cos((x + y) / 51.0)
    b = 100 + 60 * np.sin(y / 17.0 + x / 90.0)
    img = np.stack([r, g, b], -1) + rng.normal(0, 6, (h, w, 3))
    im = Image.fromarray(np.clip(img, 0, 255).astype("uint8"))
    buf = io.BytesIO()
    kw = {"restart_marker_rows": 1} if rst else {}
    im.save(buf, "JPEG", quality=quality, **kw)
    return buf.getvalue()


# ------------------------------------------------------------------ 1. dates

def test_dates(tmp):
    files = base.sample_files()
    img = base.build_fat16(files)
    stamp_date = ((2024 - 1980) << 9) | (6 << 5) | 15          # 2024-06-15
    stamp_time = (14 << 11) | (30 << 5) | (20 // 2)             # 14:30:20
    for i in range(0, len(img) - 32, 32):                       # patch every deleted 8.3 entry
        if img[i] == 0xE5 and img[i + 11] not in (0x0F, 0x10) and img[i + 1:i + 5] == b"ILE0":
            struct.pack_into("<HH", img, i + 22, stamp_time, stamp_date)
            struct.pack_into("<HH", img, i + 14, stamp_time, stamp_date)
    p = write(os.path.join(tmp, "dates.img"), img)
    out = os.path.join(tmp, "dates_out")
    rows = undelete(Source(p), out, verbose=False)
    want = dos_time(stamp_date, stamp_time)
    got = [os.path.getmtime(r["out"]) for r in rows if r.get("out")]
    ok("FAT: original modified date restored on recovered files",
       got and all(abs(g - want) < 2 for g in got), time.ctime(want))
    if sys.platform == "win32":
        ok("FAT: original created date restored (Windows)",
           all(abs(os.path.getctime(r["out"]) - want) < 2 for r in rows if r.get("out")))


# ------------------------------------------------------------------ 2. NTFS extras

def _si_attr(ctime, mtime):
    ft = lambda t: int((t + 11644473600) * 10_000_000)
    val = struct.pack("<QQQQ", ft(ctime), ft(mtime), ft(mtime), ft(mtime)) + b"\0" * 16
    a = bytearray(24) + val
    struct.pack_into("<IIBBHHH", a, 0, 0x10, len(a), 0, 0, 0, 0, 0)
    struct.pack_into("<IH", a, 16, len(val), 24)
    return bytes(a)


def _attr_data_nonres_frag(runs, start_vcn, real_size, csize, name=""):
    rl = feat._encode_runs(runs)
    nm = name.encode("utf-16-le")
    a = bytearray(64) + nm + b"\0" * (-len(nm) % 8) + rl
    a += b"\0" * (-len(a) % 8)
    clusters = sum(n for _, n in runs)
    struct.pack_into("<IIBBHHH", a, 0, 0x80, len(a), 1, len(name), 64, 0, 3)
    rl_off = 64 + len(nm) + (-len(nm) % 8)
    struct.pack_into("<QQHH", a, 16, start_vcn, start_vcn + clusters - 1, rl_off, 0)
    struct.pack_into("<QQQ", a, 40, clusters * csize, real_size, real_size)
    return bytes(a)


def _ext_record(base_ref, attrs):
    rec = bytearray(feat._ntfs_record(0, attrs))
    # undo fixup temporarily to set base reference, then redo
    usn = rec[48:50]
    for i in (1, 2):
        p = i * 512 - 2
        rec[p:p + 2] = rec[48 + 2 * i:50 + 2 * i]
    struct.pack_into("<Q", rec, 32, base_ref | (1 << 48))
    for i in (1, 2):
        p = i * 512 - 2
        rec[48 + 2 * i:50 + 2 * i] = rec[p:p + 2]
        rec[p:p + 2] = usn
    return bytes(rec)


def _usn_record(rec_no, seq, parent, name, when, reason=0x80000200):
    nm = name.encode("utf-16-le")
    ln = (60 + len(nm) + 7) // 8 * 8
    r = bytearray(ln)
    ft = int((when + 11644473600) * 10_000_000)
    struct.pack_into("<IHHQQqqIIII", r, 0, ln, 2, 0, rec_no | (seq << 48), parent | (1 << 48),
                     1000, ft, reason, 0, 0, 0x20)
    struct.pack_into("<HH", r, 56, len(nm), 60)
    r[60:60 + len(nm)] = nm
    return bytes(r)


def build_ntfs_extras(big, size=16 << 20):
    """Deleted file with SI timestamps + an attribute-list file split over two extension
    records + a USN journal naming a deleted file whose record was reused."""
    csize, mft_lcn, nrec = 4096, 4, 64
    img = bytearray(feat.build_ntfs({}, size=size))
    recs = {}
    when = 1700000000.0
    # (a) file with $STANDARD_INFORMATION dates, record 40, deleted
    data_a = os.urandom(10000)
    lcn = 100
    img[lcn * csize:lcn * csize + len(data_a)] = data_a
    recs[40] = feat._ntfs_record(0, [_si_attr(when - 86400, when), feat._attr_filename(5, "dated.bin"),
                                     feat._attr_data_nonres([(lcn, 3)], len(data_a), csize)])
    # (b) attribute-list file, record 41 (base, deleted) + extension records 42, 43
    n1, n2 = 4, 5
    data_b = os.urandom((n1 + n2) * csize - 1234)
    l1, l2 = 120, 200
    img[l1 * csize:(l1 + n1) * csize] = data_b[:n1 * csize]
    img[l2 * csize:l2 * csize + len(data_b) - n1 * csize] = data_b[n1 * csize:]
    al = bytearray(32)
    struct.pack_into("<IH", al, 0, 0x80, 32)
    attr_list = bytearray(24) + al
    struct.pack_into("<IIBBHHH", attr_list, 0, 0x20, len(attr_list), 0, 0, 0, 0, 4)
    struct.pack_into("<IH", attr_list, 16, len(al), 24)
    recs[41] = feat._ntfs_record(0, [feat._attr_filename(5, "huge_video.mp4"), bytes(attr_list)])
    recs[42] = _ext_record(41, [_attr_data_nonres_frag([(l1, n1)], 0, len(data_b), csize)])
    recs[43] = _ext_record(41, [_attr_data_nonres_frag([(l2, n2)], n1, len(data_b), csize)])
    # (c) $Extend (11) and $UsnJrnl (44) with $J stream; record 45 is in use by another file now
    recs[11] = feat._ntfs_record(3, [feat._attr_filename(5, "$Extend")])
    usn = _usn_record(45, 3, 5, "lost holiday.jpg", when) + _usn_record(40, 1, 5, "dated.bin", when)
    usn = usn.ljust(csize, b"\0")
    jl = 300
    img[jl * csize:jl * csize + len(usn)] = usn
    recs[44] = feat._ntfs_record(1, [feat._attr_filename(11, "$UsnJrnl"),
                                     _attr_data_nonres_frag([(jl, 1)], 0, len(usn), csize, name="$J")])
    recs[45] = feat._ntfs_record(1, [feat._attr_filename(5, "new file.txt"),
                                     feat._attr_data_res(b"hello")], seq=7)
    for k, r in recs.items():
        o = mft_lcn * csize + k * 1024
        img[o:o + 1024] = r
    return img, data_a, data_b, when


def test_ntfs_extras(tmp):
    img, data_a, data_b, when = build_ntfs_extras(True)
    p = write(os.path.join(tmp, "ntfs_x.img"), img)
    out = os.path.join(tmp, "ntfs_x_out")
    rows = undelete(Source(p), out, verbose=False)
    by = {r["path"]: r for r in rows}
    a = by.get("dated.bin")
    ok("NTFS: $STANDARD_INFORMATION dates restored",
       a and a.get("out") and abs(os.path.getmtime(a["out"]) - when) < 2)
    b = by.get("huge_video.mp4")
    ok("NTFS: file split across attribute-list extension records recovered byte-identical",
       b and b.get("out") and fmd5(b["out"]) == md5(data_b), b and b["status"])
    j = by.get("lost holiday.jpg")
    ok("NTFS: USN journal reveals a deleted file whose record was reused",
       j is not None and j["origin"] == "journal" and abs((j["mtime"] or 0) - when) < 2,
       j and j["status"])
    ok("NTFS: journal doesn't duplicate files the MFT already has",
       sum(1 for r in rows if r["path"] == "dated.bin") == 1)


# ------------------------------------------------------------------ 3. lost partitions

def _add_backups(vol, fs):
    vol = bytearray(vol)
    if fs == "exFAT":
        vol[12 * 512:13 * 512] = vol[0:512]
    elif fs == "NTFS":
        vol[-512:] = vol[0:512]
    return vol


def test_partitions(tmp):
    files = base.sample_files()
    ex = _add_backups(base.build_exfat(files), "exFAT")
    nt = _add_backups(feat.build_ntfs(files), "NTFS")
    nt_total = len(nt) // 512 - 1                    # NTFS volume = partition minus backup sector
    struct.pack_into("<Q", nt, 40, nt_total)
    nt[-512:] = nt[0:512]
    a, b = 1 << 20, (1 << 20) + len(ex) + (1 << 20)
    disk = bytearray(b + len(nt) + (1 << 20))
    disk[a:a + len(ex)] = ex
    disk[b:b + len(nt)] = nt                          # no MBR at all: table wiped
    p = write(os.path.join(tmp, "nombr.img"), disk)
    t0 = time.time()
    found = scan_partitions(Source(p))
    starts = {(v["start"], v["fs"]) for v in found}
    ok("lost partitions: quick search finds exFAT + NTFS with the partition table wiped",
       (a, "exFAT") in starts and (b, "NTFS") in starts, f"{len(found)} found in {time.time() - t0:.1f}s")
    ok("lost partitions: both marked LOST (not in a table)", all(not v["in_table"] for v in found))

    # damage the NTFS primary boot sector: deep search must still find it via the backup
    disk[b:b + 512] = b"\0" * 512
    p2 = write(os.path.join(tmp, "nombr2.img"), disk)
    found = scan_partitions(Source(p2), deep=True)
    nt_hits = [v for v in found if v["fs"] == "NTFS" and v["start"] == b]
    ok("lost partitions: NTFS with destroyed boot sector found from its backup copy",
       nt_hits and "backup" in nt_hits[0]["found_by"])
    v = nt_hits[0] if nt_hits else None
    if v:
        out = os.path.join(tmp, "part_out")
        s = UndeleteSession(Source(p2), out, verbose=False, include_live=True,
                            volumes=[(v["start"], v["fs_raw"], v["boot"])])
        rows = s.run()
        got = {fmd5(r["out"]) for r in rows if r.get("out")}
        ok("lost partitions: files copied off the recovered NTFS partition intact",
           all(md5(d) in got for d in files.values()))

    # RAW volume: exFAT image whose main boot sector is zeroed
    raw = bytearray(ex)
    raw[0:512] = b"\0" * 512
    p3 = write(os.path.join(tmp, "raw_exfat.img"), raw)
    vols = find_volumes(Source(p3))
    ok("RAW drive: exFAT read through its backup boot sector", vols and vols[0][1] == "exFAT")
    rows = undelete(Source(p3), os.path.join(tmp, "raw_out"), verbose=False)
    got = {fmd5(r["out"]) for r in rows if r.get("out")}
    ok("RAW drive: deleted files recovered anyway", all(md5(d) in got for d in files.values()))


# ------------------------------------------------------------------ 4. output safety

def test_output_safety(tmp):
    ok("safety: refuses output on the source drive letter",
       outputs.output_problem("\\\\.\\D:", "D:\\Recovered") is not None)
    img = write(os.path.join(tmp, "x.img"), b"\0" * 4096)
    ok("safety: image file on the same drive is allowed", outputs.output_problem(img, os.path.join(tmp, "o")) is None)
    if sys.platform == "win32":
        sysdrive = os.environ.get("SystemDrive", "C:")
        disk = outputs.disk_of(sysdrive)
        ok("safety: physical disk of a drive letter detected", isinstance(disk, int), f"disk {disk}")
        ok("safety: refuses output on the same physical disk (via PhysicalDriveN)",
           disk is None or outputs.output_problem(f"\\\\.\\PhysicalDrive{disk}", sysdrive + "\\Rec") is not None)
    deep = os.path.join(tmp, *(["a_very_long_folder_name_for_testing_paths"] * 8), "file.bin")
    outputs.write_stream(deep, 3, [b"abc"])
    ok("safety: paths longer than 260 characters work", len(deep) > 260 and
       open(outputs.long_path(deep), "rb").read() == b"abc", f"{len(deep)} chars")
    ok("safety: reserved/invalid names are made safe",
       outputs.safe_name("CON.txt") == "_CON.txt" and outputs.safe_name('a<b>:c?.jpg') == "a_b__c_.jpg")
    real = outputs.free_space
    outputs.free_space = lambda folder: 10 << 20          # pretend only 10 MB free
    try:
        outputs.write_stream(os.path.join(tmp, "big.bin"), 50 << 20, [b"x"])
        full = False
    except outputs.OutputFull:
        full = True
    finally:
        outputs.free_space = real
    ok("safety: stops cleanly before the output drive fills up", full)


# ------------------------------------------------------------------ 5. parser time limits

def test_timeouts(tmp):
    files = base.sample_files()
    p = write(os.path.join(tmp, "to.img"), base.build_fat16(files))
    old = carver.PARSER_SECONDS
    carver.PARSER_SECONDS = -1.0                  # every reader is already out of time
    try:
        found = carver.carve(Source(p), os.path.join(tmp, "to_out"), verbose=False)
        good = True
    except Exception as e:
        good, found = False, [e]
    finally:
        carver.PARSER_SECONDS = old
    ok("robustness: a stalled file reader is abandoned, the scan continues", good and found == [])

    class Boom:
        size = 1 << 20

        def read(self, o, n):
            raise RuntimeError("simulated reader bug")
    sig = carver.SIGNATURES
    carver.SIGNATURES = [("jpg", b"\xff\xd8\xff", 0, lambda s, o: Boom().read(0, 1))] + sig[1:]
    try:
        found = carver.carve(Source(p), os.path.join(tmp, "to_out2"), verbose=False)
        good = len(found) == len(files) - 1
    except Exception:
        good = False
    finally:
        carver.SIGNATURES = sig
    ok("robustness: a crashing file reader is contained, other types still found", good)


# ------------------------------------------------------------------ 6. rejoin split photos

def _split_disk(jpg, gap_clusters, cluster=4096, first_frac=0.4):
    cut = int(len(jpg) * first_frac) // cluster * cluster
    filler = bytearray(os.urandom(gap_clusters * cluster))
    disk = bytearray(1 << 20) + jpg[:cut] + filler + jpg[cut:]
    disk += bytearray(-len(disk) % cluster + (1 << 20))
    return disk


def test_rejoin(tmp):
    for rst in (True, False):
        jpg = photo(rst=rst, seed=5 if rst else 9)
        p = write(os.path.join(tmp, f"split_{rst}.img"), _split_disk(jpg, gap_clusters=5))
        out = os.path.join(tmp, f"split_out_{rst}")
        found = carver.carve(Source(p), out, verbose=False, types={"jpg"})
        j = [r for r in found if r["ext"] == "jpg"]
        good = j and j[0].get("rejoined") and fmd5(j[0]["path"]) == md5(jpg)
        ok(f"rejoin: photo split by 5 foreign clusters put back byte-identical "
           f"({'with' if rst else 'without'} restart markers)", good,
           f"gap {j[0].get('gap', 0) // 4096 if j else '?'} clusters")


# ------------------------------------------------------------------ 7. video repair

def _box(t, body):
    return struct.pack(">I4s", len(body) + 8, t) + body


def _full(t, ver, body):
    return _box(t, bytes([ver, 0, 0, 0]) + body)


def build_mp4(frames, audio_chunks, with_moov=True):
    """Minimal H.264 MP4: frames = [bytes], interleaved with audio chunks (raw bytes)."""
    ftyp = _box(b"ftyp", b"isom\0\0\x02\0isomiso2avc1mp41")
    mdat_body, voff = b"", []
    base_off = len(ftyp) + 8
    for i, fr in enumerate(frames):
        voff.append(base_off + len(mdat_body))
        mdat_body += fr
        if i % 5 == 4 and audio_chunks:
            mdat_body += audio_chunks[(i // 5) % len(audio_chunks)]
    mdat = _box(b"mdat", mdat_body)
    if not with_moov:
        return ftyp + struct.pack(">I4s", 0, b"mdat") + mdat_body, voff
    ts, delta, n = 30000, 1001, len(frames)
    mvhd = _full(b"mvhd", 0, struct.pack(">IIII", 0, 0, 1000, n * 1001 // 30) + b"\0" * 80)
    tkhd = _full(b"tkhd", 0, struct.pack(">IIIII", 0, 0, 1, 0, n * 1001 // 30) + b"\0" * 60)
    mdhd = _full(b"mdhd", 0, struct.pack(">IIII", 0, 0, ts, n * delta) + b"\0\0\0\0")
    hdlr = _full(b"hdlr", 0, b"\0\0\0\0vide" + b"\0" * 12 + b"Video\0")
    sps, pps = b"\x67\x64\x00\x1f\xac\xd9", b"\x68\xeb\xe3\xcb"
    avcc = _box(b"avcC", bytes([1, 0x64, 0, 0x1f, 0xff, 0xe1]) + struct.pack(">H", len(sps)) + sps +
                b"\x01" + struct.pack(">H", len(pps)) + pps)
    avc1 = _box(b"avc1", b"\0" * 6 + b"\0\x01" + b"\0" * 16 + struct.pack(">HH", 640, 360) + b"\0" * 50 + avcc)
    stsd = _full(b"stsd", 0, struct.pack(">I", 1) + avc1)
    stts = _full(b"stts", 0, struct.pack(">III", 1, n, delta))
    stsz = _full(b"stsz", 0, struct.pack(">II", 0, n) + b"".join(struct.pack(">I", len(f)) for f in frames))
    stsc = _full(b"stsc", 0, struct.pack(">IIII", 1, 1, 1, 1))
    stco = _full(b"stco", 0, struct.pack(">I", n) + b"".join(struct.pack(">I", o) for o in voff))
    stbl = _box(b"stbl", stsd + stts + stsc + stsz + stco)
    minf = _box(b"minf", _full(b"vmhd", 0, b"\0" * 8) + stbl)
    trak = _box(b"trak", tkhd + _box(b"mdia", mdhd + hdlr + minf))
    shdlr = _full(b"hdlr", 0, b"\0\0\0\0soun" + b"\0" * 12 + b"Sound\0")
    strak = _box(b"trak", _box(b"mdia", _full(b"mdhd", 0, b"\0" * 20) + shdlr))
    moov = _box(b"moov", mvhd + trak + strak)
    return ftyp + mdat + moov, voff


def h264_frames(n, seed):
    import random
    rnd = random.Random(seed)
    out = []
    for i in range(n):
        nals = []
        if i % 10 == 0:
            nals += [b"\x67\x64\x00\x1f\xac\xd9", b"\x68\xeb\xe3\xcb", b"\x65\x88" + rnd.randbytes(rnd.randint(3000, 6000))]
        else:
            nals.append(b"\x41\x9a" + rnd.randbytes(rnd.randint(400, 1500)))
        out.append(b"".join(struct.pack(">I", len(x)) + x for x in nals))
    return out


def test_video(tmp):
    import random
    from videorepair import has_index, parse_boxes, repair, find
    rnd = random.Random(1)
    audio = [rnd.randbytes(rnd.randint(1500, 3000)) for _ in range(8)]
    ref, _ = build_mp4(h264_frames(40, 1), audio)
    frames = h264_frames(90, 2)
    broken, voff = build_mp4(frames, audio, with_moov=False)
    rp, bp = write(os.path.join(tmp, "ref.mp4"), ref), write(os.path.join(tmp, "broken.mp4"), broken)
    ok("video: broken recording detected as missing its index", not has_index(bp) and has_index(rp))
    out = os.path.join(tmp, "fixed.mp4")
    r = repair(bp, rp, out)
    data = open(out, "rb").read()
    boxes = parse_boxes(data)
    moov = next(b[1] for b in boxes if b[0] == b"moov")
    trak = next(b[1] for b in moov if b[0] == b"trak")
    stsz = find(trak, [b"mdia", b"minf", b"stbl", b"stsz"])
    co64 = find(trak, [b"mdia", b"minf", b"stbl", b"co64"])
    sizes = list(struct.unpack_from(f">{len(frames)}I", stsz, 12)) if stsz and len(stsz) >= 12 + 4 * len(frames) else []
    offs = list(struct.unpack_from(f">{len(frames)}Q", co64, 8)) if co64 and len(co64) >= 8 + 8 * len(frames) else []
    good = sizes == [len(f) for f in frames] and all(data[o:o + s] == f for o, s, f in zip(offs, sizes, frames))
    ok("video: every frame found (audio skipped) and the new index points at it",
       r["frames"] == len(frames) and good, f"{r['frames']} frames, {r['keyframes']} keyframes, {r['seconds']}s")
    ok("video: keyframes marked", r["keyframes"] == 9)

    # carving a cut-off video off a disk keeps it (as partial) so it can be repaired
    disk = bytearray(1 << 20) + broken + os.urandom(0)
    disk += bytearray(-len(disk) % 4096) + photo() + bytearray(1 << 20)
    p = write(os.path.join(tmp, "vdisk.img"), disk)
    found = carver.carve(Source(p), os.path.join(tmp, "vdisk_out"), verbose=False)
    vids = [x for x in found if x["ext"] == "mp4"]
    ok("video: cut-off recording carved up to where the next file starts",
       vids and len(broken) <= vids[0]["size"] < len(broken) + 4096 and vids[0].get("partial"),
       f"{vids[0]['size'] if vids else 'none'} vs {len(broken)} bytes")


# ------------------------------------------------------------------ 8. one pass

def test_one_pass(tmp):
    files = base.sample_files()
    img = feat.build_formatted_fat16(files)
    p = write(os.path.join(tmp, "fmt.img"), img)
    class CountingFile:                           # counts bytes actually read from "the drive"
        def __init__(self, f):
            self.f, self.n = f, 0

        def seek(self, *a):
            return self.f.seek(*a)

        def read(self, n=-1):
            d = self.f.read(n)
            self.n += len(d)
            return d

        def close(self):
            self.f.close()

    class NoCache(dict):                          # behave like a drive far bigger than the cache
        def __len__(self):
            return 1 << 30

    def counted(path):
        s = Source(path)
        s.f = CountingFile(s.f)
        s._cache = NoCache()
        return s

    two = counted(p)                              # separate folder search + deep scan
    a = undelete(two, os.path.join(tmp, "two_pass"), verbose=False)
    carver.carve(two, os.path.join(tmp, "two_pass", "carved"), verbose=False)
    one = counted(p)                              # combined single pass
    s = UndeleteSession(one, os.path.join(tmp, "one_pass"), verbose=False)
    s.run(orphans="defer")
    carver.carve(one, os.path.join(tmp, "one_pass", "carved"), verbose=False, on_chunk=s.feed)
    b = s.finish()
    same = sorted(r["path"] for r in a) == sorted(r["path"] for r in b)
    ok("one pass: folder search during the deep scan finds the same files", same and b,
       f"{len(b)} files")
    saved = (two.f.n - one.f.n) / len(img)
    ok("one pass: saves a whole read of the drive", saved >= 0.95,
       f"saved {saved:.2f}x the drive size ({two.f.n / len(img):.2f}x -> {one.f.n / len(img):.2f}x, cache off)")


def main():
    tmp = tempfile.mkdtemp(prefix="recovery_prod_")
    try:
        for t in (test_dates, test_ntfs_extras, test_partitions, test_output_safety, test_timeouts,
                  test_rejoin, test_video, test_one_pass):
            try:
                t(tmp)
            except Exception as e:
                import traceback
                traceback.print_exc()
                ok(f"{t.__name__} crashed: {e!r}", False)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{sum(RESULTS)}/{len(RESULTS)} passed")
    sys.exit(0 if all(RESULTS) else 1)


if __name__ == "__main__":
    main()
