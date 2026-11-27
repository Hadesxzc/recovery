"""Create the known set of files that gets copied onto real Windows-formatted test disks.

Writes payload/ (folders + files, all with the same known modified date) and manifest.json
with each file's MD5, so recovery results can be checked byte for byte.
"""
import hashlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(os.path.dirname(HERE)), os.path.dirname(HERE)]

import test_features as feat                       # noqa: E402
import test_production as prod                     # noqa: E402
import test_recovery as base                       # noqa: E402

KNOWN_MTIME = time.mktime((2023, 3, 14, 15, 9, 26, 0, 0, -1))


def main(out):
    files = base.sample_files()
    nf = feat.new_format_samples()
    import random
    rnd = random.Random(4)
    audio = [rnd.randbytes(rnd.randint(1500, 3000)) for _ in range(6)]
    mp4, _ = prod.build_mp4(prod.h264_frames(60, 3), audio)
    payload = {
        "Photos/2024 Trip/IMG_0001.jpg": prod.photo(seed=11),
        "Photos/2024 Trip/IMG_0002.jpg": prod.photo(seed=12, rst=True),
        "Photos/2024 Trip/IMG_0003.jpg": prod.photo(640, 480, seed=13),
        "Photos/2024 Trip/Beach sunset (edited).png": files["screenshot.png"],
        "Photos/DSC_0042.nef": nf["DSC_0001.nef"],
        "Documents/School/Thesis Final v3.docx": files["Thesis Final v3.docx"],
        "Documents/School/report.pdf": files["report.pdf"],
        "Documents/notes.txt": ("Shopping list\n- milk\n- eggs\n" * 40).encode(),
        "Documents/old letter.doc": nf["letter.doc"],
        "Music/song.mp3": nf["song.mp3"],
        "Videos/clip.mp4": mp4,
        "Videos/clip.webm": nf["clip.webm"],
        "Archives/backup.7z": nf["photos.7z"],
        "screenshot.gif": files["anim.gif"],
        "big_panorama.jpg": prod.photo(2400, 1600, seed=21, quality=95),
    }
    manifest = {}
    for rel, data in payload.items():
        p = os.path.join(out, "payload", *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        os.utime(p, (KNOWN_MTIME, KNOWN_MTIME))
        manifest[rel] = {"md5": hashlib.md5(data).hexdigest(), "size": len(data)}
    with open(os.path.join(out, "manifest.json"), "w") as f:
        json.dump({"mtime": KNOWN_MTIME, "files": manifest}, f, indent=1)
    print(f"payload: {len(payload)} files, {sum(len(d) for d in payload.values()) >> 10} KB -> {out}")


if __name__ == "__main__":
    main(sys.argv[1])
