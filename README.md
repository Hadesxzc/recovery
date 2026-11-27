# Recovery

Bring back deleted files from USB drives, SD cards, hard drives and disk images — from a
friendly terminal menu or plain commands. The drive you recover from is only ever opened
**read-only**.

![Choosing a drive](docs/screen_source.png)

![Choosing how to scan](docs/screen_mode.png)

## What it can do

| Scan | What you get back |
|---|---|
| **Quick scan** | Deleted files with their original names, folders and dates (FAT12/16/32, exFAT, NTFS). Rebuilds folders after a quick format. |
| **Deep scan** | Files found by their content on any filesystem, even formatted or RAW drives. Can be paused and resumed. |
| **Full scan** | Quick + deep in a single pass over the drive. |
| **Browse & pick** | Scan without saving, preview files, then recover only the ones you choose. |
| **Lost partitions** | Finds deleted, lost or RAW partitions and copies everything off. |
| **Previous versions** | Pulls deleted files out of Windows shadow copies. |
| **Clone drive** | Copies a failing drive to an image file, skipping bad spots first (resumable). |
| **Repair videos** | Rebuilds the index of cut-off MP4/MOV videos using a good video from the same camera. |

**File types found by deep scan:** JPEG, PNG, GIF, BMP, TIFF, camera RAW (NEF, CR2, CR3, ARW,
DNG, PEF), HEIC, MP4/MOV, MKV/WebM, AVI, WAV, MP3, PDF, Office (docx/xlsx/pptx and old
doc/xls/ppt), ZIP, RAR, 7z, SQLite.

Extras:

- Photos split into two pieces on the drive are rejoined automatically.
- Recovered files are checked; broken ones go to `_broken`, duplicates are removed.
- Original created/modified dates are restored when the filesystem still has them.
- A CSV report lists every file found.
- Refuses to save onto the drive being recovered, and checks free space first.
- Warns about SSDs (TRIM), failing drives and BitLocker before scanning.

## Install

Needs Python 3.10+ on Windows (images also work on Linux/macOS).

```powershell
git clone https://github.com/Hadesxzc/recovery.git
cd recovery
pip install -r requirements.txt
```

To start it by typing `recovery` anywhere, add the `bin` folder to your PATH:

```powershell
[Environment]::SetEnvironmentVariable("Path", $env:Path + ";$PWD\bin", "User")
```

## Use

Open a terminal **as Administrator** (needed to read drives directly) and run:

```powershell
recovery
```

The menu walks you through: **Source → Scan type → Save to → Recover**.

Or use commands directly:

```text
recovery drives                              list drives
recovery health   E:                         drive health / SSD / BitLocker check
recovery undelete E: --out D:\recovered      names, folders, dates
recovery undelete E: --list                  just show what is recoverable
recovery carve    E: --out D:\recovered      any filesystem / formatted drives
recovery auto     E: --out D:\recovered      undelete + carve in one pass
recovery image    E: D:\backup\usb.img       rescue-clone the drive (resumable)
recovery partitions PhysicalDrive2 --deep    find lost / deleted / RAW partitions
recovery shadows  C: --out D:\rec            files from Windows "Previous Versions"
recovery repair-video broken.mp4 --reference good.mp4
```

A source can be a drive letter (`E:`), a physical disk (`PhysicalDrive2`) or an image file.

## Tips for the best chance

1. **Stop using the drive** as soon as you notice files are missing — new files overwrite old ones.
2. **Save recovered files to a different drive.**
3. If the drive is failing (clicking, very slow, errors), **clone it first** and scan the image.
4. SSDs usually erase deleted data within seconds (TRIM); the tool tells you when that happened.

## Tests

```powershell
python tests/test_recovery.py
python tests/test_features.py
python tests/test_production.py
python tests/test_fuzz.py --quick
```

`tests/real_disks/` builds real FAT32, exFAT and NTFS virtual disks with Windows' own format
tools, deletes and formats them, and scores what comes back (needs an Administrator terminal).
