"""Fuzz test: throw damaged disks and garbage at every reader and make sure the tool
never crashes and never hangs.

Each case runs in a separate process with a time limit, so a hang is caught as a failure.

    python tests/test_fuzz.py            # ~1,000 cases
    python tests/test_fuzz.py --quick    # ~200 cases (CI)
"""
import multiprocessing as mp
import os
import random
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

CASE_SECONDS = 60


class MemSource:
    def __init__(self, data):
        self.data, self.size, self.path, self.bad_sectors = data, len(data), "mem", 0

    def read(self, o, n):
        return self.data[o:o + n] if o >= 0 else b""

    read_small = read

    def close(self):
        pass


def mutate(data, rng, region, n_flips):
    d = bytearray(data)
    lo, hi = region
    hi = min(hi, len(d))
    for _ in range(n_flips):
        k = rng.random()
        p = rng.randrange(lo, hi)
        if k < 0.6:
            d[p] = rng.randrange(256)
        elif k < 0.8:                                   # extreme values in length fields
            v = rng.choice([b"\xff\xff\xff\xff", b"\0\0\0\0", b"\x01\0\0\0", b"\0\0\0\x80"])
            v = v[:len(d) - p]
            d[p:p + len(v)] = v
        else:                                           # copy a chunk from elsewhere (loops!)
            q = rng.randrange(lo, hi)
            chunk = bytes(d[q:q + rng.randrange(1, 512)])[:len(d) - p]
            d[p:p + len(chunk)] = chunk
    return bytes(d[:len(data)])


def run_volume_case(args):
    """Undelete (with folder search) + carve over one damaged image. Returns error text or None."""
    name, data = args
    from fat import UndeleteSession
    from carver import carve
    from partitions import scan_partitions
    out = tempfile.mkdtemp(prefix="fz_")
    src = MemSource(data)
    try:
        s = UndeleteSession(src, out, list_only=True, verbose=False, on_message=lambda m: None)
        s.run(formatted=True, orphans="scan")
        carve(src, os.path.join(out, "c"), verbose=False, write=False)
        scan_partitions(src)
    except Exception as e:                              # any escaping exception is a bug
        import traceback
        return f"{name}: {e.__class__.__name__}: {e}\n{traceback.format_exc()[-800:]}"
    return None


def run_parser_case(args):
    name, data = args
    from carver import SIGNATURES, _Budget, ParserTimeout
    src = MemSource(data)
    for sig, magic, moff, parser in SIGNATURES:
        try:
            parser(_Budget(src, 5.0), 0)
        except ParserTimeout:
            return f"{name}/{sig}: parser needed > 5 s on a {len(data)}-byte input"
        except Exception:
            pass                                        # contained by carve(); not a hang
    return None


def build_cases(n_vol, n_parser, seed=1234):
    import test_recovery as base
    import test_features as feat
    rng = random.Random(seed)
    files = base.sample_files()
    images = {
        "fat16": bytes(base.build_fat16(files)),
        "fat16-formatted": bytes(feat.build_formatted_fat16(files)),
        "exfat": bytes(base.build_exfat(files)),
        "ntfs": bytes(feat.build_ntfs(files)),
        "mbr": bytes(base.build_mbr_disk(base.build_fat16(files))),
    }
    meta_region = {"fat16": (0, 1 << 20), "fat16-formatted": (0, 1 << 20), "exfat": (0, 4 << 20),
                   "ntfs": (0, 1 << 20), "mbr": (0, 2 << 20)}
    vol_cases = []
    for i in range(n_vol):
        name = list(images)[i % len(images)]
        flips = rng.choice([1, 4, 16, 64, 256])
        vol_cases.append((f"{name}#{i} ({flips} flips)", mutate(images[name], rng, meta_region[name], flips)))
    samples = list(files.values()) + list(feat.new_format_samples().values())
    par_cases = []
    for i in range(n_parser):
        s = rng.choice(samples)
        if rng.random() < 0.15:
            data = os.urandom(rng.randrange(16, 4096))
            data = rng.choice([b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"PK\x03\x04", b"ID3\x03\0",
                               b"\x1a\x45\xdf\xa3", b"Rar!\x1a\x07\x01\x00", b"II*\x00"]) + data
        else:
            data = mutate(s, rng, (0, len(s)), rng.choice([1, 3, 10, 40]))
        par_cases.append((f"sample#{i}", data))
    return vol_cases, par_cases


def run_all(cases, fn, workers):
    failures = []
    with mp.Pool(workers) as pool:
        pending = [(c[0], pool.apply_async(fn, (c,))) for c in cases]
        for name, res in pending:
            try:
                err = res.get(timeout=CASE_SECONDS)
            except mp.TimeoutError:
                err = f"{name}: HANG (> {CASE_SECONDS}s)"
            if err:
                failures.append(err)
    return failures


def main():
    quick = "--quick" in sys.argv
    n_vol, n_par = (60, 200) if quick else (300, 800)
    t0 = time.time()
    vol_cases, par_cases = build_cases(n_vol, n_par)
    workers = max(2, min(8, (os.cpu_count() or 2) - 1))
    f1 = run_all(vol_cases, run_volume_case, workers)
    print(f"{'PASS' if not f1 else 'FAIL'}  fuzz: {len(vol_cases)} damaged disk images "
          f"(boot sectors, FATs, folders, MFT) - no crash, no hang" + (f"  ({len(f1)} failures)" if f1 else ""))
    f2 = run_all(par_cases, run_parser_case, workers)
    print(f"{'PASS' if not f2 else 'FAIL'}  fuzz: {len(par_cases)} mutated/garbage files through all "
          f"{17} file-type readers - none stalls" + (f"  ({len(f2)} failures)" if f2 else ""))
    for f in (f1 + f2)[:8]:
        print("   ", f.replace("\n", "\n    "))
    print(f"\n{len(vol_cases) + len(par_cases)} cases in {time.time() - t0:.0f}s")
    sys.exit(1 if f1 or f2 else 0)


if __name__ == "__main__":
    main()
