"""Clone a (possibly failing) drive to an image file, ddrescue-style.

Pass 1 copies everything that reads cleanly in big blocks and *skips* blocks that error,
so a dying drive gives up its healthy areas before it gets worse. Pass 2 goes back to the
failed blocks sector by sector with retries. Progress is kept in a map file next to the
image, so an interrupted clone continues where it stopped.

Map codes per 1 MiB block:  ? untried   + good   - failed in pass 1   x partly unreadable
"""
import json
import os

from device import BLOCK, SECTOR


def _load_map(path, size):
    try:
        with open(path, encoding="utf-8") as f:
            m = json.load(f)
        if m.get("size") == size and m.get("block") == BLOCK:
            return m
    except (OSError, ValueError):
        pass
    return {"size": size, "block": BLOCK, "status": "?" * ((size + BLOCK - 1) // BLOCK), "bad_sectors": 0}


def _save_map(path, m):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f)
    os.replace(tmp, path)


def rescue_image(src, dest, on_progress=None, should_stop=None, retries=2, on_phase=None):
    """Clone src to dest. Returns the map dict (status string + bad sector count)."""
    if src.size is None:
        raise SystemExit("Cannot determine the drive size.")
    map_path = dest + ".map.json"
    m = _load_map(map_path, src.size)
    status = list(m["status"])
    mode = "r+b" if os.path.exists(dest) else "wb"
    with open(dest, mode) as out:
        out.truncate(src.size)

        def write(off, data):
            out.seek(off)
            out.write(data)

        def progress():
            if on_progress:
                on_progress(sum(1 for s in status if s != "?") * BLOCK, src.size, status.count("-") + status.count("x"))

        # ---- pass 1: fast copy, skip errors
        if on_phase:
            on_phase("Pass 1: copying readable areas")
        for i, s in enumerate(status):
            if s != "?":
                continue
            if should_stop and should_stop():
                break
            off = i * BLOCK
            n = min(BLOCK, src.size - off)
            n_al = (n + SECTOR - 1) // SECTOR * SECTOR
            try:
                data = src.read_strict(off, n_al)
                write(off, data[:n])
                status[i] = "+"
            except OSError:
                status[i] = "-"
            if i % 64 == 0:
                m["status"] = "".join(status)
                _save_map(map_path, m)
                progress()

        # ---- pass 2: retry failed blocks sector by sector
        failed = [i for i, s in enumerate(status) if s == "-"]
        if failed and not (should_stop and should_stop()):
            if on_phase:
                on_phase(f"Pass 2: retrying {len(failed)} damaged block(s) sector by sector")
            for i in failed:
                if should_stop and should_stop():
                    break
                bad = 0
                base = i * BLOCK
                for off in range(base, min(base + BLOCK, src.size), SECTOR):
                    for attempt in range(retries + 1):
                        try:
                            write(off, src.read_strict(off, SECTOR))
                            break
                        except OSError:
                            if attempt == retries:
                                bad += 1
                status[i] = "x" if bad else "+"
                m["bad_sectors"] = m.get("bad_sectors", 0) + bad
                m["status"] = "".join(status)
                _save_map(map_path, m)
                progress()
    m["status"] = "".join(status)
    _save_map(map_path, m)
    progress()
    return m
