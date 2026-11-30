#!/usr/bin/env python3
"""Measure the sustained bandwidth ceiling of the data-dir device BEFORE any
measured run, so engine throughput can be stated relative to what the device
can do at all.

    python scripts/device_ceiling.py --data-dir /mnt/nvme/bench [--size 2xRAM] [--runtime 300]

Linux: fio (direct I/O, libaio, iodepth 32, 1 MiB blocks), test size > RAM, long
enough to get past SLC/write caches. Three jobs: sequential write, sequential
read, 50/50 mixed. Per-second bandwidth logs give initial vs steady-state
bandwidth; a sharp drop (cache exhaustion, thermal or cloud throttling) is
flagged.

macOS: fio's fsync does not flush the drive cache on macOS, so a small Python
writer with F_FULLFSYNC (and F_NOCACHE) is used instead. Pilot only.

Output: results/device_ceiling.json (referenced from every run's meta.json).
Verified locally with fio 3.43: --output-format=json gives jobs[].{read,write}.bw_bytes;
write_bw_log lines are "time_ms, KiB/s, direction(0=read,1=write), bs, offset".
TODO(verify): libaio availability and the bw-log column layout on the target
Linux fio build (newer fio may add a priority column; we only read cols 0-2).
"""
import argparse
import fcntl
import glob
import json
import os
import shutil
import subprocess
import sys
import time

import psutil

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from helpers import full_sync, fs_info, now_ms, parse_size, platform_info  # noqa: E402

DROP_WARN = 0.70  # warn if steady-state < 70% of initial bandwidth


def summarize_series(samples):
    """samples: list of (t_s, bytes_per_s). Initial = first 10% of samples
    (at least 3), steady = last 50%."""
    if not samples:
        return {"samples": 0}
    bws = [b for _, b in samples]
    k = max(3, len(bws) // 10)
    initial = sum(bws[:k]) / len(bws[:k])
    tail = bws[len(bws) // 2:]
    steady = sum(tail) / len(tail)
    out = {"samples": len(bws), "initial_bytes_per_s": initial, "steady_bytes_per_s": steady,
           "min_bytes_per_s": min(bws), "max_bytes_per_s": max(bws),
           "steady_over_initial": steady / initial if initial else None}
    out["sharp_drop_warning"] = bool(initial and steady / initial < DROP_WARN)
    return out


# --------------------------------------------------------------------------- Linux / fio
def fio_job(name, rw, path, size, runtime, logdir, ioengine, extra=()):
    prefix = os.path.join(logdir, name)
    cmd = ["fio", f"--name={name}", f"--filename={path}", f"--size={size}", "--bs=1M", f"--rw={rw}",
           "--direct=1", f"--ioengine={ioengine}", "--iodepth=32", f"--runtime={runtime}", "--time_based",
           f"--write_bw_log={prefix}", "--log_avg_msec=1000", "--group_reporting", "--output-format=json",
           *extra]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit(f"fio {name} failed: {p.stderr.strip()}")
    j = json.loads(p.stdout[p.stdout.index("{"):])  # fio may print warnings before the JSON
    job = j["jobs"][0]
    series = {"read": [], "write": []}
    for f in sorted(glob.glob(prefix + "_bw*.log")):
        with open(f) as fh:
            for line in fh:
                c = [x.strip() for x in line.split(",")]
                if len(c) >= 3:
                    d = "read" if c[2] == "0" else "write"
                    series[d].append((int(c[0]) / 1000.0, int(c[1]) * 1024))  # KiB/s -> B/s
    res = {"cmd": cmd, "fio_version": j.get("fio version")}
    for d in ("read", "write"):
        if job[d]["io_bytes"]:
            res[d] = {"bw_bytes_per_s_mean": job[d]["bw_bytes"], "io_bytes": job[d]["io_bytes"],
                      "series": summarize_series(series[d])}
    return res


def linux_ceiling(work, size, runtime):
    if not shutil.which("fio"):
        print("WARNING: fio not found; falling back to the Python writer (no direct I/O)", file=sys.stderr)
        return python_ceiling(work, size, runtime)
    engines = subprocess.run(["fio", "--enghelp"], capture_output=True, text=True).stdout
    ioengine = "libaio" if "libaio" in engines else "psync"
    path = os.path.join(work, "fio.dat")
    logdir = os.path.join(work, "logs")
    os.makedirs(logdir)
    res = {"tool": "fio", "ioengine": ioengine}
    # Sequential write first: it also lays out the file for the read jobs.
    res["seq_write"] = fio_job("seq_write", "write", path, size, runtime, logdir, ioengine, ["--end_fsync=1"])
    res["seq_read"] = fio_job("seq_read", "read", path, size, runtime, logdir, ioengine)
    res["mixed_50_50"] = fio_job("mixed", "rw", path, size, runtime, logdir, ioengine, ["--rwmixread=50"])
    return res


# --------------------------------------------------------------------------- macOS / Python
def _open_nocache(path, flags):
    fd = os.open(path, flags, 0o644)
    if sys.platform == "darwin":
        fcntl.fcntl(fd, fcntl.F_NOCACHE, 1)
    return fd


def _timed_loop(step, size, runtime):
    """Run step() -> bytes until size bytes done or runtime elapsed; per-second series."""
    t0 = time.monotonic()
    win_t, win_b, done, series = t0, 0, 0, []
    while done < size and time.monotonic() - t0 < runtime:
        n = step(done)
        done += n
        win_b += n
        now = time.monotonic()
        if now - win_t >= 1.0:
            series.append((now - t0, win_b / (now - win_t)))
            win_t, win_b = now, 0
    el = time.monotonic() - t0
    return {"io_bytes": done, "elapsed_s": el, "bw_bytes_per_s_mean": done / el if el else None,
            "series": summarize_series(series)}


def python_ceiling(work, size, runtime, sync_every=64 << 20, block=1 << 20):
    path = os.path.join(work, "py.dat")
    buf = os.urandom(block)
    res = {"tool": "python F_FULLFSYNC writer" if sys.platform == "darwin" else "python fsync writer",
           "block": block, "sync_every": sync_every}

    fd = _open_nocache(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    state = {"since": 0}

    def wstep(_):
        n = os.write(fd, buf)
        state["since"] += n
        if state["since"] >= sync_every:
            full_sync(fd)  # durable, like the engines' commits
            state["since"] = 0
        return n
    res["seq_write"] = {"write": _timed_loop(wstep, size, runtime)}
    full_sync(fd)
    os.close(fd)
    written = os.path.getsize(path)

    fd = _open_nocache(path, os.O_RDONLY)
    if hasattr(os, "posix_fadvise"):
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)

    def rstep(done):
        b = os.pread(fd, block, done % max(written - block, 1))
        return len(b) or block
    res["seq_read"] = {"read": _timed_loop(rstep, written, runtime),
                       "note": "macOS: pages written moments ago may still be cached; read ceiling is optimistic"}
    os.close(fd)

    fd = _open_nocache(path, os.O_RDWR)
    state["since"] = 0

    def mstep(done):
        off = done % max(written - block, 1)
        if (done // block) % 2:
            n = os.pwrite(fd, buf, off)
            state["since"] += n
            if state["since"] >= sync_every:
                full_sync(fd)
                state["since"] = 0
            return n
        return len(os.pread(fd, block, off)) or block
    res["mixed_50_50"] = {"readwrite": _timed_loop(mstep, size, runtime)}
    os.close(fd)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--size", default=None, help="test size (default: 2x RAM on Linux, 4GiB on macOS)")
    ap.add_argument("--runtime", type=float, default=None, help="seconds per job (default 300 Linux, 30 macOS)")
    ap.add_argument("--out", default=os.path.join(ROOT, "results"))
    a = ap.parse_args()

    ram = psutil.virtual_memory().total
    linux = sys.platform.startswith("linux")
    size = parse_size(a.size) if a.size else (2 * ram if linux else 4 << 30)
    runtime = a.runtime or (300 if linux else 30)
    data_dir = os.path.abspath(a.data_dir)
    free = shutil.disk_usage(data_dir).free
    if size > 0.8 * free:
        raise SystemExit(f"device_ceiling: size {size} exceeds 80% of free space {free}")
    warnings = []
    if size <= ram:
        warnings.append(f"test size {size} <= RAM {ram}: page cache / device caches may inflate results")

    work = os.path.join(data_dir, f".device_ceiling_{time.strftime('%Y%m%dT%H%M%S')}")
    os.makedirs(work)
    start = now_ms()
    try:
        res = linux_ceiling(work, size, int(runtime)) if linux else python_ceiling(work, size, runtime)
    finally:
        shutil.rmtree(work, ignore_errors=True)  # only our own scratch dir

    for job in ("seq_write", "seq_read", "mixed_50_50"):
        for d, v in res.get(job, {}).items():
            if isinstance(v, dict) and v.get("series", {}).get("sharp_drop_warning"):
                warnings.append(f"{job}/{d}: steady-state bandwidth fell below {DROP_WARN:.0%} of initial")
    doc = {"start_epoch_ms": start, "end_epoch_ms": now_ms(), "size_bytes": size, "runtime_s_per_job": runtime,
           "ram_bytes": ram, "platform": platform_info(), "filesystem": fs_info(data_dir), "results": res,
           "warnings": warnings}
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, "device_ceiling.json")
    with open(path, "w") as f:
        json.dump(doc, f, indent=2)
    for job in ("seq_write", "seq_read", "mixed_50_50"):
        for d, v in res.get(job, {}).items():
            if isinstance(v, dict) and "bw_bytes_per_s_mean" in v:
                s = v["series"]
                print(f"{job:12} {d:9} mean={v['bw_bytes_per_s_mean']/1e6:9.1f} MB/s  "
                      f"initial={s.get('initial_bytes_per_s', 0)/1e6:9.1f}  steady={s.get('steady_bytes_per_s', 0)/1e6:9.1f}")
    for w in warnings:
        print("WARNING:", w)
    print("written", path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
