"""Interactive terminal UI for the recovery tool. Started by `recovery` with no arguments."""
import ctypes
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import Counter

from rich import box
from rich.align import Align
from rich.console import Console, Group
from rich.panel import Panel
from rich.progress import (BarColumn, DownloadColumn, Progress, SpinnerColumn, TextColumn,
                           TimeElapsedColumn, TimeRemainingColumn, TransferSpeedColumn)
from rich.prompt import Confirm, Prompt
from rich.columns import Columns
from rich.padding import Padding
from rich.table import Table
from rich.text import Text

from theme import (ACCENT, ACCENT2, MUTED, OK, WARN, badges, card_grid, chip_row, drive_card,
                   kv_table, logo, option_menu, section, set_card_width, stepper, term_width)

from carver import STATE_FILE, TYPE_NAMES, _fmt_bytes, carve, extract
from device import Source, normalize_source
from diag import VERSION, log, write_report as write_crash
from fat import UndeleteSession, _read_runs, entry_dest, write_entry
from health import WHY_NOTHING, drive_health
from outputs import OutputFull, output_problem
from postprocess import finalize
from rescue import rescue_image

def _enable_vt():
    """The classic PowerShell/cmd window starts without ANSI colour support, which makes
    rich fall back to 16 colours. Switch it on (Windows 10+) so the full palette works."""
    if os.name != "nt":
        return False
    try:
        k32 = ctypes.windll.kernel32
        ok = True
        for std in (-11, -12):                      # stdout, stderr
            h = k32.GetStdHandle(std)
            mode = ctypes.c_uint32()
            if not k32.GetConsoleMode(h, ctypes.byref(mode)):
                ok = False
                continue
            if not k32.SetConsoleMode(h, mode.value | 0x0004):   # ENABLE_VIRTUAL_TERMINAL_PROCESSING
                ok = False
        k32.SetConsoleOutputCP(65001)
        return ok
    except Exception:
        return False


console = Console(color_system="truecolor", legacy_windows=False) if _enable_vt() else Console()
RECOVERED_ROOT = os.path.join(os.path.expanduser("~"), "Recovered")

BANNER = r"""
 ____
|  _ \ ___  ___ _____   _____ _ __ _   _
| |_) / _ \/ __/ _ \ \ / / _ \ '__| | | |
|  _ <  __/ (_| (_) \ V /  __/ |  | |_| |
|_| \_\___|\___\___/ \_/ \___|_|   \__, |
                                   |___/
"""

MODES = [
    ("browse",     "Browse & pick",   "Scan without saving, preview files, then recover only the ones you tick."),
    ("quick",      "Quick scan",      "Deleted files with original names, folders and dates (FAT, exFAT, NTFS). "
                                      "Also rebuilds folders after a quick format."),
    ("deep",       "Deep scan",       "Search raw data for photos, RAW, videos, music, documents, archives. "
                                      "Any filesystem, even formatted. Can be paused and resumed."),
    ("full",       "Full scan",       "Quick + deep scan in a single pass over the drive. Best chance of "
                                      "getting everything back."),
    ("partitions", "Lost partitions", "Drive shows as RAW, 'needs formatting', or a partition disappeared? "
                                      "Find it and copy everything off."),
    ("shadows",    "Previous versions", "Windows snapshots (NTFS, usually C:) - perfect copies of files deleted "
                                        "after the snapshot."),
    ("image",      "Clone drive",     "Copy the drive to an image file, skipping bad spots first. "
                                      "Do this first if the drive is failing."),
]
MODE_NAMES = {m: n for m, n, _ in MODES}

TYPE_GROUPS = {
    "photos":    ["jpg", "png", "gif", "bmp", "raw", "mp4"],
    "documents": ["pdf", "zip", "office", "sqlite"],
    "videos":    ["mp4", "riff", "mkv"],
    "audio":     ["mp3", "mp4", "riff"],
    "archives":  ["zip", "rar", "7z"],
}
FS_QUICK = ("FAT", "FAT32", "FAT16", "FAT12", "EXFAT", "NTFS", "IMAGE", "DISK", "RAW", "RAW?")


# ------------------------------------------------------------------ helpers

def is_admin():
    if sys.platform != "win32":
        return os.geteuid() == 0
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin():
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recover.py")
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, f'"{script}"',
                                             os.getcwd(), 1)
    return rc > 32


def get_drives():
    if sys.platform != "win32":
        return []
    k32 = ctypes.windll.kernel32
    kinds = {2: "Removable", 3: "Fixed", 4: "Network", 5: "CD-ROM", 6: "RAM disk"}
    mask, drives = k32.GetLogicalDrives(), []
    for i in range(26):
        if not mask & (1 << i):
            continue
        root = f"{chr(65 + i)}:\\"
        kind = kinds.get(k32.GetDriveTypeW(root), "Unknown")
        if kind in ("Network", "CD-ROM"):
            continue
        label, fs = ctypes.create_unicode_buffer(261), ctypes.create_unicode_buffer(261)
        k32.GetVolumeInformationW(root, label, 261, None, None, None, fs, 261)
        total, free = ctypes.c_ulonglong(0), ctypes.c_ulonglong(0)
        k32.GetDiskFreeSpaceExW(root, None, ctypes.byref(total), ctypes.byref(free))
        drives.append({"letter": root[:2], "kind": kind, "fs": fs.value or "RAW",
                       "label": label.value, "size": total.value, "free": free.value})
    return drives


def get_physical_disks():
    if sys.platform != "win32":
        return []
    ps = ("@(Get-Disk | Sort-Object Number | ForEach-Object { [pscustomobject]@{ number = $_.Number; "
          "model = $_.FriendlyName; size = [int64]$_.Size; bus = [string]$_.BusType; "
          "style = [string]$_.PartitionStyle } }) | ConvertTo-Json -Compress")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        data = json.loads(out) if out else []
        return data if isinstance(data, list) else [data]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []


def drive_table(drives):
    t = Table(box=box.ROUNDED, header_style="bold cyan", expand=True)
    for col, kw in (("#", {"justify": "right", "style": "bold"}), ("Drive", {}), ("Type", {}),
                    ("Filesystem", {}), ("Label", {}), ("Size", {"justify": "right"}),
                    ("Quick scan", {"justify": "center"})):
        t.add_column(col, **kw)
    for i, d in enumerate(drives, 1):
        fsu = d["fs"].upper()
        support = "[green]yes[/]" if fsu in FS_QUICK else "[yellow]deep only[/]"
        fs = "[red]RAW (damaged?)[/]" if fsu.startswith("RAW") else d["fs"]
        t.add_row(str(i), f"[bold]{d['letter']}[/]",
                  f"[magenta]{d['kind']}[/]" if d["kind"] == "Removable" else d["kind"],
                  fs, d["label"] or "[dim]-[/]", _fmt_bytes(d["size"]) if d["size"] else "-", support)
    return t


def header(subtitle="", step=None):
    console.width = term_width()                 # fit the window: no clipped edges, no wrapping
    console.clear()
    admin = is_admin()
    tall = shutil.get_terminal_size((100, 40)).lines >= 42
    status = badges([(f"v{VERSION}", ACCENT2),
                     ("ADMINISTRATOR" if admin else "LIMITED - NOT ADMIN", OK if admin else WARN),
                     ("READ-ONLY · YOUR DRIVE IS NEVER WRITTEN TO" if console.width >= 96 else "READ-ONLY",
                      "#8fa3c0")])
    tagline = Align.center(Text("Bring back deleted files from USB drives, SD cards and disks", style=MUTED))
    if tall:
        top = Group(Text(""), logo(console.width - 4), Text(""), tagline, Text(""), status, Text(""))
    else:                                         # short window: same big logo, less spacing
        top = Group(logo(console.width - 4), tagline, status)
    console.print(Panel(top, box=box.ROUNDED, border_style="#3a4357", padding=(0, 1)))
    if step:
        console.print(stepper(step))
        console.print()
    if subtitle:
        console.print(Padding(section(subtitle), (0, 1)))
        console.print()


def ask(prompt, **kw):
    return Prompt.ask(f" [bold {ACCENT}]›[/] {prompt}", **kw)


def status_style(status):
    s = status or ""
    if s.startswith("good") or s == "ok":
        return "green"
    if s.startswith("partly") or s in ("partial", "needs_repair"):
        return "yellow"
    if s == "empty" or s.startswith("name only"):
        return "dim"
    return "red"


def find_unfinished(source_path):
    hits = []
    for state in glob.glob(os.path.join(RECOVERED_ROOT, "*", "carved", STATE_FILE)):
        try:
            with open(state, encoding="utf-8") as f:
                st = json.load(f)
        except (OSError, ValueError):
            continue
        if st.get("source") == source_path and not st.get("done") and st.get("size"):
            hits.append((os.path.dirname(os.path.dirname(state)), st))
    return sorted(hits, key=lambda h: os.path.getmtime(h[0]), reverse=True)


def pause():
    Prompt.ask("[dim]Press Enter to continue[/]", default="", show_default=False)


# ------------------------------------------------------------------ steps

def choose_source():
    while True:
        header("Choose the drive that had your files", step=1)
        drives = get_drives()
        sysd = os.environ.get("SystemDrive", "C:").upper()
        if drives:
            set_card_width(console.width)
            cards = [drive_card(i, d, _fmt_bytes, d["fs"].upper() in FS_QUICK, d["letter"].upper() == sysd)
                     for i, d in enumerate(drives, 1)]
            console.print(Padding(card_grid(cards, console.width), (0, 1)))
        else:
            console.print(Padding(Text("No drives found.", style=WARN), (0, 2)))
        console.print()
        console.print(Padding(section("More options"), (0, 1)))
        console.print(Padding(chip_row([("P", "Physical disks"), ("F", "Disk image file"),
                                        ("V", "Repair videos"), ("R", "Refresh"), ("Q", "Quit")]), (1, 2)))
        choice = ask("Type a drive number or a letter").strip().lower()
        if choice == "q":
            return None
        if choice == "r":
            continue
        if choice == "v":
            run_video_repair()
            continue
        if choice == "f":
            path = Prompt.ask("Path to image file").strip().strip('"')
            if os.path.isfile(path):
                return {"source": path, "name": os.path.splitext(os.path.basename(path))[0], "fs": "image"}
            console.print("[red]File not found.[/]")
            time.sleep(1.2)
            continue
        if choice == "p":
            src = choose_physical()
            if src:
                return src
            continue
        if choice.isdigit() and 1 <= int(choice) <= len(drives):
            d = drives[int(choice) - 1]
            src = {"source": d["letter"], "name": d["label"] or d["letter"].rstrip(":"), "fs": d["fs"]}
            if not show_health(src):
                continue
            return src
        console.print("[red]Invalid choice.[/]")
        time.sleep(1)


def choose_physical():
    with console.status("Listing physical disks..."):
        disks = get_physical_disks()
    if not disks:
        n = Prompt.ask("PhysicalDrive number")
        return {"source": f"PhysicalDrive{n}", "name": f"Disk{n}", "fs": "disk"} if n.isdigit() else None
    t = Table(box=box.ROUNDED, header_style="bold cyan", expand=True)
    for c in ("Disk", "Model", "Bus", "Size", "Partition table"):
        t.add_column(c)
    for d in disks:
        t.add_row(str(d["number"]), d["model"] or "?", d["bus"] or "?", _fmt_bytes(d["size"] or 0),
                  "[red]none / RAW[/]" if d["style"] in ("RAW", "0") else d["style"])
    console.print(t)
    n = Prompt.ask("Disk number (Enter to go back)", default="", show_default=False)
    if not n.isdigit():
        return None
    return {"source": f"PhysicalDrive{n}", "name": f"Disk{n}", "fs": "disk"}


def show_health(src):
    with console.status("Checking drive health..."):
        h = drive_health(src["source"])
    info = h["info"]
    if info:
        console.print(f"  [dim]{info.get('Model') or 'Drive'} · {info.get('Bus') or '?'} · "
                      f"{info.get('Media') or '?'} · health: {info.get('Health') or 'unknown'}[/]")
    for t in h["tips"]:
        console.print(f"  [cyan]i[/] {t}")
    if src["fs"].upper().startswith("RAW"):
        console.print(Panel("Windows can't read this drive's filesystem (it shows as RAW). "
                            "[bold]Don't format it.[/] Choose [bold]Quick scan[/] (it reads the backup boot "
                            "sector) or [bold]Lost partitions[/].", border_style="yellow"))
    if h["warnings"]:
        console.print(Panel("\n".join(f"• {w}" for w in h["warnings"]), title="Before you start",
                            border_style="yellow"))
        return Confirm.ask("Continue with this drive?", default=True)
    if info:
        time.sleep(0.8)
    return True


def choose_mode(src):
    header(f"How should I search {src['source']}?", step=2)
    fsu = src["fs"].upper()
    default, note = "1", None
    if fsu == "DISK":
        default, note = "5", (ACCENT, "Whole physical disk selected - 'Lost partitions' is usually the right choice.")
    elif fsu not in FS_QUICK:
        default, note = "3", (WARN, f"{src['fs']} drive: Quick scan isn't supported here, so Deep scan is suggested.")
    console.print(Padding(option_menu([(name, desc) for _, name, desc in MODES], default), (0, 1)))
    if note:
        console.print(Padding(Text(f"● {note[1]}", style=note[0]), (1, 2)))
    console.print()
    c = ask("Choose an option", choices=[str(i) for i in range(1, len(MODES) + 1)], default=default)
    return MODES[int(c) - 1][0]


def choose_types():
    console.print("\n  File types: [bold]all[/], or groups [cyan]photos, documents, videos, audio, archives[/],"
                  f"\n  or exact types [cyan]{', '.join(TYPE_NAMES)}[/] (comma separated)")
    raw = Prompt.ask("Look for", default="all").lower().replace(" ", "")
    if raw in ("", "all"):
        return None
    types = set()
    for part in raw.split(","):
        types.update(TYPE_GROUPS.get(part, [part] if part in TYPE_NAMES else []))
    return types or None


def choose_output(src, mode, step="Step 3"):
    header("Where should the recovered files go?", step=3)
    console.print(Padding(Text("Pick a folder on a DIFFERENT drive than the one you're recovering from - "
                               "saving onto it could overwrite the very files you want back.", style=MUTED),
                          (0, 2)))
    console.print()
    stamp = time.strftime("%Y-%m-%d_%H%M")
    safe = "".join(ch if ch.isalnum() else "_" for ch in src["name"])
    default = os.path.join(RECOVERED_ROOT, f"{safe}_{stamp}" + (".img" if mode == "image" else ""))
    while True:
        out = ask("Save to", default=default).strip().strip('"')
        problem = output_problem(normalize_source(src["source"]), out)
        if problem:
            console.print(f"[red]{problem}[/]")
            continue
        return out


def confirm(src, mode, out, types, resuming=False):
    header("Check everything, then start", step=4)
    rows = [("Drive", f"[bold white]{src['source']}[/]  [{MUTED}]{src['fs']}[/]"),
            ("Task", f"[bold white]{MODE_NAMES[mode]}[/]" + (f"  [{WARN}]resuming[/]" if resuming else ""))]
    if mode in ("deep", "full", "browse"):
        rows.append(("Looking for", ", ".join(sorted(types)) if types else "all supported file types"))
    if out:
        rows.append(("Save to", out))
    rows.append(("Safety", f"[{OK}]● read-only - nothing is written to {src['source']}[/]"))
    if mode in ("deep", "full"):
        rows.append(("Tip", f"[{MUTED}]Ctrl+C pauses the scan - you can resume it later[/]"))
    console.print(Padding(Panel(kv_table(rows), title=Text(" READY ", style=f"bold #0b0f17 on {OK}"),
                                title_align="left", border_style=OK, box=box.ROUNDED, padding=(1, 2)), (0, 1)))
    console.print()
    return Confirm.ask(f" [bold {ACCENT}]›[/] Start now?", default=True)


# ------------------------------------------------------------------ runners

def _counts_progress():
    return Progress(SpinnerColumn(style="cyan"), TextColumn("[bold]{task.description}"),
                    BarColumn(bar_width=30), TextColumn("{task.fields[extra]}"), TimeRemainingColumn(),
                    TextColumn("[green]{task.fields[good]} recoverable[/]  "
                               "[yellow]{task.fields[partial]} partial[/]  [red]{task.fields[lost]} lost[/]"),
                    console=console, transient=True)


def make_session(src, out, list_only, prog, task, counts, root=None, include_live=False, volumes=None):
    def on_entry(e):
        s = e["status"]
        kind = "good" if s.startswith("good") else "partial" if s.startswith("partly") else \
               "empty" if s == "empty" else "lost"
        counts[kind] += 1
        if root:
            e["root"] = root
        prog.update(task, good=counts["good"], partial=counts["partial"], lost=counts["lost"])
        if not list_only and kind != "empty":
            tag = {"formatted": " [dim](after format)[/]", "formatted+deleted": " [dim](after format)[/]",
                   "journal": " [dim](name from journal)[/]", "live": ""}.get(e.get("origin"), "")
            prog.console.print(f"  [{status_style(s)}]●[/] {_fmt_bytes(e['size']):>10}  {e['path']}{tag}")

    def on_message(m):
        prog.console.print(f"  [cyan]›[/] {m}")
        if "format" in m:
            prog.update(task, description="Searching for folders left after a format")

    return UndeleteSession(src, out, list_only=list_only, verbose=False, on_entry=on_entry,
                           on_message=on_message, include_live=include_live, volumes=volumes)


def run_undelete(src, out, list_only, formatted="auto"):
    counts = Counter()
    with _counts_progress() as prog:
        task = prog.add_task("Reading filesystem...", total=None, good=0, partial=0, lost=0, extra="")
        s = make_session(src, out, list_only, prog, task, counts)

        def on_progress(done, total):
            prog.update(task, completed=done, total=total, extra=f"{100 * done / max(total, 1):4.0f}%")
        return s.run(formatted=formatted, orphans="scan", on_progress=on_progress)


def run_carve(src, out_dir, types, write=True, resume=False, on_chunk=None):
    found = []
    if src.size is None:
        console.print("[red]Couldn't determine the drive size.[/]")
        return found, True
    with Progress(SpinnerColumn(style="cyan"), TextColumn("[bold]{task.description}"),
                  BarColumn(bar_width=None, complete_style="cyan", finished_style="green"),
                  TextColumn("[progress.percentage]{task.percentage:>5.1f}%"),
                  DownloadColumn(), TransferSpeedColumn(), TimeRemainingColumn(),
                  TextColumn("[green]{task.fields[found]} found"), console=console) as prog:
        task = prog.add_task("Deep scan" + (" + folder search" if on_chunk else ""), total=src.size, found=0)
        n = [0]

        def on_found(r):
            n[0] += 1
            prog.update(task, found=n[0])
            if write:
                tag = (" [green](rejoined from 2 pieces)[/]" if r.get("rejoined") else
                       " [yellow](partial)[/]" if r.get("partial") else "")
                prog.console.print(f"  [green]+[/] [bold]{r['ext']:<6}[/] {_fmt_bytes(r['size']):>10}  "
                                   f"[dim]{os.path.basename(r['path'])}[/]{tag}")

        try:
            found = carve(src, out_dir, types=types, verbose=False, write=write, resume=resume,
                          on_progress=lambda d, t: prog.update(task, completed=d), on_found=on_found,
                          on_chunk=on_chunk)
            complete = True
        except KeyboardInterrupt:
            complete = False
    if not complete:
        console.print(Panel("Scan paused. Progress is saved - run the tool again, pick the same drive "
                            "and Deep/Full scan, and it will offer to resume.", border_style="yellow"))
        found = _load_found(out_dir)
    return found, complete


def _load_found(out_dir):
    try:
        with open(os.path.join(out_dir, ".scan_found.jsonl"), encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except OSError:
        return []


def run_full(src, out, types, resuming):
    """Quick scan, then ONE read of the drive for both deep scan and folder search."""
    counts = Counter()
    console.rule("[bold cyan]Quick scan")
    with _counts_progress() as prog:
        task = prog.add_task("Reading filesystem...", total=None, good=0, partial=0, lost=0, extra="")
        session = make_session(src, out, False, prog, task, counts)
        named = session.run(orphans="defer") if not resuming else []
    if session.pending:
        console.print("  [cyan]›[/] Root folder is empty - the deep scan will also look for folders "
                      "left behind by a format (same single pass).")
    console.rule("[bold cyan]Deep scan")
    carved, complete = run_carve(src, os.path.join(out, "carved"), types, resume=resuming,
                                 on_chunk=session.feed if session.pending else None)
    if complete and session.pending:
        console.rule("[bold cyan]Rebuilding folders found during the scan")
        with _counts_progress() as prog:
            task = prog.add_task("Recovering files from found folders", total=None,
                                 good=0, partial=0, lost=0, extra="")
            session.on_entry = make_session(src, out, False, prog, task, counts).on_entry
            named = session.finish()
    return named, carved, complete


def run_image(src, dest):
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    with Progress(TextColumn("[bold]{task.description}"), BarColumn(bar_width=None),
                  TextColumn("{task.percentage:>5.1f}%"), DownloadColumn(), TransferSpeedColumn(),
                  TimeRemainingColumn(), TextColumn("[red]{task.fields[bad]} bad blocks"),
                  console=console) as prog:
        task = prog.add_task("Cloning", total=src.size, bad=0)
        try:
            m = rescue_image(src, dest,
                             on_progress=lambda d, t, b: prog.update(task, completed=d, bad=b),
                             on_phase=lambda p: prog.update(task, description=p))
        except KeyboardInterrupt:
            console.print("[yellow]Paused. Run Clone drive again with the same file to continue.[/]")
            return
    bad = m.get("bad_sectors", 0)
    msg = f"Image saved to [bold]{dest}[/]\n"
    msg += (f"[yellow]{bad} sector(s) could not be read and were filled with zeros.[/]\n" if bad
            else "[green]Every sector was read successfully.[/]\n")
    msg += "Run the tool again, press [bold]f[/] and open this image to recover from it safely."
    console.print(Panel(msg, border_style="green", title="Clone finished"))


# ------------------------------------------------------------------ lost partitions

def run_partitions(src, src_info):
    from partitions import scan_partitions
    found, deep = [], False
    while True:
        with Progress(SpinnerColumn(), TextColumn("[bold]{task.description}"), BarColumn(bar_width=None),
                      TextColumn("{task.percentage:>5.1f}%"), TimeRemainingColumn(), console=console) as prog:
            task = prog.add_task("Deep search - checking every sector" if deep else
                                 "Quick search - checking usual partition positions", total=None)
            found = scan_partitions(src, deep=deep,
                                    on_progress=lambda d, t: prog.update(task, completed=d, total=t))
        if found or deep:
            break
        if not Confirm.ask("No partitions found at the usual positions. Run a deep search (reads the "
                           "whole disk)?", default=True):
            return None, None
        deep = True
    if not found:
        console.print(Panel("No FAT, exFAT or NTFS partitions were found. Try a Deep scan to carve files.",
                            border_style="yellow"))
        return None, None
    t = Table(box=box.ROUNDED, header_style="bold cyan", expand=True, title="Partitions found")
    for c in ("#", "Starts at", "Filesystem", "Size", "Label", "Status", "Found by"):
        t.add_column(c)
    for i, v in enumerate(found, 1):
        t.add_row(str(i), _fmt_bytes(v["start"]), v["fs"], _fmt_bytes(v["size"]), v["label"] or "-",
                  "[green]in partition table[/]" if v["in_table"] else "[bold yellow]LOST[/]", v["found_by"])
    console.print(t)
    n = Prompt.ask("Partition to recover (Enter to cancel)", default="", show_default=False)
    if not n.isdigit() or not 1 <= int(n) <= len(found):
        return None, None
    v = found[int(n) - 1]
    out = choose_output(src_info, "quick", step="Last step")
    header(f"Copying everything from partition {n} ({v['fs']})")
    counts = Counter()
    with _counts_progress() as prog:
        task = prog.add_task("Reading partition", total=None, good=0, partial=0, lost=0, extra="")
        s = make_session(src, out, False, prog, task, counts, root=f"partition{n}_{v['fs']}",
                         include_live=True, volumes=[(v["start"], v["fs_raw"], v["boot"])])
        named = s.run(on_progress=lambda d, t: prog.update(task, completed=d, total=t))
    return named, out


# ------------------------------------------------------------------ shadow copies

def run_shadows(src_info):
    from shadow import copy_out, list_shadows, missing_files
    letter = src_info["source"]
    with console.status("Looking for Windows snapshots..."):
        shadows = list_shadows(letter)
    if not shadows:
        console.print(Panel("No snapshots (shadow copies) exist for this drive. They're usually only on "
                            "internal NTFS drives with System Protection turned on.", border_style="yellow"))
        return None, None
    t = Table(box=box.ROUNDED, header_style="bold cyan", title="Snapshots")
    t.add_column("#")
    t.add_column("Taken")
    for i, s in enumerate(shadows, 1):
        t.add_row(str(i), s["created"])
    console.print(t)
    pick = Prompt.ask("Snapshot", choices=[str(i) for i in range(1, len(shadows) + 1)], default="1")
    snap = shadows[int(pick) - 1]
    sub = Prompt.ask("Folder to check (Enter = Users, '*' = whole drive)", default="Users")
    sub = "" if sub == "*" else sub
    changed = Confirm.ask("Also include older versions of files that still exist?", default=False)
    files = []
    with Progress(SpinnerColumn(), TextColumn("[bold]Comparing snapshot with the drive"),
                  TextColumn("{task.fields[n]} items checked · {task.fields[f]} found"),
                  TimeElapsedColumn(), console=console, transient=True) as prog:
        task = prog.add_task("cmp", n=0, f=0)
        for f in missing_files(snap["device"], letter, subdir=sub, include_changed=changed,
                               on_progress=lambda k: prog.update(task, n=k)):
            files.append(f)
            prog.update(task, f=len(files))
    if not files:
        console.print("[yellow]Every file in that snapshot still exists on the drive.[/]")
        return None, None
    tt = Table(box=box.ROUNDED, header_style="bold cyan", expand=True,
               title=f"{len(files)} file(s) in the {snap['created']} snapshot")
    tt.add_column("File", overflow="fold")
    tt.add_column("Size", justify="right")
    tt.add_column("Kind")
    for f in files[:25]:
        tt.add_row(f["path"], _fmt_bytes(f["size"]), f["kind"])
    if len(files) > 25:
        tt.caption = f"... and {len(files) - 25} more"
    console.print(tt)
    filt = Prompt.ask("Recover which? (Enter = all, or text to match, e.g. .jpg or Documents)",
                      default="", show_default=False).lower()
    chosen = [f for f in files if not filt or filt in f["path"].lower()]
    if not chosen or not Confirm.ask(f"Copy {len(chosen)} file(s)?", default=True):
        return None, None
    out = choose_output(src_info, "quick", step="Last step")
    named = []
    with Progress(TextColumn("[bold]Copying from snapshot"), BarColumn(bar_width=None),
                  TextColumn("{task.completed}/{task.total}"), TimeRemainingColumn(), console=console) as prog:
        task = prog.add_task("copy", total=len(chosen))
        for f in chosen:
            try:
                dest = copy_out(snap["device"], f["path"], out, label=f"snapshot_{snap['created'][:10]}")
                named.append({"path": f["path"], "size": f["size"], "status": "good", "out": dest,
                              "runs": [], "origin": "shadow"})
            except OutputFull:
                raise
            except OSError as e:
                log.warning("shadow copy failed for %s: %s", f["path"], e)
            prog.advance(task)
    return named, out


# ------------------------------------------------------------------ video repair

def run_video_repair(candidates=None):
    from videorepair import repair
    header("Repair cut-off videos")
    console.print("Videos that were still recording when the phone died or the card was pulled have no "
                  "index, so nothing can play them.\nTo rebuild it I need a [bold]good video from the same "
                  "phone or camera[/] with the same settings (resolution / frame rate).\n")
    if not candidates:
        p = Prompt.ask("Broken video file or folder (Enter to go back)", default="", show_default=False).strip('"')
        if not p:
            return
        if os.path.isdir(p):
            candidates = [os.path.join(p, n) for n in sorted(os.listdir(p))
                          if n.lower().endswith((".mp4", ".mov", ".m4v", ".3gp"))]
        elif os.path.isfile(p):
            candidates = [p]
        else:
            console.print("[red]Not found.[/]")
            pause()
            return
    ref = Prompt.ask("Good reference video from the same device").strip().strip('"')
    if not os.path.isfile(ref):
        console.print("[red]Reference video not found.[/]")
        pause()
        return
    t = Table(box=box.ROUNDED, header_style="bold cyan", expand=True, title="Video repair")
    for c in ("Video", "Result"):
        t.add_column(c, overflow="fold")
    with console.status("Rebuilding video indexes...") as st:
        for c in candidates:
            st.update(f"Rebuilding {os.path.basename(c)}...")
            out = os.path.splitext(c)[0] + "_repaired.mp4"
            try:
                r = repair(c, ref, out)
                res = (f"[green]repaired[/] → {os.path.basename(r['out'])} · {r['frames']} frames · "
                       f"{r['seconds']}s · audio dropped" if r["status"] == "repaired" else f"[dim]{r['status']}[/]")
            except ValueError as e:
                res = f"[red]{e}[/]"
            except OutputFull as e:
                res = f"[red]{e}[/]"
            t.add_row(os.path.basename(c), res)
    console.print(t)
    pause()


# ------------------------------------------------------------------ browse & pick

def _item_bytes(src, item, limit=32 << 20):
    if item["kind"] == "named":
        e = item["ref"]
        if "resident" in e:
            return e["resident"][:limit]
        runs, left = [], limit
        for o, n in e["runs"]:
            runs.append((o, min(n, left)))
            left -= n
            if left <= 0:
                break
        return _read_runs(src, runs)
    r = item["ref"]
    pieces = r.get("fragments") or [(r["offset"], r["size"])]
    return b"".join(src.read(o, min(n, limit)) for o, n in pieces)[:limit]


def _render_image(data, width=60):
    from PIL import Image, ImageFile
    ImageFile.LOAD_TRUNCATED_IMAGES = True
    im = Image.open(io.BytesIO(data))
    im.draft("RGB", (width * 2, width * 2))
    im = im.convert("RGB")
    w = min(width, im.width)
    h = max(2, int(im.height * w / im.width * 0.5) * 2)
    im = im.resize((w, h))
    px = im.load()
    out = Text()
    for y in range(0, h - 1, 2):
        for x in range(w):
            (r1, g1, b1), (r2, g2, b2) = px[x, y], px[x, y + 1]
            out.append("▀", style=f"rgb({r1},{g1},{b1}) on rgb({r2},{g2},{b2})")
        out.append("\n")
    return out


def _render_text(data, ext):
    if ext in ("docx", "odt"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            xml = z.read("word/document.xml" if ext == "docx" else "content.xml").decode("utf-8", "replace")
        text = re.sub(r"<[^>]+>", " ", xml)
    elif ext in ("xlsx", "pptx", "zip", "jar", "apk", "epub", "ooxml.zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return Text("Archive contents:\n" + "\n".join(z.namelist()[:30]))
    elif ext == "pdf":
        title = re.search(r"/Title\s*\(([^)]*)\)", data[:200000].decode("latin-1", "replace"))
        return Text(f"PDF {data[5:8].decode('latin-1', 'replace')}" + (f"\nTitle: {title.group(1)}" if title else "") +
                    f"\nPages: ~{data.count(b'/Type /Page') + data.count(b'/Type/Page')}")
    else:
        text = data[:4000].decode("utf-8", "replace")
    text = re.sub(r"\s+", " ", text).strip()
    return Text(text[:1200] + ("..." if len(text) > 1200 else ""))


def _hexdump(data, n=256):
    lines = []
    for i in range(0, min(n, len(data)), 16):
        chunk = data[i:i + 16]
        lines.append(f"{i:04x}  {' '.join(f'{b:02x}' for b in chunk):<48} "
                     f"{''.join(chr(b) if 32 <= b < 127 else '.' for b in chunk)}")
    return Text("\n".join(lines), style="dim")


def preview(src, item):
    ext = item["ext"]
    data = _item_bytes(src, item)
    body = None
    try:
        if ext in ("jpg", "jpeg", "png", "gif", "bmp", "webp", "tif", "tiff"):
            body = _render_image(data)
        elif ext in ("txt", "csv", "log", "md", "json", "xml", "html", "htm", "py", "ini",
                     "docx", "odt", "xlsx", "pptx", "zip", "pdf", "epub", "apk", "jar", "ooxml.zip"):
            body = _render_text(data, ext)
    except Exception as e:
        body = Text(f"Can't preview this file ({e.__class__.__name__}) - it may be damaged.\n\n",
                    style="yellow") + _hexdump(data)
    if body is None:
        body = Text("No preview for this type. First bytes:\n\n") + _hexdump(data)
    console.print(Panel(body, title=f"{item['name']}  ·  {_fmt_bytes(item['size'])}  ·  {item['status']}",
                        border_style="cyan"))
    pause()


def _parse_selection(text, n):
    picked = set()
    for part in text.replace(" ", "").split(","):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2) or m.group(1))
            picked.update(i for i in range(min(a, b), max(a, b) + 1) if 1 <= i <= n)
    return picked


def browse(src, named, carved):
    items = []
    known = {e["runs"][0][0] for e in named if e.get("runs") and e["runs"][0][0] is not None}
    carved = [r for r in carved if r["offset"] not in known]
    for e in named:
        if not e["runs"] and "resident" not in e:
            continue
        ext = os.path.splitext(e["path"])[1].lstrip(".").lower() or "?"
        items.append({"kind": "named", "name": e["path"], "ext": ext, "size": e["size"],
                      "status": e["status"], "ref": e, "sel": e["status"].startswith("good")})
    for r in carved:
        st = "rejoined" if r.get("rejoined") else "partial" if r.get("partial") else "good"
        items.append({"kind": "carved", "name": f"(no name) carved_{r['offset']:012x}.{r['ext']}",
                      "ext": r["ext"], "size": r["size"], "status": st, "ref": r, "sel": True})
    if not items:
        return None
    page, per, filt = 0, 15, ""
    while True:
        view = [it for it in items if not filt or filt in it["name"].lower() or filt == it["ext"]]
        pages = max(1, (len(view) + per - 1) // per)
        page = min(page, pages - 1)
        header("Browse & pick - choose what to recover")
        t = Table(box=box.ROUNDED, header_style="bold cyan", expand=True)
        t.add_column("#", justify="right", style="bold")
        t.add_column("✓", justify="center")
        t.add_column("File", overflow="fold", ratio=3)
        t.add_column("Type")
        t.add_column("Size", justify="right")
        t.add_column("Condition")
        for it in view[page * per:(page + 1) * per]:
            t.add_row(str(items.index(it) + 1), "[green]✔[/]" if it["sel"] else "[dim]·[/]", it["name"],
                      it["ext"], _fmt_bytes(it["size"]), f"[{status_style(it['status'])}]{it['status']}[/]")
        sel = [it for it in items if it["sel"]]
        t.caption = (f"page {page + 1}/{pages} · {len(view)} shown · [bold]{len(sel)} selected[/] "
                     f"({_fmt_bytes(sum(i['size'] for i in sel))})" + (f" · filter: '{filt}'" if filt else ""))
        console.print(t)
        console.print("  [bold]1,4-9[/] tick/untick   [bold]v 3[/] preview #3   [bold]a[/] all   "
                      "[bold]none[/]   [bold]/word[/] or [bold]/jpg[/] filter   [bold]/[/] clear filter\n"
                      "  [bold]n[/]/[bold]p[/] next/prev page   [bold]r[/] recover selected   [bold]q[/] cancel")
        low = Prompt.ask("›").strip().lower()
        if low == "q":
            return None
        if low == "r":
            return [it for it in items if it["sel"]]
        if low == "n":
            page = (page + 1) % pages
        elif low == "p":
            page = (page - 1) % pages
        elif low == "a":
            for it in view:
                it["sel"] = True
        elif low == "none":
            for it in view:
                it["sel"] = False
        elif low.startswith("/"):
            filt, page = low[1:].strip(), 0
        elif low.startswith("v"):
            picked = _parse_selection(low[1:], len(items))
            if picked:
                preview(src, items[min(picked) - 1])
        else:
            for i in _parse_selection(low, len(items)):
                items[i - 1]["sel"] = not items[i - 1]["sel"]


def recover_selected(src, selected, out):
    named, carved = [], []
    with Progress(TextColumn("[bold]Saving"), BarColumn(bar_width=None), TextColumn("{task.completed}/{task.total}"),
                  TimeRemainingColumn(), console=console) as prog:
        task = prog.add_task("save", total=len(selected))
        for it in selected:
            if it["kind"] == "named":
                e = it["ref"]
                e["out"] = entry_dest(out, e)
                write_entry(src, e, e["out"])
                named.append(e)
            else:
                r = it["ref"]
                r["path"] = extract(src, r, os.path.join(out, "carved"))
                carved.append(r)
            prog.advance(task)
    return named, carved


# ------------------------------------------------------------------ summaries

def run_finalize(named, carved, out):
    with Progress(SpinnerColumn(), TextColumn("[bold]Checking recovered files open correctly"),
                  BarColumn(bar_width=30), TextColumn("{task.completed}/{task.total}"), TimeRemainingColumn(),
                  console=console, transient=True) as prog:
        task = prog.add_task("check", total=None)
        return finalize(named, carved, out, on_progress=lambda d, t: prog.update(task, completed=d, total=t))


def summary(named, carved, out, elapsed, checks=None, health=None):
    saved = [r for r in named if r.get("out")]
    kept = [r for r in carved if r.get("path")]
    journal = [r for r in named if r.get("origin") == "journal"]
    if not saved and not kept:
        why = "\n".join(f"• {w}" for w in WHY_NOTHING)
        warn = ""
        if health and health.get("warnings"):
            warn = "\n\n[bold]For this drive:[/]\n" + "\n".join(f"• {w}" for w in health["warnings"])
        console.print(Panel(f"[yellow]Nothing recoverable was found.[/]\n\nCommon reasons:\n{why}{warn}",
                            border_style="yellow", title="No files"))
        return
    t = Table(box=box.ROUNDED, header_style=f"bold {ACCENT}", border_style="#3a4357", title="Results", title_style="bold white")
    for col in ("Method", "Type", "Files", "Size"):
        t.add_column(col, justify="right" if col in ("Files", "Size") else "left")
    by, sizes = Counter(), Counter()
    for r in saved:
        m = {"live": "Partition", "shadow": "Snapshot"}.get(r.get("origin"), "Quick")
        ext = os.path.splitext(r["path"])[1].lower().lstrip(".") or "?"
        by[(m, ext)] += 1
        sizes[(m, ext)] += r["size"]
    for r in kept:
        by[("Deep", r["ext"])] += 1
        sizes[("Deep", r["ext"])] += r["size"]
    for (m, ext), n in sorted(by.items(), key=lambda kv: (kv[0][0], -kv[1]))[:40]:
        t.add_row(m, ext, str(n), _fmt_bytes(sizes[(m, ext)]))
    console.print(t)
    lines = [f"[bold green]{len(saved) + len(kept)} files recovered[/] in {elapsed:.0f}s",
             f"Saved to [bold]{out}[/]"]
    if checks:
        lines.append(f"[green]{checks['ok']} open fine[/] · [yellow]{checks['partial']} partial[/] · "
                     f"[red]{checks['broken']} broken[/] (moved to _broken)")
        if checks.get("rejoined"):
            lines.append(f"[green]{checks['rejoined']} split photo(s) rejoined from two pieces[/]")
        if checks.get("needs_repair"):
            lines.append(f"[yellow]{checks['needs_repair']} video(s) are missing their index - "
                         "repair them with a good video from the same phone[/]")
        if checks["duplicates"]:
            lines.append(f"[dim]{checks['duplicates']} duplicate(s) of named files removed[/]")
        if checks["renamed"]:
            lines.append(f"[dim]{checks['renamed']} deep-scan file(s) got their original name back[/]")
    if journal:
        lines.append(f"[dim]{len(journal)} more deleted file name(s) were found in the NTFS change journal, "
                     "but their space was reused (listed in the report).[/]")
    lines.append("[dim]Original created/modified dates were restored where the filesystem still had them.[/]")
    console.print(Padding(Panel("\n".join(lines), title=Text(" DONE ", style=f"bold #0b0f17 on {OK}"),
                                title_align="left", border_style=OK, box=box.ROUNDED, padding=(1, 2)), (0, 1)))
    if checks and checks.get("needs_repair") and Confirm.ask("Repair those videos now?", default=True):
        broken = [r.get("out") or r.get("path") for r in saved + kept if r.get("check") == "needs_repair"]
        run_video_repair([p for p in broken if p])


# ------------------------------------------------------------------ main

def main():
    try:
        _main()
    except KeyboardInterrupt:
        console.print("\n[yellow]Cancelled.[/] Files recovered so far are kept.")
    except SystemExit as e:
        if e.code not in (None, 0):
            console.print(f"[red]{e}[/]")
            if sys.platform == "win32":
                input("Press Enter to close...")
    except Exception as e:
        report = write_crash(e, "interactive menu")
        console.print(Panel(f"[red]Something went wrong: {e.__class__.__name__}: {e}[/]\n\n"
                            f"A diagnostic report was saved to:\n[bold]{report}[/]\n"
                            "Files already recovered are kept. Please include the report if you ask for help.",
                            border_style="red", title="Unexpected error"))
        if sys.platform == "win32":
            input("Press Enter to close...")


def _main():
    from recover import write_report
    if sys.platform == "win32" and not is_admin():
        header("Administrator rights needed")
        console.print(Panel("Reading a drive directly needs [bold]Administrator[/] rights.\n"
                            "You can still recover from disk images and repair videos without it.",
                            border_style="yellow"))
        if Confirm.ask("Restart as Administrator?", default=True):
            if relaunch_as_admin():
                return
            console.print("[red]Elevation was cancelled.[/]")
    while True:
        src_info = choose_source()
        if not src_info:
            break
        mode = choose_mode(src_info)
        if mode == "shadows" and len(src_info["source"]) != 2:
            console.print("[yellow]Previous versions works on a drive letter (like C:).[/]")
            pause()
            continue
        types = choose_types() if mode in ("deep", "full", "browse") else None
        out, resuming = None, False
        if mode in ("deep", "full"):
            unfinished = find_unfinished(normalize_source(src_info["source"]))
            if unfinished:
                prev_out, st = unfinished[0]
                if Confirm.ask(f"\nAn unfinished scan of this drive stopped at "
                               f"{100 * st['pos'] / st['size']:.0f}% ({os.path.basename(prev_out)}). Resume it?",
                               default=True):
                    out, resuming = prev_out, True
                    types = set(st["types"]) if sorted(st["types"]) != TYPE_NAMES else None
        if out is None and mode in ("quick", "deep", "full", "image"):
            out = choose_output(src_info, mode)
        if not confirm(src_info, mode, out, types, resuming):
            continue
        health = drive_health(src_info["source"]) if len(src_info["source"]) == 2 else None
        header(f"{MODE_NAMES[mode]} - {src_info['source']}", step=4)
        t0 = time.time()
        src = Source(src_info["source"])
        named = carved = None
        try:
            if mode == "image":
                run_image(src, out)
            elif mode == "partitions":
                named, out = run_partitions(src, src_info)
                carved = []
            elif mode == "shadows":
                named, out = run_shadows(src_info)
                carved = []
            elif mode == "browse":
                named = run_undelete(src, None, list_only=True) if src_info["fs"].upper() in FS_QUICK else []
                console.rule("[bold cyan]Deep scan (preview only - nothing is saved yet)")
                carved, _ = run_carve(src, tempfile.mkdtemp(prefix="recovery_preview_"), types, write=False)
                picked = browse(src, named, carved)
                named = carved = None
                if picked:
                    out = choose_output(src_info, "quick", step="Last step")
                    header(f"Recovering {len(picked)} files")
                    t0 = time.time()
                    named, carved = recover_selected(src, picked, out)
            elif mode == "quick":
                named, carved = run_undelete(src, out, list_only=False), []
            elif mode == "deep":
                carved, complete = run_carve(src, os.path.join(out, "carved"), types, resume=resuming)
                named = [] if complete else None
            elif mode == "full":
                named, carved, complete = run_full(src, out, types, resuming)
                if not complete:
                    named = carved = None
            if named is not None and out:
                checks = run_finalize(named, carved, out)
                write_report(out, [r for r in named if r.get("out") or r.get("origin") == "journal"] + carved)
                summary(named, carved, out, time.time() - t0, checks, health)
                if (any(r.get("out") for r in named) or carved) and sys.platform == "win32" and \
                        Confirm.ask("Open the folder?", default=True):
                    os.startfile(out)
            if src.bad_sectors:
                console.print(f"[red]{src.bad_sectors} unreadable sector(s) were hit. The drive may be "
                              "failing - use Clone drive before trying again.[/]")
        except OutputFull as e:
            console.print(Panel(f"[red]{e}[/]\nFiles saved so far are kept." +
                                ("\nThe deep scan can be resumed after you free up space." if mode in ("deep", "full") else ""),
                                border_style="red", title="Output drive full"))
        finally:
            src.close()
        if not Confirm.ask("\nRecover from another drive?", default=False):
            break
