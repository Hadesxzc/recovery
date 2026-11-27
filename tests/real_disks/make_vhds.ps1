# Builds real Windows-formatted test disks (VHD files) and damages them the way users do.
# Must run as Administrator (creating and mounting virtual disks needs it).
#
#   powershell -ExecutionPolicy Bypass -File make_vhds.ps1 -Work C:\path\to\workdir
#
# For each of FAT32, exFAT and NTFS it makes two 128 MB disks:
#   <fs>_deleted.vhd   : payload copied, a fragmented file written, then files deleted
#   <fs>_formatted.vhd : payload copied, then the volume quick-formatted
# Nothing outside the work folder is touched.
param([Parameter(Mandatory = $true)][string]$Work)
$ErrorActionPreference = "Stop"
$log = Join-Path $Work "make_vhds.log"
function Say($m) { "$(Get-Date -Format HH:mm:ss) $m" | Tee-Object -FilePath $log -Append }

$payload = Join-Path $Work "payload"
if (-not (Test-Path $payload)) { throw "payload folder missing: run make_payload.py first" }

function New-TestDisk($path, $fs) {
    if (Test-Path $path) { Dismount-DiskImage -ImagePath $path -ErrorAction SilentlyContinue | Out-Null; Remove-Item $path -Force }
    $dp = Join-Path $Work "dp.txt"
    "create vdisk file=`"$path`" maximum=128 type=fixed" | Set-Content -Encoding ascii $dp
    diskpart /s $dp | Out-Null
    $img = Mount-DiskImage -ImagePath $path -PassThru
    $disk = $img | Get-DiskImage | Get-Disk
    Initialize-Disk -Number $disk.Number -PartitionStyle MBR | Out-Null
    $part = New-Partition -DiskNumber $disk.Number -UseMaximumSize -AssignDriveLetter
    Format-Volume -Partition $part -FileSystem $fs -NewFileSystemLabel "TEST" -Confirm:$false | Out-Null
    Start-Sleep -Milliseconds 500
    return (Get-Partition -DiskNumber $disk.Number -PartitionNumber $part.PartitionNumber).DriveLetter
}

foreach ($fs in "FAT32", "exFAT", "NTFS") {
    # ---- scenario 1: deleted files (+ one fragmented file)
    $vhd = Join-Path $Work "$($fs)_deleted.vhd"
    $L = New-TestDisk $vhd $fs
    Say "$fs deleted -> ${L}:"
    Copy-Item -Path (Join-Path $payload "*") -Destination "${L}:\" -Recurse -Force
    # force fragmentation: fill with small files, free every other one, then write a big file
    New-Item -ItemType Directory "${L}:\filler" | Out-Null
    $blob = New-Object byte[] (64KB)
    (New-Object Random 7).NextBytes($blob)
    for ($i = 0; $i -lt 300; $i++) { [IO.File]::WriteAllBytes("${L}:\filler\f$i.bin", $blob) }
    for ($i = 0; $i -lt 300; $i += 2) { Remove-Item "${L}:\filler\f$i.bin" -Force }
    New-Item -ItemType Directory "${L}:\frag" | Out-Null
    Copy-Item (Join-Path $payload "big_panorama.jpg") "${L}:\frag\big_panorama_fragmented.jpg"
    # the deletions a user would make
    Remove-Item "${L}:\Photos" -Recurse -Force
    Remove-Item "${L}:\Documents\School\report.pdf" -Force
    Remove-Item "${L}:\Music\song.mp3" -Force
    Remove-Item "${L}:\Videos\clip.mp4" -Force
    Remove-Item "${L}:\frag\big_panorama_fragmented.jpg" -Force
    Write-VolumeCache -DriveLetter $L -ErrorAction SilentlyContinue
    Dismount-DiskImage -ImagePath $vhd | Out-Null

    # ---- scenario 2: quick format after copying everything
    $vhd = Join-Path $Work "$($fs)_formatted.vhd"
    $L = New-TestDisk $vhd $fs
    Say "$fs formatted -> ${L}:"
    Copy-Item -Path (Join-Path $payload "*") -Destination "${L}:\" -Recurse -Force
    Write-VolumeCache -DriveLetter $L -ErrorAction SilentlyContinue
    Format-Volume -DriveLetter $L -FileSystem $fs -NewFileSystemLabel "FORMATTED" -Confirm:$false | Out-Null
    Write-VolumeCache -DriveLetter $L -ErrorAction SilentlyContinue
    Dismount-DiskImage -ImagePath $vhd | Out-Null
}
Say "done"
