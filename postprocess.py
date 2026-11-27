"""After recovery: check every file actually opens, drop duplicates, restore names.

- Broken files are moved into a _broken folder so the good ones are what you see first.
- A deep-scan file identical to a quick-scan file is deleted (the named copy is kept).
- A deep-scan file found where a known deleted file used to start is renamed after it.
"""
import hashlib
import os
import shutil
import zipfile

IMAGE_EXTS = {"jpg", "png", "gif", "bmp", "webp", "tif"}
RAW_EXTS = {"cr2", "nef", "arw", "dng", "pef", "cr3"}
VIDEO_EXTS = {"mp4", "mov", "m4v", "3gp"}
ZIP_EXTS = {"zip", "docx", "xlsx", "pptx", "apk", "jar", "odt", "ods", "epub", "ooxml.zip"}


def check_file(path, ext=None):
    """Return 'ok', 'partial' or 'broken' (or 'ok' when the format can't be checked further)."""
    ext = (ext or os.path.splitext(path)[1].lstrip(".")).lower()
    try:
        with open(path, "rb") as f:
            head = f.read(64 * 1024)
        if head and head.count(0) == len(head):
            return "broken"                              # all zeros: wiped (e.g. SSD TRIM)
        if ext in IMAGE_EXTS or ext in ("jpeg", "tiff"):
            from PIL import Image, ImageFile
            ImageFile.LOAD_TRUNCATED_IMAGES = False
            try:
                with Image.open(path) as im:
                    im.load()
                return "ok"
            except OSError as e:
                return "partial" if "truncated" in str(e).lower() else "broken"
        if ext in VIDEO_EXTS:
            from videorepair import has_index, top_level
            boxes = top_level(path)
            if not boxes:
                return "broken"
            return "ok" if has_index(path) else "needs_repair"
        if ext in ZIP_EXTS:
            with zipfile.ZipFile(path) as z:
                return "ok" if z.testzip() is None else "broken"
        if ext == "pdf":
            with open(path, "rb") as f:
                f.seek(max(0, os.path.getsize(path) - 2048))
                tail = f.read()
            return "ok" if b"%%EOF" in tail and b"startxref" in tail else "broken"
        if os.path.getsize(path) == 0:
            return "broken"
        if ext in ("txt", "csv", "log", "md", "json", "xml", "html"):
            with open(path, "rb") as f:
                head = f.read(4096)
            return "broken" if head.count(0) > len(head) // 4 else "ok"
    except ImportError:
        return "ok"
    except Exception:
        return "broken"
    return "ok"


def _md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _move_to_broken(path, out_dir):
    rel = os.path.relpath(path, out_dir)
    dest = os.path.join(out_dir, "_broken", rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.move(path, dest)
    return dest


def finalize(undeleted, carved, out_dir, on_progress=None):
    """Validate, dedupe and rename in place. Returns a summary dict."""
    summary = {"ok": 0, "partial": 0, "broken": 0, "needs_repair": 0, "duplicates": 0, "renamed": 0,
               "rejoined": sum(1 for r in carved if r.get("rejoined") and r.get("path"))}
    files = [r for r in undeleted if r.get("out")] + [r for r in carved if r.get("path")]
    total = len(files)
    hashes, starts = {}, {}
    for r in undeleted:
        runs = r.get("runs") or []
        if runs and runs[0][0] is not None:
            starts[runs[0][0]] = r
    done = 0

    # 1) named (quick-scan) files: validate and remember their hashes
    for r in undeleted:
        if not r.get("out") or not os.path.exists(r["out"]):
            continue
        r["check"] = check_file(r["out"])
        hashes[_md5(r["out"])] = r
        if r["check"] == "broken":
            r["out"] = _move_to_broken(r["out"], out_dir)
        summary[r["check"]] += 1
        done += 1
        if on_progress:
            on_progress(done, total)

    # 2) carved files: drop duplicates, restore names, validate
    for r in carved:
        p = r.get("path")
        if not p or not os.path.exists(p):
            continue
        done += 1
        if on_progress:
            on_progress(done, total)
        digest = _md5(p)
        if digest in hashes:
            os.remove(p)
            r["duplicate_of"] = hashes[digest].get("out") or hashes[digest].get("path")
            r["path"] = None
            summary["duplicates"] += 1
            continue
        hashes[digest] = r
        known = starts.get(r["offset"])
        if known:
            stem, ext = os.path.splitext(os.path.basename(known["path"]))
            new = os.path.join(os.path.dirname(p), f"{stem}__deep{ext or '.' + r['ext']}")
            n = 1
            while os.path.exists(new):
                new = os.path.join(os.path.dirname(p), f"{stem}__deep ({n}){ext}")
                n += 1
            os.replace(p, new)
            r["path"], r["restored_name"] = new, known["path"]
            summary["renamed"] += 1
            p = new
        r["check"] = check_file(p, r["ext"])
        if r.get("partial") and r["check"] == "ok":
            r["check"] = "partial"
        if r["check"] == "broken":
            r["path"] = _move_to_broken(p, out_dir)
        summary[r["check"]] += 1
    return summary
