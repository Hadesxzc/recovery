"""Recover from real Windows-formatted disks (built by make_vhds.ps1) and score the results
against the manifest: right name, right folder, byte-identical content, original date.

What real Windows does (and what is therefore checked):
  * Deleting a folder wipes that folder's own listing, so files that were *inside* the
    deleted folder lose their names - their contents must still come back (deep scan).
  * FAT32 short lowercase names (e.g. "song.mp3") lose their 1st letter when deleted.
  * NTFS on a disk that supports TRIM (SSDs, virtual disks) has the deleted data erased
    right away; the tool must SAY so instead of handing back zero-filled files.

    python tests/real_disks/test_real_disks.py <workdir>
"""
import hashlib
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(os.path.dirname(HERE))]

from carver import carve                      # noqa: E402
from device import Source                     # noqa: E402
from fat import ERASED, UndeleteSession       # noqa: E402

IN_LIVE_FOLDER = ["Documents/School/report.pdf", "Music/song.mp3", "Videos/clip.mp4"]
IN_DELETED_FOLDER = ["Photos/2024 Trip/IMG_0001.jpg", "Photos/2024 Trip/IMG_0002.jpg",
                     "Photos/2024 Trip/IMG_0003.jpg", "Photos/2024 Trip/Beach sunset (edited).png",
                     "Photos/DSC_0042.nef"]
FRAGMENTED = "frag/big_panorama_fragmented.jpg"
RESULTS = []


def md5f(p):
    h = hashlib.md5()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def check(kind, label, cond, detail=""):
    if kind == "must":
        RESULTS.append(bool(cond))
    tag = ("PASS" if cond else "FAIL") if kind == "must" else "INFO"
    print(f"{tag}  {label}" + (f"  ({detail})" if detail else ""))


def recover(vhd, out, list_only=False):
    src = Source(vhd)
    s = UndeleteSession(src, out, list_only=list_only, verbose=False, on_message=lambda m: None)
    named = s.run(orphans="defer")
    carved = carve(src, os.path.join(out, "carved"), verbose=False, on_chunk=s.feed if s.pending else None)
    if s.pending:
        named = s.finish()
    return named, carved


def name_matches(found, rel):
    """Exact path, or FAT32's deleted short name (1st letter replaced by '_')."""
    f, r = found.lower(), rel.lower()
    if f == r:
        return True
    fd, fn = os.path.split(f)
    rd, rn = os.path.split(r)
    return fd == rd and fn.startswith("_") and fn[1:] == rn[1:]


def main(work):
    man = json.load(open(os.path.join(work, "manifest.json")))
    files, known_mtime = man["files"], man["mtime"]
    tmp = tempfile.mkdtemp(prefix="realdisk_")
    try:
        for fs in ("FAT32", "exFAT", "NTFS"):
            # ---------------- deleted files
            vhd = os.path.join(work, f"{fs}_deleted.vhd")
            if not os.path.exists(vhd):
                check("must", f"{fs}: test disk exists", False, vhd)
                continue
            out = os.path.join(tmp, f"{fs}_del")
            named, carved = recover(vhd, out)
            got_md5 = {md5f(r["out"]) for r in named if r.get("out")} | \
                      {md5f(c["path"]) for c in carved if c.get("path")}
            trimmed = [r for r in named if r["status"] == ERASED]
            if fs == "NTFS" and trimmed:
                flagged = [rel for rel in IN_LIVE_FOLDER + IN_DELETED_FOLDER
                           if any(name_matches(r["path"], rel) and r["status"] == ERASED for r in named)]
                check("must", "NTFS deleted: data erased by TRIM is reported as erased (not as 'good')",
                      len(flagged) == len(IN_LIVE_FOLDER + IN_DELETED_FOLDER),
                      f"{len(flagged)}/{len(IN_LIVE_FOLDER + IN_DELETED_FOLDER)} flagged")
                check("must", "NTFS deleted: names, folders and dates still listed for erased files",
                      all(any(name_matches(r["path"], rel) and r.get("mtime") and abs(r["mtime"] - known_mtime) <= 2
                              for r in named) for rel in IN_LIVE_FOLDER + IN_DELETED_FOLDER))
                check("must", "NTFS deleted: no zero-filled 'recovered' files written",
                      not any(r.get("out") for r in trimmed))
                continue
            contents = [rel for rel in IN_LIVE_FOLDER + IN_DELETED_FOLDER if files[rel]["md5"] in got_md5]
            check("must", f"{fs} deleted: every deleted file's content back byte-identical",
                  len(contents) == len(IN_LIVE_FOLDER + IN_DELETED_FOLDER),
                  f"{len(contents)}/{len(IN_LIVE_FOLDER + IN_DELETED_FOLDER)}")
            named_ok = dated_ok = 0
            for rel in IN_LIVE_FOLDER:
                r = next((x for x in named if x.get("out") and name_matches(x["path"], rel)), None)
                if r and md5f(r["out"]) == files[rel]["md5"]:
                    named_ok += 1
                    dated_ok += abs(os.path.getmtime(r["out"]) - known_mtime) <= 2
            n = len(IN_LIVE_FOLDER)
            check("must", f"{fs} deleted: files in existing folders come back under their name + folder",
                  named_ok == n, f"{named_ok}/{n}")
            check("must", f"{fs} deleted: original modified date restored", dated_ok == n, f"{dated_ok}/{n}")
            check("info", f"{fs} deleted: files inside the deleted folder came back by content only",
                  True, "Windows wiped the folder listing - same for every recovery tool")
            big = files["big_panorama.jpg"]["md5"]
            check("info", f"{fs} deleted: fragmented 1.5 MB photo", True,
                  "recovered intact" if big in got_md5 else "not intact (FAT/exFAT forget the piece list on delete)")

            # ---------------- quick format
            vhd = os.path.join(work, f"{fs}_formatted.vhd")
            out = os.path.join(tmp, f"{fs}_fmt")
            named, carved = recover(vhd, out)
            got = {}
            for r in named:
                if r.get("out"):
                    got.setdefault(md5f(r["out"]), ("name", r["path"]))
            for c in carved:
                if c.get("path"):
                    got.setdefault(md5f(c["path"]), ("deep", c["path"]))
            intact = [rel for rel, v in files.items() if v["md5"] in got]
            with_names = [rel for rel, v in files.items() if v["md5"] in got and got[v["md5"]][0] == "name"]
            total = len(files)
            plain_text = {"Documents/notes.txt"}               # no header: deep scan can't find text
            must_total = total - len(plain_text)
            check("must", f"{fs} quick-formatted: files recovered byte-identical",
                  len([r for r in intact if r not in plain_text]) >= must_total - (1 if fs == "NTFS" else 0),
                  f"{len(intact)}/{total}")
            sub = [k for k in files if k.count("/") >= 2]
            sub_named = [k for k in sub if k in with_names]
            check("must" if fs != "NTFS" else "info",
                  f"{fs} quick-formatted: files in sub-folders came back WITH their names",
                  len(sub_named) == len(sub), f"{len(sub_named)}/{len(sub)}")
            missing = sorted(set(files) - set(intact))
            if missing:
                check("info", f"{fs} quick-formatted: not recovered", True, ", ".join(missing))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{sum(RESULTS)}/{len(RESULTS)} passed")
    sys.exit(0 if all(RESULTS) else 1)


if __name__ == "__main__":
    main(sys.argv[1])
