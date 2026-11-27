"""Signature-based file carving.

Works on any filesystem (FAT, exFAT, NTFS, ext4, HFS+, or a formatted / corrupted drive)
because it ignores the filesystem entirely: it scans raw bytes for known file headers
and then parses each format's own structure to find where the file ends.

Limitation: carving assumes the file was stored contiguously. A photo that breaks off
part-way is still saved (to _partial/) because its top part usually displays.
Filenames and folders are not recoverable this way (see fat.py / ntfs.py).
"""
import json
import os
import re
import struct
import time

from diag import log
from outputs import OutputFull, write_stream

MB = 1 << 20
PARSER_SECONDS = 10.0          # a single file-type reader may never stall the scan longer


class ParserTimeout(Exception):
    pass


class _Budget:
    """Source wrapper that aborts a format parser once its time budget is spent, so a
    malformed or hostile file can never hang the scan."""

    def __init__(self, src, seconds):
        self.src, self.deadline, self.size = src, time.monotonic() + seconds, src.size

    def read(self, offset, length):
        if time.monotonic() > self.deadline:
            raise ParserTimeout()
        return self.src.read(offset, length)


def _u16be(b, o): return struct.unpack_from(">H", b, o)[0]
def _u32be(b, o): return struct.unpack_from(">I", b, o)[0]
def _u64be(b, o): return struct.unpack_from(">Q", b, o)[0]
def _u16le(b, o): return struct.unpack_from("<H", b, o)[0]
def _u32le(b, o): return struct.unpack_from("<I", b, o)[0]


# ---------------------------------------------------------------- format parsers
# Each returns (length, extension) for a valid file starting at `off`, or None.

_JPEG_SCAN_END = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")


PARTIAL_MIN = 16 * 1024
# markers that may legally appear after image data starts (progressive scans, tables, EOI)
_AFTER_SCAN_OK = {0xD9, 0xDA, 0xC4, 0xDB, 0xDD, 0xFE, 0xCC} | set(range(0xD0, 0xD8))
_FOREIGN = (b"\xff\xd8\xff", b"\x89PNG", b"%PDF-", b"PK\x03\x04", b"GIF8", b"RIFF",
            b"ID3", b"Rar!", b"7z\xbc\xaf", b"\xd0\xcf\x11\xe0", b"\x1a\x45\xdf\xa3")


def _foreign_header(chunk, base, limit, align=512):
    """Offset (within chunk, < limit) of the first sector-aligned header of another file."""
    first = None
    for magic in _FOREIGN:
        i = chunk.find(magic, 0, limit + len(magic))
        while 0 <= i < limit:
            if (base + i) % align == 0:
                first = i if first is None else min(first, i)
                break
            i = chunk.find(magic, i + 1, limit + len(magic))
    return first


def parse_jpeg(src, off, max_size=64 * MB):
    """Returns (len, 'jpg') or, when image data starts but breaks off (fragmented or
    overwritten file), (len_up_to_the_break, 'jpg', 'partial') - the top part still shows."""
    pos = off + 2
    end_limit = off + max_size
    saw_sos = False

    def broken():
        return (pos - off, "jpg", "partial") if saw_sos and pos - off >= PARTIAL_MIN else None

    while pos < end_limit:
        hdr = src.read(pos, 4)
        if len(hdr) < 2 or hdr[0] != 0xFF:
            return broken()
        m = hdr[1]
        if m == 0xD8 or (saw_sos and m in (0x00, 0xD8)):  # a new image began: ours was cut
            return broken()
        if saw_sos and m not in _AFTER_SCAN_OK:            # only these may follow image data
            return broken()
        if m == 0xFF:            # fill byte
            pos += 1
            continue
        if m == 0xD9:            # EOI
            return (pos + 2 - off, "jpg") if saw_sos else None
        if 0xD0 <= m <= 0xD7 or m == 0x01:
            pos += 2
            continue
        if len(hdr) < 4:
            return broken()
        seg_len = _u16be(hdr, 2)
        if seg_len < 2:
            return broken()
        pos += 2 + seg_len
        if m == 0xDA:            # start of scan -> skip entropy-coded data
            saw_sos = True
            while pos < end_limit:
                chunk = src.read(pos, 256 * 1024)
                if len(chunk) < 2:
                    return broken()
                hit = _JPEG_SCAN_END.search(chunk)
                limit = hit.start() if hit else len(chunk) - 1
                other = _foreign_header(chunk, pos, limit)
                if other is not None:                    # another file starts inside our data
                    pos += other
                    return broken()
                if hit:
                    pos += hit.start()
                    break
                pos += len(chunk) - 1
    return broken()


def parse_png(src, off, max_size=256 * MB):
    pos = off + 8
    saw_idat = False
    while pos - off < max_size:
        h = src.read(pos, 8)
        length = _u32be(h, 0) if len(h) >= 8 else 0
        ctype = h[4:8]
        if len(h) < 8 or not ctype.isalpha() or length > max_size:
            return (pos - off, "png", "partial") if saw_idat and pos - off >= PARTIAL_MIN else None
        saw_idat |= ctype == b"IDAT"
        pos += 12 + length
        if ctype == b"IEND":
            return pos - off, "png"
    return None


def parse_gif(src, off, max_size=64 * MB):
    head = src.read(off, 13)
    if len(head) < 13:
        return None
    pos = off + 13
    if head[10] & 0x80:
        pos += 3 * (2 << (head[10] & 7))

    def skip_subblocks(p):
        while p - off < max_size:
            n = src.read(p, 1)
            if not n:
                return None
            p += 1
            if n[0] == 0:
                return p
            p += n[0]
        return None

    while pos - off < max_size:
        b = src.read(pos, 1)
        if not b:
            return None
        if b[0] == 0x3B:                       # trailer
            return pos + 1 - off, "gif"
        if b[0] == 0x21:                       # extension
            pos = skip_subblocks(pos + 2)
        elif b[0] == 0x2C:                     # image descriptor
            d = src.read(pos, 10)
            if len(d) < 10:
                return None
            pos += 10
            if d[9] & 0x80:
                pos += 3 * (2 << (d[9] & 7))
            pos = skip_subblocks(pos + 1)      # +1 = LZW min code size
        else:
            return None
        if pos is None:
            return None
    return None


def parse_pdf(src, off, max_size=512 * MB):
    """End = last %%EOF before the next PDF header or a long gap (handles incremental saves)."""
    pos, last_eof = off + 5, None
    step = 4 * MB
    while pos - off < max_size:
        chunk = src.read(pos, step + 8)
        if len(chunk) < 6:
            break
        nxt = chunk.find(b"%PDF-")
        scan = chunk if nxt < 0 else chunk[:nxt]
        i = scan.rfind(b"%%EOF")
        if i >= 0:
            last_eof = pos + i + 5
        if nxt >= 0 or len(chunk) < step:
            break
        if last_eof and pos + step - last_eof > 8 * MB:
            break
        pos += step
    if last_eof is None:
        return None
    tail = src.read(last_eof, 2)
    while tail[:1] in (b"\r", b"\n"):
        last_eof += 1
        tail = tail[1:]
    return last_eof - off, "pdf"


def _zip_ext(src, start, eocd):
    cd = src.read(max(start, eocd - 256 * 1024), min(eocd - start, 256 * 1024))
    if b"[Content_Types].xml" in cd:
        if b"word/" in cd: return "docx"
        if b"xl/" in cd: return "xlsx"
        if b"ppt/" in cd: return "pptx"
        return "ooxml.zip"
    if b"AndroidManifest.xml" in cd: return "apk"
    if b"META-INF/MANIFEST.MF" in cd: return "jar"
    first = src.read(start, 100)
    if first[30:38] == b"mimetype":
        if b"opendocument.text" in first: return "odt"
        if b"opendocument.spreadsheet" in first: return "ods"
        if b"epub" in first: return "epub"
    return "zip"


def parse_zip(src, off, max_size=2048 * MB):
    pos, step = off, 8 * MB
    while pos - off < max_size:
        chunk = src.read(pos, step + 22)
        if len(chunk) < 22:
            return None
        i = chunk.find(b"PK\x05\x06")
        if i >= 0:
            eocd = pos + i
            rec = src.read(eocd, 22)
            if len(rec) < 22:
                return None
            end = eocd + 22 + _u16le(rec, 20)
            return end - off, _zip_ext(src, off, eocd)
        pos += step
    return None


_MP4_BOXES = {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"uuid", b"meta",
              b"pdin", b"moof", b"mfra", b"sidx", b"styp", b"udta", b"junk", b"pnot", b"prfl"}


def parse_mp4(src, off, max_size=16384 * MB):
    """`off` points at the box size field preceding 'ftyp'."""
    pos, seen = off, set()
    brand = src.read(off + 8, 4)
    while pos - off < max_size:
        h = src.read(pos, 16)
        if len(h) < 8 or h[4:8] not in _MP4_BOXES:
            break
        size = _u32be(h, 0)
        if size == 1:
            if len(h) < 16:
                break
            size = _u64be(h, 8)
        open_ended = size == 0 or (src.size and pos + size > src.size)
        if h[4:8] == b"mdat" and open_ended and b"moov" not in seen:
            # recording was cut off: data runs until the next file / blank area
            end = _open_mdat_end(src, pos + 16, min(off + max_size, src.size or off + max_size))
            return end - off, _mp4_ext(brand), "partial"
        if size < 8:
            break
        seen.add(h[4:8])
        pos += size
    if b"moov" not in seen and b"mdat" not in seen and b"meta" not in seen:
        return None
    return pos - off, _mp4_ext(brand)


def _mp4_ext(brand):
    ext = {b"qt  ": "mov", b"M4A ": "m4a", b"M4V ": "m4v", b"heic": "heic",
           b"mif1": "heic", b"heix": "heic", b"avif": "avif", b"crx ": "cr3"}.get(brand)
    if ext is None:
        ext = "3gp" if brand.startswith(b"3g") else "mp4"
    return ext


def _open_mdat_end(src, start, limit):
    pos = start
    while pos < limit:
        chunk = src.read(pos, min(4 * MB, limit - pos))
        if not chunk:
            break
        if chunk.count(0) == len(chunk):
            return pos
        other = _foreign_header(chunk, pos, len(chunk))
        if other is not None and other > 0:
            return pos + other
        pos += len(chunk)
    return min(pos, limit)


def parse_riff(src, off, max_size=4096 * MB):
    h = src.read(off, 12)
    if len(h) < 12:
        return None
    ext = {b"WAVE": "wav", b"AVI ": "avi", b"WEBP": "webp"}.get(h[8:12])
    size = _u32le(h, 4) + 8
    if not ext or size < 44 or size > max_size:
        return None
    return size, ext


def parse_bmp(src, off, max_size=512 * MB):
    h = src.read(off, 30)
    if len(h) < 30:
        return None
    size = _u32le(h, 2)
    if _u32le(h, 6) != 0 or _u32le(h, 14) not in (12, 40, 52, 56, 108, 124):
        return None
    if _u16le(h, 26) != 1 or _u16le(h, 28) not in (1, 4, 8, 16, 24, 32):
        return None
    if not 100 < size < max_size:
        return None
    return size, "bmp"


def parse_sqlite(src, off, max_size=8192 * MB):
    h = src.read(off, 32)
    if len(h) < 32:
        return None
    page = _u16be(h, 16)
    page = 65536 if page == 1 else page
    count = _u32be(h, 28)
    if page < 512 or page & (page - 1) or not count:
        return None
    size = page * count
    return (size, "sqlite") if size <= max_size else None


# ---------------------------------------------------------------- more formats

_TIFF_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4, 16: 8}


def parse_tiff(src, off, max_size=512 * MB):
    """TIFF and the TIFF-based camera RAW formats (CR2, NEF, ARW, DNG, PEF).

    The file's end is the furthest byte referenced by any IFD (image strips, tiles,
    embedded previews, sub-IFDs and EXIF blocks).
    """
    h = src.read(off, 16)
    if len(h) < 16:
        return None
    e = "<" if h[:2] == b"II" else ">"
    if struct.unpack_from(e + "H", h, 2)[0] != 42:
        return None
    end, make, dng = 8, b"", False
    first_ifd = struct.unpack_from(e + "I", h, 4)[0]
    queue, seen = [first_ifd], set()

    def values(typ, count, raw):
        size = _TIFF_SIZES.get(typ, 1) * count
        data = raw if size <= 4 else src.read(off + struct.unpack_from(e + "I", raw)[0], min(size, 1 << 20))
        if typ == 3:
            return list(struct.unpack_from(f"{e}{len(data) // 2}H", data))[:count]
        if typ in (4, 13):
            return list(struct.unpack_from(f"{e}{len(data) // 4}I", data))[:count]
        return data[:count]

    while queue and len(seen) < 64:
        ifd = queue.pop()
        if ifd in seen or ifd < 8 or ifd > max_size:
            continue
        seen.add(ifd)
        cnt_raw = src.read(off + ifd, 2)
        if len(cnt_raw) < 2:
            return None
        cnt = struct.unpack(e + "H", cnt_raw)[0]
        if not 0 < cnt < 1000:
            if ifd == first_ifd:
                return None
            continue
        ents = src.read(off + ifd + 2, cnt * 12 + 4)
        if len(ents) < cnt * 12 + 4:
            return None
        end = max(end, ifd + 2 + cnt * 12 + 4)
        tags = {}
        for k in range(cnt):
            tag, typ, count = struct.unpack_from(e + "HHI", ents, k * 12)
            raw = ents[k * 12 + 8:k * 12 + 12]
            size = _TIFF_SIZES.get(typ, 1) * count
            if size > 4:
                voff = struct.unpack_from(e + "I", raw)[0]
                if voff + size > max_size:
                    return None
                end = max(end, voff + size)
            if tag in (271, 273, 279, 324, 325, 330, 513, 514, 34665):
                tags[tag] = values(typ, count, raw)
            elif tag == 50706:
                dng = True
        if 271 in tags:
            make = bytes(tags[271]).upper()
        for o_tag, c_tag in ((273, 279), (324, 325), (513, 514)):
            offs, cnts = tags.get(o_tag), tags.get(c_tag)
            if offs and cnts:
                offs = offs if isinstance(offs, list) else [offs]
                cnts = cnts if isinstance(cnts, list) else [cnts]
                end = max([end] + [o + c for o, c in zip(offs, cnts)])
        for t in (330, 34665):
            if isinstance(tags.get(t), list):
                queue.extend(tags[t])
        nxt = struct.unpack_from(e + "I", ents, cnt * 12)[0]
        if nxt:
            queue.append(nxt)
    if end < 1024 or end > max_size:
        return None
    if dng:
        ext = "dng"
    elif h[8:10] == b"CR":
        ext = "cr2"
    elif make.startswith(b"NIKON"):
        ext = "nef"
    elif make.startswith(b"SONY"):
        ext = "arw"
    elif make.startswith(b"PENTAX"):
        ext = "pef"
    elif make.startswith(b"CANON"):
        ext = "cr2"
    else:
        ext = "tif"
    return end, ext


_MP3_BR = {3: [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
           2: [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]}
_MP3_SR = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def parse_mp3(src, off, max_size=256 * MB):
    """MP3 that starts with an ID3v2 tag; walks MPEG audio frames to the end."""
    h = src.read(off, 10)
    if len(h) < 10 or h[3] > 4 or any(b & 0x80 for b in h[6:10]):
        return None
    tag = (h[6] << 21) | (h[7] << 14) | (h[8] << 7) | h[9]
    pos = off + 10 + tag + (10 if h[5] & 0x10 else 0)
    frames = 0
    while pos - off < max_size:
        fh = src.read(pos, 4)
        if len(fh) < 4 or fh[0] != 0xFF or fh[1] & 0xE0 != 0xE0:
            break
        ver, layer = (fh[1] >> 3) & 3, (fh[1] >> 1) & 3
        bri, sri, pad = fh[2] >> 4, (fh[2] >> 2) & 3, (fh[2] >> 1) & 1
        if ver == 1 or layer != 1 or bri in (0, 15) or sri == 3:
            break
        br = _MP3_BR[3 if ver == 3 else 2][bri]
        sr = _MP3_SR[ver][sri]
        pos += (144 if ver == 3 else 72) * br * 1000 // sr + pad
        frames += 1
    if frames < 10:
        return None
    if src.read(pos, 3) == b"TAG":
        pos += 128
    return pos - off, "mp3"


def _ebml_vint(b, i):
    first = b[i]
    if not first:
        return None, 0
    n = 9 - first.bit_length()
    val = first & (0xFF >> n)
    for k in range(1, n):
        val = (val << 8) | b[i + k]
    unknown = val == (1 << (7 * n)) - 1
    return (None if unknown else val), n


def parse_mkv(src, off, max_size=64 * 1024 * MB):
    """Matroska / WebM: EBML header + one Segment element whose size gives the file length."""
    h = src.read(off, 128)
    if len(h) < 64:
        return None
    size, n = _ebml_vint(h, 4)
    if size is None or size > 100:
        return None
    hdr_end = 4 + n + size
    doctype = b""
    i = h.find(b"\x42\x82", 4, hdr_end)
    if i > 0:
        dl, dn = _ebml_vint(h, i + 2)
        doctype = h[i + 2 + dn:i + 2 + dn + (dl or 0)]
    seg = src.read(off + hdr_end, 12)
    if seg[:4] != b"\x18\x53\x80\x67":
        return None
    seg_size, sn = _ebml_vint(seg, 4)
    if seg_size is None:                                 # "unknown size" live recordings
        return None
    total = hdr_end + 4 + sn + seg_size
    if total > max_size:
        return None
    return total, "webm" if doctype == b"webm" else "mkv"


def _rar_vint(b, i):
    val = shift = 0
    for k in range(10):
        if i + k >= len(b):
            return None, 0
        val |= (b[i + k] & 0x7F) << shift
        shift += 7
        if not b[i + k] & 0x80:
            return val, k + 1
    return None, 0


def parse_rar(src, off, max_size=16 * 1024 * MB):
    sig = src.read(off, 8)
    if sig[:8] == b"Rar!\x1a\x07\x01\x00":                # RAR 5
        pos = off + 8
        for _ in range(1 << 20):
            h = src.read(pos, 64)
            hsize, n = _rar_vint(h, 4)
            if not hsize:
                return None
            body = 4 + n
            htype, k = _rar_vint(h, body)
            flags, k2 = _rar_vint(h, body + k)
            if htype is None or flags is None:
                return None
            j = body + k + k2
            data_size = 0
            if flags & 1:
                _, k3 = _rar_vint(h, j)
                j += k3
            if flags & 2:
                data_size, _ = _rar_vint(h, j)
            pos += 4 + n + hsize + (data_size or 0)
            if htype == 5:
                return pos - off, "rar"
            if pos - off > max_size:
                return None
        return None
    if sig[:7] == b"Rar!\x1a\x07\x00":                     # RAR 4
        pos = off + 7
        for _ in range(1 << 20):
            h = src.read(pos, 11)
            if len(h) < 7:
                return None
            btype, flags, size = h[2], _u16le(h, 3), _u16le(h, 5)
            if size < 7 or not 0x72 <= btype <= 0x7B:
                return None
            add = _u32le(h, 7) if (flags & 0x8000 or btype == 0x74) and len(h) >= 11 else 0
            pos += size + add
            if btype == 0x7B:
                return pos - off, "rar"
            if pos - off > max_size:
                return None
    return None


def parse_7z(src, off, max_size=16 * 1024 * MB):
    h = src.read(off, 32)
    if len(h) < 32 or h[6] != 0:
        return None
    nxt_off, nxt_size = struct.unpack_from("<QQ", h, 12)
    total = 32 + nxt_off + nxt_size
    if nxt_size == 0 or total > max_size:
        return None
    return total, "7z"


def parse_ole(src, off, max_size=1024 * MB):
    """Old Office (.doc/.xls/.ppt), Outlook .msg: Compound File Binary format."""
    h = src.read(off, 512)
    if len(h) < 512:
        return None
    ss = 1 << _u16le(h, 30)
    if ss not in (512, 4096):
        return None
    nfat, _, _, _, _, first_difat, ndifat = struct.unpack_from("<7I", h, 44)
    fat_secs = [s for s in struct.unpack_from("<109I", h, 76) if s < 0xFFFFFFFA]
    d = first_difat
    for _ in range(min(ndifat, 1 << 16)):
        if d >= 0xFFFFFFFA:
            break
        blk = src.read(off + (d + 1) * ss, ss)
        vals = struct.unpack_from(f"<{ss // 4}I", blk)
        fat_secs += [s for s in vals[:-1] if s < 0xFFFFFFFA]
        d = vals[-1]
    per = ss // 4
    top = -1
    for fi, s in enumerate(fat_secs[:nfat]):
        blk = src.read(off + (s + 1) * ss, ss)
        if len(blk) < ss:
            return None
        vals = struct.unpack_from(f"<{per}I", blk)
        for k in range(per - 1, -1, -1):
            if vals[k] != 0xFFFFFFFF:
                top = max(top, fi * per + k)
                break
    if top < 0:
        return None
    size = (top + 2) * ss
    if size > max_size:
        return None
    body = src.read(off, min(size, 32 * MB))
    ext = "ole"
    for needle, e in (("WordDocument", "doc"), ("Workbook", "xls"), ("Book", "xls"),
                      ("PowerPoint Document", "ppt"), ("__substg1.0_", "msg")):
        if needle.encode("utf-16-le") in body:
            ext = e
            break
    return size, ext


# (type name, header bytes, header offset within the file, parser)
SIGNATURES = [
    ("jpg",    b"\xff\xd8\xff",          0, parse_jpeg),
    ("png",    b"\x89PNG\r\n\x1a\n",     0, parse_png),
    ("gif",    b"GIF89a",                0, parse_gif),
    ("gif",    b"GIF87a",                0, parse_gif),
    ("pdf",    b"%PDF-",                 0, parse_pdf),
    ("zip",    b"PK\x03\x04",            0, parse_zip),     # zip/docx/xlsx/pptx/apk/epub...
    ("mp4",    b"ftyp",                  4, parse_mp4),     # mp4/mov/m4a/3gp/heic/cr3
    ("riff",   b"RIFF",                  0, parse_riff),    # wav/avi/webp
    ("bmp",    b"BM",                    0, parse_bmp),
    ("sqlite", b"SQLite format 3\x00",   0, parse_sqlite),
    ("raw",    b"II*\x00",               0, parse_tiff),    # tif/cr2/nef/arw/dng/pef
    ("raw",    b"MM\x00*",               0, parse_tiff),
    ("mp3",    b"ID3",                   0, parse_mp3),
    ("mkv",    b"\x1a\x45\xdf\xa3",      0, parse_mkv),     # mkv/webm
    ("rar",    b"Rar!\x1a\x07",          0, parse_rar),
    ("7z",     b"7z\xbc\xaf\x27\x1c",    0, parse_7z),
    ("office", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", 0, parse_ole),  # doc/xls/ppt/msg
]

TYPE_NAMES = sorted({s[0] for s in SIGNATURES})


def _fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}"
        n /= 1024


# ---------------------------------------------------------------- scan loop

STATE_FILE = ".scan_state.json"
FOUND_FILE = ".scan_found.jsonl"


def load_resume(out_dir, src, types, align):
    """Return saved state if an interrupted scan of the same source can be resumed."""
    try:
        with open(os.path.join(out_dir, STATE_FILE), encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    if st.get("source") != src.path or st.get("size") != src.size or st.get("align") != align \
            or st.get("types") != sorted(types or TYPE_NAMES) or st.get("done"):
        return None
    return st


def carve(src, out_dir, types=None, align=512, start=0, end=None, min_size=256,
          chunk_size=16 * MB, verbose=True, on_progress=None, on_found=None,
          write=True, resume=False, partial=True, should_stop=None, on_chunk=None,
          rejoin=True, cluster=4096):
    """Scan src[start:end] for files.

    write=False only lists what was found (for preview / pick-what-to-recover).
    resume=True continues an interrupted scan recorded in out_dir.
    partial=True also keeps the readable start of photos that break off part-way.
    on_progress(done_bytes, total_bytes), on_found(record) are UI hooks;
    should_stop() -> True ends the scan early (progress is saved, so it can resume).
    """
    sigs = [s for s in SIGNATURES if not types or s[0] in types]
    end = end if end is not None else src.size
    if end is None:
        raise SystemExit("Could not determine source size; pass --end.")
    overlap = max(len(s[1]) + s[2] for s in sigs)
    found, pos, next_free = [], start, start
    os.makedirs(out_dir, exist_ok=True)
    state_path = os.path.join(out_dir, STATE_FILE)
    found_path = os.path.join(out_dir, FOUND_FILE)
    st = load_resume(out_dir, src, types, align) if resume else None
    if st:
        pos, next_free = st["pos"], st["next_free"]
        with open(found_path, encoding="utf-8") as f:
            found = [json.loads(line) for line in f if line.strip()]
        if verbose:
            print(f"  resuming at {100 * (pos - start) / max(end - start, 1):.1f}% with {len(found)} files")
    else:
        open(found_path, "w").close()
    flog = open(found_path, "a", encoding="utf-8")
    t0 = last = time.time()

    def save_state(done=False):
        tmp = state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"source": src.path, "size": src.size, "align": align,
                       "types": sorted(types or TYPE_NAMES), "pos": pos, "next_free": next_free,
                       "done": done}, f)
        os.replace(tmp, state_path)

    try:
        while pos < end:
            if should_stop and should_stop():
                break
            data = src.read(pos, min(chunk_size + overlap, end - pos))
            if not data:
                break
            if on_chunk:
                on_chunk(pos, data[:chunk_size + 64])
            if data.count(0) == len(data):                # blank region: nothing to find
                pos += chunk_size
                save_state()
                if on_progress:
                    on_progress(min(pos, end) - start, end - start)
                continue
            candidates = []
            for name, magic, moff, parser in sigs:
                i = data.find(magic)
                while i >= 0:
                    file_off = pos + i - moff
                    if file_off >= start and (align <= 1 or file_off % align == 0):
                        candidates.append((file_off, name, parser))
                    i = data.find(magic, i + 1)
            for file_off, name, parser in sorted(candidates, key=lambda c: c[0]):
                if file_off < next_free or file_off >= pos + chunk_size:
                    continue
                try:
                    res = parser(_Budget(src, PARSER_SECONDS), file_off)
                except ParserTimeout:
                    log.warning("%s parser timed out at 0x%x", name, file_off)
                    res = None
                except (KeyboardInterrupt, OutputFull):
                    raise
                except Exception as ex:                   # malformed data must never stop the scan
                    log.debug("%s parser error at 0x%x: %r", name, file_off, ex)
                    res = None
                if not res:
                    continue
                length, ext = res[0], res[1]
                is_partial = len(res) > 2
                if is_partial and not partial:
                    continue
                if length < min_size or file_off + length > end:
                    continue
                rec = {"offset": file_off, "size": length, "ext": ext, "partial": is_partial}
                if is_partial and ext == "jpg" and rejoin:
                    try:
                        from rejoin import rejoin_jpeg
                        joined = rejoin_jpeg(src, file_off, length, cluster=cluster, end=end)
                    except (KeyboardInterrupt, OutputFull):
                        raise
                    except Exception as ex:
                        log.debug("rejoin failed at 0x%x: %r", file_off, ex)
                        joined = None
                    if joined:
                        rec.update(joined)
                        rec["partial"] = is_partial = False
                if write:
                    rec["path"] = extract(src, rec, out_dir)
                found.append(rec)
                flog.write(json.dumps(rec) + "\n")
                next_free = file_off + (rec["fragments"][0][1] if rec.get("fragments") else length)
                if on_found:
                    on_found(rec)
                if verbose:
                    where = os.path.relpath(rec["path"], out_dir) if write else ""
                    print(f"  [+] {ext:6} {_fmt_bytes(length):>10}  @ 0x{file_off:x}"
                          f"{'  (partial)' if is_partial else ''}  {where}")
            pos += chunk_size
            flog.flush()
            save_state()
            if on_progress:
                on_progress(min(pos, end) - start, end - start)
            if verbose and time.time() - last > 2:
                last = time.time()
                done = min(pos, end) - start
                rate = done / max(last - t0, 1e-6)
                eta = (end - min(pos, end)) / max(rate, 1)
                print(f"  ... {100 * done / max(end - start, 1):5.1f}%  {_fmt_bytes(rate)}/s  "
                      f"ETA {int(eta // 60)}m{int(eta % 60):02d}s  found {len(found)}")
        if pos >= end:
            save_state(done=True)
    finally:
        flog.close()
    return found


def extract(src, rec, out_dir, name=None):
    """Write one carved record to out_dir/<ext>/ (or out_dir/_partial/<ext>/).

    A rejoined photo has rec["fragments"] = [(offset, length), ...] read in order.
    Raises outputs.OutputFull if the output drive fills up.
    """
    ext = rec["ext"]
    folder = os.path.join(out_dir, "_partial" if rec.get("partial") else "", ext.split(".")[-1])
    path = os.path.join(folder, name or f"carved_{rec['offset']:012x}.{ext}")
    pieces = rec.get("fragments") or [(rec["offset"], rec["size"])]

    def chunks():
        for off, length in pieces:
            done = 0
            while done < length:
                piece = src.read(off + done, min(8 * MB, length - done))
                if not piece:
                    return
                yield piece
                done += len(piece)
        if rec.get("partial") and ext == "jpg":
            yield b"\xff\xd9"                          # close the image so viewers open it

    write_stream(path, rec["size"], chunks())
    return path
