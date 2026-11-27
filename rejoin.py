"""Rejoin photos that were stored in two pieces ("bifragment gap carving").

When a JPEG breaks off part-way, its remaining data usually continues a few clusters
further on (another file was written in between). We try each cluster after the break as
the start of the second piece and keep a candidate only if:
  1. its data is valid JPEG scan data all the way to the end-of-image marker,
  2. restart markers (if the camera uses them) continue in the right order, and
  3. the decoded picture is visually continuous - no sudden band of noise at the seam.
The best-scoring candidate wins. If nothing passes, the photo stays in _partial/.
"""
import io
import re

_SCAN_END = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
_RST = re.compile(rb"\xff[\xd0-\xd7]")
_FOREIGN = (b"\xff\xd8\xff", b"\x89PNG", b"%PDF-", b"PK\x03\x04", b"GIF8", b"RIFF", b"ID3",
            b"Rar!", b"7z\xbc\xaf", b"\xd0\xcf\x11\xe0", b"\x1a\x45\xdf\xa3", b"II*\x00", b"MM\x00*")


def _header_info(src, off, limit=1 << 20):
    """Return (scan_data_start, uses_restart_markers) for the JPEG at off."""
    pos, dri = off + 2, False
    while pos - off < limit:
        h = src.read(pos, 4)
        if len(h) < 4 or h[0] != 0xFF:
            return None, dri
        m = h[1]
        if m == 0xFF:
            pos += 1
            continue
        seg = int.from_bytes(h[2:4], "big")
        if m == 0xDD:
            dri = int.from_bytes(src.read(pos + 4, 2), "big") > 0
        pos += 2 + seg
        if m == 0xDA:
            return pos, dri
    return None, dri


def _scan_to_eoi(src, start, max_len, expect_rst=None):
    """Follow scan data from `start`; return the end offset just past FFD9, or None if the
    data is not a valid continuation (bad marker, wrong restart order, too long)."""
    pos, nxt = start, expect_rst
    while pos - start < max_len:
        chunk = src.read(pos, 256 * 1024)
        if len(chunk) < 2:
            return None
        hit = _SCAN_END.search(chunk)
        stop = hit.start() if hit else len(chunk) - 1
        if nxt is not None:
            for r in _RST.finditer(chunk, 0, stop + 1):
                if r.start() >= stop:
                    break
                idx = chunk[r.start() + 1] - 0xD0
                if idx != nxt:
                    return None
                nxt = (idx + 1) % 8
        if hit:
            if chunk[hit.start() + 1] == 0xD9:
                return pos + hit.start() + 2
            if chunk[hit.start() + 1] in (0xC4, 0xDA, 0xDD):   # progressive: more scans follow
                return None
            return None
        pos += len(chunk) - 1
    return None


def _smoothness(data):
    """Lower is better: how big the worst jump between neighbouring pixel rows is,
    relative to a typical jump. A wrong second piece shows up as a band of noise."""
    from PIL import Image, ImageFile
    import numpy as np
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    try:
        im = Image.open(io.BytesIO(data))
        im.draft("L", (im.width // 2 or 1, im.height // 2 or 1))
        a = np.asarray(im.convert("L"), dtype=np.float32)
    except Exception:
        return None
    if a.shape[0] < 4:
        return None
    rows = np.abs(np.diff(a, axis=0)).mean(axis=1)
    typical = float(np.median(rows)) + 1.0
    # also penalise a large flat grey area (what a decoder fills in after a broken stream)
    grey = float((np.abs(a - 128) < 1).mean())
    return float(rows.max()) / typical + 20 * grey


def rejoin_jpeg(src, off, partial_len, cluster=4096, end=None, max_gap=32 << 20,
                max_tail=64 << 20, max_decodes=12, back_clusters=3):
    """Try to find the second piece of a broken JPEG. Returns
    {"fragments": [(off, len1), (off2, len2)], "size": total, "rejoined": True} or None."""
    scan_start, uses_rst = _header_info(src, off)
    if scan_start is None:
        return None
    end = end or src.size
    brk = off + partial_len
    first_cluster = off + ((brk - off) // cluster) * cluster
    tried, candidates = 0, []
    for back in range(back_clusters + 1):                # the real seam may be a little earlier
        b = first_cluster - back * cluster
        if b <= scan_start:
            break
        head = src.read(off, b - off)
        if len(head) != b - off:
            continue
        expect = None
        if uses_rst:
            rs = [m for m in _RST.finditer(head, scan_start - off)]
            expect = (head[rs[-1].start() + 1] - 0xD0 + 1) % 8 if rs else 0
        for s in range(b + cluster, min(b + max_gap, end), cluster):
            peek = src.read(s, 16)
            if not peek or peek.count(0) == len(peek) or peek.startswith(_FOREIGN):
                continue
            e = _scan_to_eoi(src, s, max_tail, expect)
            if e is None:
                continue
            candidates.append((b, s, e, head))
            tried += 1
            if tried >= max_decodes * 4:
                break
        if candidates and uses_rst:
            break                                        # restart markers already proved the fit
    best = None
    for b, s, e, head in candidates[:max_decodes]:
        data = head + src.read(s, e - s)
        score = _smoothness(data)
        if score is not None and (best is None or score < best[0]):
            best = (score, b, s, e)
    if best is None:
        return None
    score, b, s, e = best
    if not uses_rst and score > 12:                      # no candidate looked continuous
        return None
    return {"fragments": [(off, b - off), (s, e - s)], "size": (b - off) + (e - s),
            "rejoined": True, "gap": s - b}
