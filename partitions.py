"""Find lost or damaged partitions.

Typical cases this fixes:
  * The partition table was wiped or overwritten (drive shows as "not initialized").
  * Windows says "You need to format the disk" / the drive shows as RAW because the
    main boot sector is damaged - FAT32, exFAT and NTFS all keep a backup copy.
  * A partition was deleted and a new, smaller one created over the start of the disk.

How: every FAT/exFAT/NTFS volume starts with a boot sector ending in 55 AA. We look for
those (and their backups) and check each one really leads to a readable filesystem.
Quick search checks the usual partition start positions (every 1 MiB, plus sector 63);
deep search reads the whole disk and checks every sector.
"""
import struct

from fat import _fs_type, find_volumes, open_volume

MIB = 1 << 20


def _candidate_starts(found_at, bs, fs):
    """Where a volume could start, given a boot sector found at `found_at`."""
    bps = struct.unpack_from("<H", bs, 11)[0] if fs != "exFAT" else 1 << bs[108]
    starts = [(found_at, "boot sector")]
    if fs == "FAT" and struct.unpack_from("<H", bs, 22)[0] == 0:       # FAT32 backup at sector 6
        bk = struct.unpack_from("<H", bs, 50)[0] or 6
        starts.append((found_at - bk * bps, "backup boot sector"))
    elif fs == "exFAT":
        starts.append((found_at - 12 * bps, "backup boot sector"))
    elif fs == "NTFS":
        total = struct.unpack_from("<Q", bs, 40)[0]
        starts.append((found_at - total * bps, "backup boot sector (end of volume)"))
    return [(s, how) for s, how in starts if s >= 0]


def _validate(src, start, fs, bs):
    """Open the volume with this boot sector and check its structures make sense."""
    vol = open_volume(src, start, fs, bs)
    if vol is None:
        return None
    try:
        if fs == "FAT":
            media = bs[21]
            if vol.clusters < 1 or (vol.fat(0) & 0xFF) != media:
                return None
        elif fs == "exFAT":
            if vol.fat(0) != 0xFFFFFFF8 or vol.clusters < 1:
                return None
        elif fs == "NTFS":
            if not vol.mft_runs:
                return None
        if src.size and start + getattr(vol, "size", 0) > src.size + MIB:
            return None
    except Exception:
        return None
    return vol


def _describe(vol, start, fs, bs, how):
    label = getattr(vol, "label", "") or ""
    if fs == "NTFS" and not label:
        try:
            for n, info in vol.records():
                if n == 3:
                    label = info.get("vol_name") or ""
                    break
        except Exception:
            pass
    return {"start": start, "fs": vol.kind, "fs_raw": fs, "size": getattr(vol, "size", 0),
            "label": label, "found_by": how, "boot": bs}


def scan_partitions(src, deep=False, on_progress=None, should_stop=None):
    """Return a list of volumes found on the disk/image, each marked in_table True/False."""
    found, seen_starts = [], set()
    in_table = {off for off, fs, bs in find_volumes(src) if bs}

    def consider(pos, sector):
        fs = _fs_type(sector)
        if not fs:
            return
        for start, how in _candidate_starts(pos, sector, fs):
            if start in seen_starts:
                continue
            vol = _validate(src, start, fs, sector)
            if vol is None:
                continue
            seen_starts.add(start)
            found.append(_describe(vol, start, fs, sector, how))

    size = src.size or 0
    if deep:
        step = 16 * MIB
        for pos in range(0, size, step):
            if should_stop and should_stop():
                break
            data = src.read(pos, min(step, size - pos))
            i = data.find(b"\x55\xaa")
            while i >= 0:
                if i % 512 == 510:
                    consider(pos + i - 510, data[i - 510:i + 2])
                i = data.find(b"\x55\xaa", i + 1)
            if on_progress:
                on_progress(min(pos + step, size), size)
    else:
        offsets = {63 * 512, 63 * 512 + 6 * 512, 63 * 512 + 12 * 512}
        for m in range(0, size, MIB):
            offsets.update((m, m + 6 * 512, m + 12 * 512, m + 12 * 4096, m - 512))
        offsets = sorted(o for o in offsets if 0 <= o < size)
        read = getattr(src, "read_small", src.read)
        for k, o in enumerate(offsets):
            if should_stop and should_stop():
                break
            consider(o, read(o, 512))
            if on_progress and k % 256 == 0:
                on_progress(k, len(offsets))
        if on_progress:
            on_progress(len(offsets), len(offsets))
    for v in found:
        v["in_table"] = v["start"] in in_table
    # a backup-derived volume that duplicates a boot-sector one is the same volume
    found.sort(key=lambda v: (v["start"], v["found_by"] != "boot sector"))
    return found
