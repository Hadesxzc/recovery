"""Recover files from Windows shadow copies ("Previous Versions" / System Restore points).

Windows periodically snapshots NTFS volumes (before updates, installs, restore points).
A snapshot holds complete, intact copies of files as they were at that moment - so a file
deleted after the snapshot can be copied back perfectly, even if its disk space has since
been overwritten. Needs Administrator rights. Mostly found on internal drives (C:).
"""
import json
import os
import shutil
import subprocess
import sys

from outputs import ensure_space, long_path, safe_name, unique

_PS = r"""
$ErrorActionPreference = 'Stop'
$v = Get-CimInstance Win32_Volume | Where-Object { $_.DriveLetter -eq '{letter}:' }
if (-not $v) { '[]'; exit }
@(Get-CimInstance Win32_ShadowCopy | Where-Object { $_.VolumeName -eq $v.DeviceID } |
  Sort-Object InstallDate -Descending |
  ForEach-Object { [pscustomobject]@{ id = $_.ID; device = $_.DeviceObject;
                                      created = $_.InstallDate.ToString('yyyy-MM-dd HH:mm') } }) |
  ConvertTo-Json -Compress
"""

SKIP_DIRS = {"windows", "program files", "program files (x86)", "programdata", "$recycle.bin",
             "system volume information", "$windows.~bt", "$windows.~ws", "recovery",
             "appdata", "msocache", "perflogs", "$sysreset", "onedrivetemp"}


def list_shadows(letter):
    """[{id, device, created}] newest first. Empty if none or not Administrator."""
    if sys.platform != "win32":
        return []
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                              _PS.replace("{letter}", letter[0].upper())],
                             capture_output=True, text=True, timeout=60).stdout.strip()
        data = json.loads(out) if out else []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    return data if isinstance(data, list) else [data]


def _root(device):
    return device.rstrip("\\") + "\\"


def missing_files(device, letter, subdir="Users", on_progress=None, limit=100_000, include_changed=False):
    """Files present in the snapshot but deleted (or, optionally, changed) on the live drive.

    Yields {"path": relative path, "size", "mtime", "kind": "deleted"|"older version"}.
    """
    root = _root(device)
    live_root = letter[0].upper() + ":\\"
    start = os.path.join(root, subdir) if subdir else root
    stack, count, scanned = [start], 0, 0
    while stack and count < limit:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                scanned += 1
                if on_progress and scanned % 2000 == 0:
                    on_progress(scanned)
                try:
                    if e.is_symlink():
                        continue
                    rel = os.path.relpath(e.path, root)
                    if e.is_dir(follow_symlinks=False):
                        if e.name.lower() not in SKIP_DIRS:
                            stack.append(e.path)
                        continue
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                live = os.path.join(live_root, rel)
                if not os.path.exists(long_path(live)):
                    kind = "deleted"
                elif include_changed:
                    try:
                        lst = os.stat(long_path(live))
                    except OSError:
                        continue
                    if lst.st_size == st.st_size and int(lst.st_mtime) == int(st.st_mtime):
                        continue
                    kind = "older version"
                else:
                    continue
                count += 1
                yield {"path": rel.replace("\\", "/"), "size": st.st_size, "mtime": st.st_mtime, "kind": kind}


def copy_out(device, rel, out_dir, label="shadow"):
    """Copy one file out of the snapshot, keeping its timestamps. Returns the new path."""
    src = os.path.join(_root(device), rel.replace("/", "\\"))
    parts = [safe_name(p) for p in rel.split("/")]
    dest = unique(os.path.join(out_dir, label, *parts))
    size = os.path.getsize(long_path(src))
    ensure_space(os.path.dirname(dest), size)
    os.makedirs(long_path(os.path.dirname(dest)), exist_ok=True)
    shutil.copy2(long_path(src), long_path(dest))
    return dest
