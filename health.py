"""Drive health and "why can't this be recovered" checks (Windows, via PowerShell storage cmdlets)."""
import json
import subprocess
import sys

_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$p = Get-Partition -DriveLetter '{letter}'
$d = Get-Disk -Number $p.DiskNumber
$pd = Get-PhysicalDisk | Where-Object {{ $_.DeviceId -eq [string]$d.Number }}
$rc = $pd | Get-StorageReliabilityCounter
$bl = (New-Object -ComObject Shell.Application).NameSpace('{letter}:').Self.ExtendedProperty('System.Volume.BitLockerProtection')
[pscustomobject]@{{
  Model = $d.FriendlyName; Bus = [string]$d.BusType; Media = [string]$pd.MediaType
  Health = [string]$pd.HealthStatus; Operational = ($pd.OperationalStatus -join ',')
  DiskNumber = $d.Number; ReadErrors = $rc.ReadErrorsUncorrected; Temperature = $rc.Temperature
  Wear = $rc.Wear; BitLocker = $bl
}} | ConvertTo-Json -Compress
"""


def drive_health(letter):
    """Return {'info': {...}, 'warnings': [str], 'tips': [str]} for a drive letter like 'D:'."""
    result = {"info": {}, "warnings": [], "tips": []}
    if sys.platform != "win32" or not letter or len(letter.rstrip(":\\")) != 1:
        return result
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                              _PS.format(letter=letter[0].upper())],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        info = json.loads(out) if out else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return result
    result["info"] = info
    w, t = result["warnings"], result["tips"]
    health = (info.get("Health") or "").lower()
    if health and health != "healthy":
        w.append(f"The drive reports its health as '{info['Health']}'. Clone it first "
                 "(Clone drive) and recover from the image - every extra read can make it worse.")
    if (info.get("ReadErrors") or 0) > 0:
        w.append(f"The drive has logged {info['ReadErrors']} uncorrectable read errors - it may be failing. "
                 "Clone it first.")
    if (info.get("Media") or "").upper() == "SSD":
        w.append("This is an SSD. SSDs usually erase deleted data within seconds (TRIM), "
                 "so deleted files are often unrecoverable no matter which tool you use.")
    if info.get("BitLocker") in (1, 3, 5):
        t.append("BitLocker is on. Recover through the drive letter while it is unlocked - "
                 "a PhysicalDrive scan only sees encrypted data.")
    if (info.get("Temperature") or 0) >= 60:
        w.append(f"The drive is hot ({info['Temperature']} C). Let it cool down between long scans.")
    return result


WHY_NOTHING = [
    "Files were overwritten: anything saved to the drive after deleting can reuse the same space.",
    "The drive is an SSD (or some phones/SD adapters) that erased the data automatically (TRIM).",
    "The drive was fully formatted (not a quick format) or wiped, which writes zeros everywhere.",
    "The drive is encrypted (BitLocker, VeraCrypt, phone encryption) - raw data looks random.",
    "The files were of a type deep scan doesn't recognise yet (it still finds most photos, "
    "videos, music, documents and archives).",
]
