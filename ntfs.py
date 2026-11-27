"""NTFS undelete via the Master File Table (MFT), plus the USN change journal.

Every file on NTFS has a 1 KB MFT record holding its name(s), parent folder, timestamps
and the list of disk extents ("data runs") where its contents live. Deleting a file only
clears the record's "in use" flag and frees its clusters in $Bitmap, so name, folder,
dates, size and the exact (even fragmented) location usually survive until the record or
clusters are reused. Tiny files (< ~700 bytes) live inside the record itself ("resident").

Very fragmented or very large files keep part of their extent list in *extension records*
pointed to by an $ATTRIBUTE_LIST; those pieces are collected and stitched back together.

The USN journal ($Extend\\$UsnJrnl:$J) logs recent deletions. When a deleted file's MFT
record has already been reused, the journal still tells us its name, folder and when it
was deleted - useful to know what to look for in a deep scan.
"""
import struct

from diag import log

ROOT = 5
EXTEND = 11
FIRST_USER_RECORD = 24
EPOCH_DIFF = 11644473600


def filetime(ft):
    if not ft or ft < 0:
        return None
    t = ft / 10_000_000 - EPOCH_DIFF
    return t if 315532800 < t < 4102444800 else None      # 1980..2100


def decode_runs(rl, cluster_size, real_size, base):
    """NTFS runlist -> [(byte_offset or None for sparse, byte_length)], trimmed to real_size."""
    pos, lcn, out, left = 0, 0, [], real_size
    while pos < len(rl) and rl[pos] and left > 0:
        h = rl[pos]
        ls, os_ = h & 0x0F, h >> 4
        if ls == 0 or ls > 8 or os_ > 8 or pos + 1 + ls + os_ > len(rl):
            break
        length = int.from_bytes(rl[pos + 1:pos + 1 + ls], "little") * cluster_size
        if os_:
            lcn += int.from_bytes(rl[pos + 1 + ls:pos + 1 + ls + os_], "little", signed=True)
            off = base + lcn * cluster_size
            if lcn < 0:
                break
        else:
            off = None
        n = min(length, left)
        out.append((off, n))
        left -= n
        pos += 1 + ls + os_
    return out


class NtfsVolume:
    def __init__(self, src, base, boot=None):
        self.src, self.base = src, base
        bs = boot or src.read(base, 512)
        self.bps = struct.unpack_from("<H", bs, 11)[0]
        spc = bs[13]
        spc = 1 << (256 - spc) if spc > 0x80 else spc
        if not spc or self.bps not in (512, 1024, 2048, 4096):
            raise ValueError("bad NTFS boot sector")
        self.csize = self.bps * spc
        total_sectors = struct.unpack_from("<Q", bs, 40)[0]
        self.size = total_sectors * self.bps
        self.total_clusters = total_sectors // spc
        mft_lcn, mftmirr_lcn = struct.unpack_from("<QQ", bs, 48)
        cpr = struct.unpack_from("<b", bs, 64)[0]
        self.rec_size = 1 << -cpr if cpr < 0 else cpr * self.csize
        self.kind = "NTFS"
        self.label = ""
        self.user_root_entries = 1
        rec0 = self._fixup(src.read(base + mft_lcn * self.csize, self.rec_size))
        if rec0 is None:                                 # main MFT damaged: try $MFTMirr
            rec0 = self._fixup(src.read(base + mftmirr_lcn * self.csize, self.rec_size))
        if rec0 is None:
            raise ValueError("MFT record 0 is damaged")
        info = self._parse(rec0)
        self.mft_runs = self._runs_from_frags(info["frags"]) or []
        self._bitmap = None
        self._journal = None
        self._names = None

    # -------------------------------------------------------------- records
    def _fixup(self, rec):
        if len(rec) < self.rec_size or rec[:4] != b"FILE":
            return None
        usa_off, usa_cnt = struct.unpack_from("<HH", rec, 4)
        if usa_off + 2 * usa_cnt > len(rec) or usa_cnt == 0:
            return None
        rec = bytearray(rec)
        usn = rec[usa_off:usa_off + 2]
        for i in range(1, usa_cnt):
            p = i * 512 - 2
            if p + 2 > len(rec) or rec[p:p + 2] != usn:
                return None
            rec[p:p + 2] = rec[usa_off + 2 * i:usa_off + 2 * i + 2]
        return bytes(rec)

    def _parse(self, rec):
        flags = struct.unpack_from("<H", rec, 22)[0]
        info = {"in_use": bool(flags & 1), "is_dir": bool(flags & 2), "name": None, "ns": 99,
                "parent": None, "parent_seq": 0, "size": 0, "frags": [], "named_frags": {},
                "resident": None, "attr_list": False, "times": None, "vol_name": None,
                "seq": struct.unpack_from("<H", rec, 16)[0],
                "base_ref": struct.unpack_from("<Q", rec, 32)[0] & 0xFFFFFFFFFFFF}
        off = struct.unpack_from("<H", rec, 20)[0]
        guard = 0
        while off + 16 <= len(rec) and guard < 64:
            guard += 1
            atype, alen = struct.unpack_from("<II", rec, off)
            if atype == 0xFFFFFFFF or alen < 16 or off + alen > len(rec):
                break
            nonres, name_len, name_off = rec[off + 8], rec[off + 9], struct.unpack_from("<H", rec, off + 10)[0]
            aname = rec[off + name_off:off + name_off + 2 * name_len].decode("utf-16-le", "replace") if name_len else ""
            if not nonres:
                vlen, voff = struct.unpack_from("<IH", rec, off + 16)
                v = rec[off + voff:off + voff + vlen]
            if atype == 0x10 and not nonres and len(v) >= 32:
                c, m, _, a = struct.unpack_from("<QQQQ", v, 0)
                info["times"] = (filetime(c), filetime(m), filetime(a))
            elif atype == 0x20:
                info["attr_list"] = True
            elif atype == 0x30 and not nonres and len(v) >= 66:
                rank = {1: 0, 3: 0, 0: 1, 2: 2}.get(v[65], 3)       # prefer Win32 names over DOS 8.3
                if rank < info["ns"]:
                    pref = struct.unpack_from("<Q", v, 0)[0]
                    info["ns"] = rank
                    info["parent"], info["parent_seq"] = pref & 0xFFFFFFFFFFFF, pref >> 48
                    info["name"] = v[66:66 + 2 * v[64]].decode("utf-16-le", "replace")
                    if info["times"] is None:
                        c, m, _, a = struct.unpack_from("<QQQQ", v, 8)
                        info["times"] = (filetime(c), filetime(m), filetime(a))
            elif atype == 0x60 and not nonres:
                info["vol_name"] = v.decode("utf-16-le", "replace")
            elif atype == 0x80:
                if nonres:
                    start_vcn, last_vcn = struct.unpack_from("<QQ", rec, off + 16)
                    rl_off = struct.unpack_from("<H", rec, off + 32)[0]
                    real = struct.unpack_from("<Q", rec, off + 48)[0] if start_vcn == 0 else None
                    frag = (start_vcn, last_vcn, bytes(rec[off + rl_off:off + alen]), real)
                    if name_len:
                        info["named_frags"].setdefault(aname, []).append(frag)
                    else:
                        info["frags"].append(frag)
                        if real is not None:
                            info["size"] = real
                elif not name_len:
                    info["resident"] = bytes(v)
                    info["size"] = len(v)
            off += alen
        return info

    def _runs_from_frags(self, frags):
        """Join extent-list pieces (possibly from several records) into byte runs."""
        if not frags:
            return None
        frags = sorted(frags, key=lambda f: f[0])
        real = next((f[3] for f in frags if f[0] == 0 and f[3] is not None), None)
        if real is None or frags[0][0] != 0:
            return None
        runs, expect = [], 0
        for start, last, rl, _ in frags:
            if start != expect:                          # a piece of the extent list is missing
                return None
            runs += decode_runs(rl, self.csize, (last - start + 1) * self.csize, self.base)
            expect = last + 1
        out, left = [], real
        for o, n in runs:
            if left <= 0:
                break
            out.append((o, min(n, left)))
            left -= n
        return out if left <= 0 or real == 0 else None

    def records(self):
        n = 0
        for disk_off, length in self.mft_runs:
            if disk_off is None:
                n += length // self.rec_size
                continue
            for pos in range(0, length, 4 << 20):
                chunk = self.src.read(disk_off + pos, min(4 << 20, length - pos))
                for i in range(0, len(chunk) - self.rec_size + 1, self.rec_size):
                    rec = self._fixup(chunk[i:i + self.rec_size])
                    if rec is not None:
                        try:
                            yield n, self._parse(rec)
                        except (struct.error, IndexError):
                            pass
                    n += 1

    # -------------------------------------------------------------- bitmap
    def bitmap(self):
        if self._bitmap is None:
            self._bitmap = b""
            for n, info in self.records():
                if n == 6:
                    runs = self._runs_from_frags(info["frags"])
                    if runs:
                        self._bitmap = b"".join(self.src.read(o, l) if o is not None else b"\0" * l
                                                for o, l in runs)
                    break
        return self._bitmap

    def reused_clusters(self, runs, sample=4096):
        bm = self.bitmap()
        if not bm:
            return 0
        used = checked = 0
        for off, n in runs:
            if off is None:
                continue
            first = (off - self.base) // self.csize
            for c in range(first, first + (n + self.csize - 1) // self.csize):
                if checked >= sample:
                    return used
                checked += 1
                if c // 8 < len(bm) and bm[c // 8] >> (c % 8) & 1:
                    used += 1
        return used

    # -------------------------------------------------------------- walk
    def walk(self, include_live=False):
        names, parents, recs, ext_frags = {}, {}, [], {}
        self._seq, self._deleted_names = {}, set()
        journal_rec = None
        for n, info in self.records():
            self._seq[n] = (info["seq"], info["in_use"])
            if info["base_ref"]:                          # extension record: keep its extents
                for f in info["frags"]:
                    ext_frags.setdefault(info["base_ref"], []).append(f)
                for nm, fl in info["named_frags"].items():
                    ext_frags.setdefault((info["base_ref"], nm), []).extend(fl)
                continue
            if n == 3 and info["vol_name"]:
                self.label = info["vol_name"]
            if info["name"] is not None:
                names[n] = info["name"]
                parents[n] = info["parent"]
            if info["name"] == "$UsnJrnl" and info["parent"] == EXTEND:
                journal_rec = (n, info)
            if info["is_dir"] or n < FIRST_USER_RECORD or not info["name"]:
                continue
            if info["in_use"] and not include_live:
                continue
            if info["in_use"]:
                info["resident"] = info["resident"] if info["size"] < 4096 else None
            recs.append((n, info))
        self._names = (names, parents)
        if journal_rec:
            n, info = journal_rec
            frags = info["named_frags"].get("$J", []) + ext_frags.get((n, "$J"), [])
            self._journal = frags

        for n, info in recs:
            name = info["name"]
            if name.startswith("$") or (info["ns"] == 2 and "~" in name):
                continue
            path = self.path_of(n)
            size = info["size"]
            c, m, a = info["times"] or (None, None, None)
            base = {"path": path, "size": size, "ctime": c, "mtime": m, "atime": a,
                    "origin": "live" if info["in_use"] else "deleted", "mft": n}
            if not info["in_use"]:
                self._deleted_names.add((info["parent"], name.lower()))
            if info["resident"] is not None:
                yield {**base, "status": "good (stored in MFT)", "runs": [], "resident": info["resident"]}
                continue
            frags = info["frags"] + ext_frags.get(n, [])
            if info["attr_list"] and not size:
                size = next((f[3] for f in frags if f[0] == 0 and f[3] is not None), 0)
                base["size"] = size
            runs = self._runs_from_frags(frags)
            if runs:
                if info["in_use"]:
                    status = "good"
                else:
                    from fat import ERASED, looks_erased
                    reused = self.reused_clusters(runs)
                    status = "good" if not reused else f"partly overwritten ({reused} clusters reused)"
                    if looks_erased(self.src, runs, size):
                        status = ERASED
                pieces = len([r for r in runs if r[0] is not None])
                if pieces > 1:
                    status += f", {pieces} fragments"
                yield {**base, "status": status, "runs": runs}
            elif size == 0:
                yield {**base, "status": "empty", "runs": []}
            else:
                yield {**base, "status": "unrecoverable (extent list lost)", "runs": []}

    def path_of(self, n):
        names, parents = self._names
        parts, cur, depth = [], n, 0
        while cur != ROOT and depth < 64:
            if cur not in names:
                parts.append(f"_unknown_folder_{cur}")
                break
            parts.append(names[cur])
            cur = parents.get(cur)
            depth += 1
        return "/".join(reversed(parts))

    # -------------------------------------------------------------- USN journal
    def journal_deletions(self, limit=200_000):
        """Yield dicts of deletions logged in $UsnJrnl:$J (most recent journal data)."""
        if not self._journal:
            return
        frags = sorted(self._journal, key=lambda f: f[0])
        runs = []
        for start, last, rl, _ in frags:
            runs += decode_runs(rl, self.csize, (last - start + 1) * self.csize, self.base)
        count = 0
        for off, n in runs:
            if off is None:
                continue
            for pos in range(0, n, 8 << 20):
                buf = self.src.read(off + pos, min(8 << 20, n - pos))
                i = 0
                while i + 60 <= len(buf):
                    rlen, major = struct.unpack_from("<IH", buf, i)
                    if rlen == 0:
                        i = (i // 4096 + 1) * 4096 if buf[i:i + 64].count(0) == 64 else i + 8
                        continue
                    if major != 2 or rlen < 60 or rlen % 8 or i + rlen > len(buf):
                        i += 8
                        continue
                    fref, pref, _, ts, reason = struct.unpack_from("<QQqqI", buf, i + 8)
                    if reason & 0x200:                     # USN_REASON_FILE_DELETE
                        nlen, noff = struct.unpack_from("<HH", buf, i + 56)
                        name = buf[i + noff:i + noff + nlen].decode("utf-16-le", "replace")
                        attrs = struct.unpack_from("<I", buf, i + 52)[0]
                        yield {"rec": fref & 0xFFFFFFFFFFFF, "seq": fref >> 48,
                               "parent": pref & 0xFFFFFFFFFFFF, "name": name,
                               "time": filetime(ts), "is_dir": bool(attrs & 0x10)}
                        count += 1
                        if count >= limit:
                            return
                    i += rlen

    def journal_entries(self, max_entries=5000):
        """Deleted files known only from the journal (their MFT record was reused)."""
        if self._names is None:
            return
        seen, out = set(), []
        try:
            for d in self.journal_deletions():
                if d["is_dir"] or d["name"].startswith("$"):
                    continue
                key = (d["parent"], d["name"].lower())
                if key in self._deleted_names or key in seen:
                    continue                               # MFT record still has it
                cur = self._seq.get(d["rec"])
                if cur and not cur[1] and cur[0] in (d["seq"], d["seq"] + 1):
                    continue
                seen.add(key)
                folder = self.path_of(d["parent"]) if d["parent"] != ROOT else ""
                out.append({"path": f"{folder}/{d['name']}" if folder else d["name"], "size": 0,
                            "status": "name only (record reused - try deep scan)", "runs": [],
                            "origin": "journal", "mtime": d["time"], "ctime": None, "atime": None})
        except (struct.error, IndexError) as ex:
            log.warning("USN journal parse stopped: %s", ex)
        out.sort(key=lambda e: e["mtime"] or 0, reverse=True)
        yield from out[:max_entries]
