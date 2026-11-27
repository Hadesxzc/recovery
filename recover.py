#!/usr/bin/env python3
"""Deleted-file recovery for thumb drives, SD cards, HDDs and disk images.

  recovery                                     interactive menu (easiest)
  recovery drives                              list drives
  recovery health   E:                         drive health / SSD / BitLocker check
  recovery image    E: D:\\backup\\usb.img      rescue-clone the drive (resumable)
  recovery undelete E: --out D:\\recovered     FAT/exFAT/NTFS: names, folders, dates
  recovery undelete E: --list                  just show what is recoverable
  recovery undelete E: --formatted             also rebuild folders after a format
  recovery carve    E: --out D:\\recovered     any filesystem / formatted drives
  recovery carve    E: --out D:\\recovered --resume   continue a paused scan
  recovery auto     E: --out D:\\recovered     undelete + carve in one pass over the drive
  recovery partitions PhysicalDrive2 [--deep]  find lost / deleted / RAW partitions
  recovery partitions PhysicalDrive2 --recover 1 --out D:\\rec   copy everything off one
  recovery shadows  C: [--out D:\\rec]          files kept in Windows "Previous Versions"
  recovery repair-video broken.mp4 --reference good.mp4   rebuild a cut-off video's index

SOURCE may be a drive letter (E:), a physical disk (PhysicalDrive2) or an image file.
The source is only ever opened read-only. Run from an Administrator terminal for drives.
"""
import argparse
import csv
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from diag import VERSION, setup_logging, write_report as write_crash   # noqa: E402
from device import Source, normalize_source   # noqa: E402
from carver import carve, TYPE_NAMES, _fmt_bytes  # noqa: E402
from fat import UndeleteSession                # noqa: E402
from outputs import OutputFull, output_problem  # noqa: E402

REPORT_FIELDS = ["volume", "path", "size", "status", "check", "out", "origin", "offset", "ext",
                 "restored_name", "rejoined"]


def list_drives():
    if sys.platform != "win32":
        print("On Linux/macOS use `lsblk` or `diskutil list`, then pass /dev/sdX or /dev/diskN.")
        return
    from ui import get_drives, get_physical_disks
    print(f"  {'Drive':<6} {'Type':<10} {'Size':>10}  {'FS':<6} Label")
    for d in get_drives():
        size = _fmt_bytes(d["size"]) if d["size"] else "-"
        print(f"  {d['letter']:<6} {d['kind']:<10} {size:>10}  {d['fs']:<6} {d['label']}")
    disks = get_physical_disks()
    if disks:
        print(f"\n  {'Disk':<16} {'Size':>10}  {'Bus':<6} Model")
        for d in disks:
            print(f"  PhysicalDrive{d['number']:<3} {_fmt_bytes(d['size']):>10}  {d['bus']:<6} {d['model']}")


def guard_output(source, out):
    problem = output_problem(normalize_source(source), out)
    if problem:
        raise SystemExit("Refusing: " + problem)


def write_report(out, rows, fields=REPORT_FIELDS):
    if not rows:
        return None
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, f"report_{time.strftime('%Y%m%d_%H%M%S')}.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return path


def cmd_health(a):
    from health import drive_health
    h = drive_health(a.source)
    for k, v in h["info"].items():
        print(f"  {k:<12} {v}")
    for w in h["warnings"]:
        print(f"  WARNING: {w}")
    for t in h["tips"]:
        print(f"  note: {t}")
    if not h["info"]:
        print("  No health information available for this source.")


def cmd_image(a):
    from rescue import rescue_image
    guard_output(a.source, a.dest)
    src = Source(a.source)
    t0 = time.time()

    def prog(done, total, bad):
        rate = done / max(time.time() - t0, 1e-6)
        print(f"  {100 * done / total:5.1f}%  {_fmt_bytes(rate)}/s  bad blocks: {bad}   ", end="\r")

    m = rescue_image(src, a.dest, on_progress=prog, on_phase=lambda p: print(f"\n  {p}"))
    print(f"\n  wrote {_fmt_bytes(src.size)} to {a.dest}; unreadable sectors: {m.get('bad_sectors', 0)}")


def _progress_printer(label):
    last, t0 = [0.0], time.time()

    def progress(done, total):
        if time.time() - last[0] > 5:
            last[0] = time.time()
            frac = done / max(total, 1)
            eta = (time.time() - t0) * (1 - frac) / max(frac, 1e-6)
            print(f"  ... {label} {100 * frac:5.1f}%  ETA {int(eta // 60)}m{int(eta % 60):02d}s", flush=True)
    return progress


def run_scan(a, src):
    """undelete / carve / auto. 'auto' reads the drive once for both folder search and carving."""
    list_only = getattr(a, "list", False)
    session = UndeleteSession(src, a.out, list_only=list_only)
    named, carved = [], []
    one_pass = a.cmd == "auto"
    if a.cmd in ("undelete", "auto"):
        print("== Quick scan (filesystem) ==")
        formatted = True if getattr(a, "formatted", False) else "auto"
        named = session.run(formatted=formatted, orphans="defer" if one_pass else "scan",
                            on_progress=_progress_printer("folder search"))
        if session.pending:
            print("  root folder is empty - folder search will run during the deep scan (one pass)")
    if a.cmd in ("carve", "auto"):
        print("== Deep scan (raw signatures) ==")
        types = set(a.types.split(",")) if a.types else None
        print(f"  types: {', '.join(sorted(types or TYPE_NAMES))}")
        out = os.path.join(a.out, "carved")
        try:
            carved = carve(src, out, types=types, align=a.align, resume=a.resume, partial=not a.no_partial,
                           on_chunk=session.feed if session.pending else None)
        except KeyboardInterrupt:
            raise SystemExit("\n  Paused. Re-run the same command with --resume to continue.")
        print(f"\n  {len(carved)} files carved -> {out}")
        if session.pending:
            print("== Rebuilding folders found during the deep scan ==")
            named = session.finish()
    ok = sum(1 for r in named if r["runs"] or "resident" in r)
    if named:
        print(f"\n  {len(named)} deleted entries found, {ok} with recoverable data")
    if not list_only:
        finish(a, named, carved)


def finish(a, named, carved):
    from postprocess import finalize
    s = finalize(named, carved, a.out)
    print(f"  checked: {s['ok']} ok, {s['partial']} partial, {s['broken']} broken (moved to _broken), "
          f"{s['needs_repair']} videos need repair, {s['duplicates']} duplicates removed, "
          f"{s['renamed']} names restored, {s['rejoined']} split photos rejoined")
    path = write_report(a.out, [r for r in named if r.get("out")] + carved)
    if path:
        print(f"  report: {path}")
    if s["needs_repair"]:
        print("  Videos without an index can be repaired: recovery repair-video <file> --reference <good video>")


def cmd_partitions(a):
    from partitions import scan_partitions
    src = Source(a.source)
    print(f"Searching {src.path} for partitions ({'deep - every sector' if a.deep else 'quick'})...")
    found = scan_partitions(src, deep=a.deep, on_progress=_progress_printer("search"))
    if not found:
        print("  Nothing found." + ("" if a.deep else " Try --deep."))
        return
    print(f"\n  {'#':>2}  {'Start':>10}  {'FS':<6} {'Size':>10}  {'Status':<9} Label / found by")
    for i, v in enumerate(found, 1):
        status = "in table" if v["in_table"] else "LOST"
        print(f"  {i:>2}  {_fmt_bytes(v['start']):>10}  {v['fs']:<6} {_fmt_bytes(v['size']):>10}  "
              f"{status:<9} {v['label'] or '-'} ({v['found_by']})")
    if a.recover:
        v = found[a.recover - 1]
        guard_output(a.source, a.out)
        print(f"\nCopying every file (live and deleted) from partition {a.recover} to {a.out} ...")
        s = UndeleteSession(src, a.out, include_live=True, volumes=[(v["start"], v["fs_raw"], v["boot"])])
        named = s.run(on_progress=_progress_printer("folder search"))
        finish(a, named, [])


def cmd_shadows(a):
    from shadow import copy_out, list_shadows, missing_files
    shadows = list_shadows(a.source)
    if not shadows:
        print("  No shadow copies found for this drive (or not running as Administrator).")
        return
    for i, s in enumerate(shadows, 1):
        print(f"  {i}. {s['created']}  {s['device']}")
    s = shadows[(a.pick or 1) - 1]
    print(f"\nLooking for files in the {s['created']} snapshot that are gone now (folder: {a.subdir or 'whole drive'})...")
    files = list(missing_files(s["device"], a.source, subdir=a.subdir, include_changed=a.changed))
    for f in files[:50]:
        print(f"  [{f['kind']}] {_fmt_bytes(f['size']):>10}  {f['path']}")
    if len(files) > 50:
        print(f"  ... and {len(files) - 50} more")
    print(f"  {len(files)} file(s)")
    if a.out and files:
        guard_output(a.source, a.out)
        for f in files:
            copy_out(s["device"], f["path"], a.out, label=f"snapshot_{s['created'][:10]}")
        print(f"  copied to {a.out}")


def cmd_repair(a):
    from videorepair import repair
    targets = []
    for p in a.broken:
        if os.path.isdir(p):
            targets += [os.path.join(p, n) for n in sorted(os.listdir(p))
                        if n.lower().endswith((".mp4", ".mov", ".m4v", ".3gp"))]
        else:
            targets.append(p)
    for t in targets:
        out = a.out if a.out and len(targets) == 1 else os.path.splitext(t)[0] + "_repaired.mp4"
        try:
            r = repair(t, a.reference, out)
            if r["status"] == "repaired":
                print(f"  OK   {os.path.basename(t)} -> {r['out']}  ({r['frames']} frames, "
                      f"{r['seconds']}s, {r['codec']}, audio {r['audio']})")
            else:
                print(f"  --   {os.path.basename(t)}: {r['status']}")
        except ValueError as e:
            print(f"  FAIL {os.path.basename(t)}: {e}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"recovery {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("drives", help="list drives and physical disks")
    s = sub.add_parser("health", help="drive health, SSD/TRIM and BitLocker check")
    s.add_argument("source")

    s = sub.add_parser("image", help="rescue-clone a drive to an image file (resumable)")
    s.add_argument("source")
    s.add_argument("dest")

    s = sub.add_parser("undelete", help="recover deleted files with names (FAT/exFAT/NTFS)")
    s.add_argument("source")
    s.add_argument("--out", default="recovered")
    s.add_argument("--list", action="store_true", help="only list, write nothing")
    s.add_argument("--formatted", action="store_true",
                   help="always search for folders left after a format (automatic when root is empty)")

    for name in ("carve", "auto"):
        s = sub.add_parser(name, help="signature carving" if name == "carve" else
                           "undelete + carve, reading the drive once")
        s.add_argument("source")
        s.add_argument("--out", default="recovered")
        s.add_argument("--types", help=f"comma list from: {','.join(TYPE_NAMES)}")
        s.add_argument("--align", type=int, default=512,
                       help="only look for files starting at multiples of this (default 512)")
        s.add_argument("--resume", action="store_true", help="continue a paused scan in --out")
        s.add_argument("--no-partial", action="store_true", help="skip photos/videos that are cut off")
        s.add_argument("--formatted", action="store_true", help=argparse.SUPPRESS)

    s = sub.add_parser("partitions", help="find lost, deleted or RAW partitions")
    s.add_argument("source")
    s.add_argument("--deep", action="store_true", help="check every sector (slow, thorough)")
    s.add_argument("--recover", type=int, help="copy all files from partition number N")
    s.add_argument("--out", default="recovered")

    s = sub.add_parser("shadows", help="recover files from Windows shadow copies (Previous Versions)")
    s.add_argument("source")
    s.add_argument("--pick", type=int, help="snapshot number (default: newest)")
    s.add_argument("--subdir", default="Users", help="folder to search (default Users; '' = whole drive)")
    s.add_argument("--changed", action="store_true", help="also list files that changed since")
    s.add_argument("--out", help="copy the files here")

    s = sub.add_parser("repair-video", help="rebuild the index of cut-off MP4/MOV videos")
    s.add_argument("broken", nargs="+", help="broken video file(s) or a folder of them")
    s.add_argument("--reference", required=True, help="a good video from the same phone/camera")
    s.add_argument("--out", help="output file (single input only)")

    log_path = setup_logging()
    if len(sys.argv) == 1:
        import ui
        ui.main()
        return
    a = p.parse_args()
    try:
        if a.cmd == "drives":
            list_drives()
        elif a.cmd == "health":
            cmd_health(a)
        elif a.cmd == "image":
            cmd_image(a)
        elif a.cmd == "partitions":
            cmd_partitions(a)
        elif a.cmd == "shadows":
            cmd_shadows(a)
        elif a.cmd == "repair-video":
            cmd_repair(a)
        else:
            if not getattr(a, "list", False):
                guard_output(a.source, a.out)
            src = Source(a.source)
            print(f"Source: {src.path}  ({_fmt_bytes(src.size) if src.size else 'unknown size'})")
            run_scan(a, src)
            if src.bad_sectors:
                print(f"  WARNING: {src.bad_sectors} unreadable sectors - the drive may be failing; clone it first.")
    except OutputFull as e:
        raise SystemExit(f"\n  Stopped: {e}")
    except (SystemExit, KeyboardInterrupt):
        raise
    except Exception as e:
        report = write_crash(e, " ".join(sys.argv[1:]))
        raise SystemExit(f"\n  Unexpected error: {e.__class__.__name__}: {e}\n"
                         f"  A diagnostic report was saved to {report}\n  Log: {log_path}")


if __name__ == "__main__":
    main()
