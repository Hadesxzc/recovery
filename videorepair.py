"""Repair MP4/MOV videos whose index is missing (recording cut off, card pulled, phone died).

A phone video is: [ftyp] [mdat = all the audio/video data] [moov = the index].
The index is written last, so a cut-off recording has the data but no index and no player
can open it. To rebuild it we need a *reference*: any good video recorded by the same
phone/camera with the same settings. From it we copy the codec setup (resolution, SPS/PPS,
frame rate), then walk the broken file's data, find each video frame (H.264 or H.265
length-prefixed NAL units) and write a fresh index pointing at them.

Limitations (stated in the result): the audio track is dropped, because AAC audio has no
frame markers to find without decoding it; files with B-frames may play slightly jerky.
"""
import os
import re
import struct

from outputs import write_stream

CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf"}


# ------------------------------------------------------------------ box tree

def parse_boxes(data, start=0, end=None):
    end = len(data) if end is None else end
    out, pos = [], start
    while pos + 8 <= end:
        size, typ = struct.unpack_from(">I4s", data, pos)
        hdr = 8
        if size == 1:
            size, hdr = struct.unpack_from(">Q", data, pos + 8)[0], 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            break
        if typ in CONTAINERS:
            out.append([typ, parse_boxes(data, pos + hdr, pos + size)])
        else:
            out.append([typ, data[pos + hdr:pos + size]])
        pos += size
    return out


def build(boxes):
    out = b""
    for typ, body in boxes:
        payload = build(body) if isinstance(body, list) else body
        out += struct.pack(">I4s", len(payload) + 8, typ) + payload
    return out


def find(boxes, path):
    cur = boxes
    for t in path:
        nxt = next((b for b in cur if b[0] == t), None)
        if nxt is None:
            return None
        cur = nxt[1]
    return cur


def top_level(path):
    """[(type, offset, header_len, size, end_is_valid)] of a file's top-level boxes."""
    out, size = [], os.path.getsize(path)
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= size:
            f.seek(pos)
            h = f.read(16)
            n, typ = struct.unpack_from(">I4s", h, 0)
            hdr = 8
            if n == 1 and len(h) >= 16:
                n, hdr = struct.unpack_from(">Q", h, 8)[0], 16
            if not re.fullmatch(rb"[a-zA-Z0-9 ]{4}", typ):
                break
            valid = n >= hdr and pos + n <= size
            if n == 0 or not valid:
                out.append((typ, pos, hdr, size - pos, False))
                break
            out.append((typ, pos, hdr, n, True))
            pos += n
    return out


def has_index(path):
    return any(t == b"moov" for t, *_ in top_level(path))


# ------------------------------------------------------------------ reference

def _fullbox(body):
    return body[0], body[1:4], body[4:]


def analyse_reference(path):
    boxes = top_level(path)
    ftyp = moov = None
    with open(path, "rb") as f:
        for typ, off, hdr, size, _ in boxes:
            if typ in (b"ftyp", b"moov"):
                f.seek(off)
                raw = f.read(size)
                if typ == b"ftyp":
                    ftyp = raw
                else:
                    moov = parse_boxes(raw, hdr, len(raw))
    if moov is None:
        raise ValueError("The reference video has no index either - pick a video that plays.")
    video = None
    for typ, body in moov:
        if typ != b"trak":
            continue
        hdlr = find(body, [b"mdia", b"hdlr"])
        if hdlr is not None and hdlr[8:12] == b"vide":
            video = body
            break
    if video is None:
        raise ValueError("The reference video has no video track.")
    stsd = find(video, [b"mdia", b"minf", b"stbl", b"stsd"])
    codec = stsd[12:16]
    if codec in (b"avc1", b"avc3"):
        i = stsd.find(b"avcC")
        nal_len = (stsd[i + 4 + 4] & 3) + 1
        kind = "h264"
    elif codec in (b"hvc1", b"hev1"):
        i = stsd.find(b"hvcC")
        nal_len = (stsd[i + 4 + 21] & 3) + 1
        kind = "h265"
    else:
        raise ValueError(f"Video codec {codec.decode('latin-1')} is not supported (only H.264/H.265).")
    mdhd = find(video, [b"mdia", b"mdhd"])
    ver = mdhd[0]
    timescale = struct.unpack_from(">I", mdhd, 20 if ver == 1 else 12)[0]
    stts = find(video, [b"mdia", b"minf", b"stbl", b"stts"])
    count = struct.unpack_from(">I", stts, 4)[0]
    deltas = [struct.unpack_from(">II", stts, 8 + 8 * k) for k in range(min(count, 1000))]
    delta = max(deltas, key=lambda d: d[0])[1] if deltas else timescale // 30
    return {"ftyp": ftyp, "moov": moov, "video": video, "kind": kind, "nal_len": nal_len,
            "timescale": timescale, "delta": delta}


# ------------------------------------------------------------------ frame finding

_H264_OK = {1, 5, 6, 7, 8, 9, 12}
_H265_OK = set(range(0, 10)) | set(range(16, 22)) | {32, 33, 34, 35, 39, 40}


def _nal_info(kind, h):
    """(valid, starts_new_frame, is_keyframe, is_picture_data) for a NAL starting with h.

    starts_new_frame is only a *hint*: it ends the current frame if that frame already
    holds picture data (parameter sets / SEI that precede a keyframe stay with it)."""
    if len(h) < 3 or h[0] & 0x80:
        return False, False, False, False
    if kind == "h264":
        t = h[0] & 0x1F
        if t not in _H264_OK:
            return False, False, False, False
        if t in (6, 7, 8, 9):
            return True, True, False, False
        return True, bool(h[1] & 0x80), t == 5, True
    t = (h[0] >> 1) & 0x3F
    layer = ((h[0] & 1) << 5) | (h[1] >> 3)
    if t not in _H265_OK or layer != 0 or (h[1] & 7) == 0:
        return False, False, False, False
    if t in (32, 33, 34, 35, 39):
        return True, True, False, False
    if t <= 21:
        return True, bool(h[2] & 0x80), 16 <= t <= 21, True
    return True, False, False, False


class _Reader:
    def __init__(self, f, size):
        self.f, self.size, self.cache_off, self.cache = f, size, -1, b""

    def read(self, off, n):
        if not (self.cache_off <= off and off + n <= self.cache_off + len(self.cache)):
            self.f.seek(off)
            self.cache_off, self.cache = off, self.f.read(max(n, 4 << 20))
        s = off - self.cache_off
        return self.cache[s:s + n]


def find_frames(path, kind, nal_len, data_start, data_end, max_nal=64 << 20):
    """Return [(offset, size, is_key)] of video frames in the broken file's data."""
    frames = []
    with open(path, "rb") as f:
        r = _Reader(f, data_end)

        def nal_at(p):
            hdr = r.read(p, nal_len + 3)
            if len(hdr) < nal_len + 3:
                return None
            n = int.from_bytes(hdr[:nal_len], "big")
            if n < 2 or n > max_nal or p + nal_len + n > data_end:
                return None
            ok, start, key, vcl = _nal_info(kind, hdr[nal_len:])
            return (n, start, key, vcl) if ok else None

        def chain_ok(p, need=3):
            for _ in range(need):
                info = nal_at(p)
                if info is None:
                    return False
                p += nal_len + info[0]
                if p >= data_end:
                    return True
            return True

        def resync(p):
            while p < data_end:
                buf = r.read(p, 1 << 20)
                if len(buf) < nal_len + 3:
                    return None
                if buf.count(0) == len(buf):              # blank area: skip it whole
                    p += len(buf)
                    continue
                span = len(buf) - nal_len - 3
                i = buf.find(b"\0", 0, span) if nal_len == 4 else 0
                while 0 <= i < span:
                    info = nal_at(p + i)
                    if info and info[1] and chain_ok(p + i):
                        return p + i
                    i = buf.find(b"\0", i + 1, span) if nal_len == 4 else i + 1
                if span <= 0:
                    return None
                p += span
            return None

        pos, cur = data_start, None                     # cur = [offset, size, key, has_picture]
        if not chain_ok(pos):
            pos = resync(pos)
        while pos is not None and pos + nal_len + 3 <= data_end:
            info = nal_at(pos)
            if info is None:
                if cur:
                    frames.append(cur)
                    cur = None
                pos = resync(pos + 1)
                continue
            n, start, key, vcl = info
            if cur is not None and start and cur[3]:
                frames.append(cur)
                cur = None
            if cur is None:
                cur = [pos, 0, False, False]
            cur[1] += nal_len + n
            cur[2] = cur[2] or key
            cur[3] = cur[3] or vcl
            pos += nal_len + n
        if cur:
            frames.append(cur)
    # a frame must contain picture data (drops a trailing parameter-set-only piece)
    return [(o, s, k) for o, s, k, v in frames if v]


# ------------------------------------------------------------------ rebuild

def _set_duration(boxes, path, new_dur, ver_offsets):
    body = find(boxes, path[:-1])
    for b in body:
        if b[0] == path[-1]:
            data = bytearray(b[1])
            if data[0] == 1:
                struct.pack_into(">Q", data, ver_offsets[1], new_dur)
            else:
                struct.pack_into(">I", data, ver_offsets[0], min(new_dur, 0xFFFFFFFF))
            b[1] = bytes(data)


def repair(broken, reference, out_path):
    """Rebuild the index of `broken` using `reference`. Returns a result dict."""
    ref = analyse_reference(reference)
    boxes = top_level(broken)
    if any(t == b"moov" for t, *_ in boxes):
        return {"status": "already playable", "out": None}
    mdat = next((b for b in boxes if b[0] == b"mdat"), None)
    if mdat is None:
        raise ValueError("No video data (mdat) found in the broken file.")
    _, off, hdr, size, _ = mdat
    data_start, data_end = off + hdr, min(off + size, os.path.getsize(broken))
    frames = find_frames(broken, ref["kind"], ref["nal_len"], data_start, data_end)
    if len(frames) < 2:
        raise ValueError("Couldn't find video frames - is the reference from the same camera/phone?")

    ftyp = ref["ftyp"] or b""
    mdat_len = data_end - data_start
    new_data_start = len(ftyp) + 16
    n = len(frames)
    delta = ref["delta"]
    media_dur = n * delta

    stts = struct.pack(">I", 0) + struct.pack(">III", 1, n, delta)
    stsz = struct.pack(">III", 0, 0, n) + b"".join(struct.pack(">I", s) for _, s, _ in frames)
    stsc = struct.pack(">II", 0, 1) + struct.pack(">III", 1, 1, 1)
    co64 = struct.pack(">II", 0, n) + b"".join(struct.pack(">Q", o - data_start + new_data_start)
                                               for o, _, _ in frames)
    keys = [i + 1 for i, (_, _, k) in enumerate(frames) if k]

    moov = [list(b) for b in ref["moov"] if b[0] != b"trak" or b[1] is ref["video"]]
    video = next(b for b in moov if b[0] == b"trak")
    video[1] = [b for b in video[1] if b[0] != b"edts"]
    stbl = find(video[1], [b"mdia", b"minf", b"stbl"])
    keep = [b for b in stbl if b[0] == b"stsd"]
    new_stbl = keep + [[b"stts", stts]]
    if keys and len(keys) < n:
        new_stbl.append([b"stss", struct.pack(">II", 0, len(keys)) + b"".join(struct.pack(">I", k) for k in keys)])
    new_stbl += [[b"stsc", stsc], [b"stsz", stsz], [b"co64", co64]]
    stbl[:] = new_stbl

    mvhd = find(moov, [b"mvhd"])
    movie_ts = struct.unpack_from(">I", mvhd, 20 if mvhd[0] == 1 else 12)[0]
    movie_dur = media_dur * movie_ts // max(ref["timescale"], 1)
    _set_duration(moov, [b"mvhd"], movie_dur, (16, 24))
    _set_duration(video[1], [b"tkhd"], movie_dur, (20, 28))
    _set_duration(video[1], [b"mdia", b"mdhd"], media_dur, (16, 24))

    moov_bytes = build([[b"moov", moov]])

    def chunks():
        yield ftyp
        yield struct.pack(">I4sQ", 1, b"mdat", mdat_len + 16)
        with open(broken, "rb") as f:
            f.seek(data_start)
            left = mdat_len
            while left > 0:
                piece = f.read(min(8 << 20, left))
                if not piece:
                    break
                yield piece
                left -= len(piece)
        yield moov_bytes

    write_stream(out_path, len(ftyp) + 16 + mdat_len + len(moov_bytes), chunks())
    return {"status": "repaired", "out": out_path, "frames": n, "keyframes": len(keys),
            "seconds": round(media_dur / max(ref["timescale"], 1), 1), "audio": "dropped",
            "codec": ref["kind"]}
