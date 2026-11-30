#!/usr/bin/env python3
"""Counter calibration: write a KNOWN number of bytes (with fsync) into the data
dir from a child process, watch it with the real monitor, and report how far the
monitor's cumulative device- and process-level counters moved.

    python scripts/calibrate.py --data-dir /mnt/nvme/bench [--bytes 1GiB] [--out results]

Fails loudly (exit 1) if a counter does not move or falls outside tolerance.
Run before any measured run; the orchestrator records the result in meta.json.

On Linux this also verifies the 512-byte /proc/diskstats sector assumption: if
sectors were a different unit the device delta would be off by a large factor.
"""
import argparse
import csv
import fcntl
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from helpers import parse_size, full_sync, now_ms, platform_info  # noqa: E402

# Tolerances. The device sees filesystem metadata/journal writes on top of the
# payload, and on macOS the whole OS shares the disk, so the device ratio is
# allowed to exceed 1 more than it may fall below it.
DEV_LOW, DEV_HIGH = 0.98, 1.15 if sys.platform == "darwin" else 1.05
PROC_TOL = 0.02


def wait_gate(gate):
    """Block until the parent creates `gate`. The parent does so only after the
    monitor has written its first (baseline) sample, so no I/O precedes it."""
    while not os.path.exists(gate):
        time.sleep(0.01)


def writer(path, total, block, sync_every, gate):
    """Child process: write `total` bytes in `block` chunks, durable sync every
    `sync_every` bytes and at the end, then linger so the monitor's last sample
    sees the final counter values."""
    buf = os.urandom(block)  # incompressible
    wait_gate(gate)
    start_ms = now_ms()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    written = since = 0
    while written < total:
        n = os.write(fd, buf[: min(block, total - written)])
        written += n
        since += n
        if since >= sync_every:
            full_sync(fd)
            since = 0
    full_sync(fd)
    os.close(fd)
    print(json.dumps({"written": written, "start_epoch_ms": start_ms, "end_epoch_ms": now_ms()}), flush=True)
    time.sleep(float(os.environ.get("CAL_LINGER_S", "3")))


def reader(path, block, gate):
    """Child process: read the file back bypassing the page cache where the
    OS allows (F_NOCACHE on macOS; POSIX_FADV_DONTNEED first on Linux)."""
    wait_gate(gate)
    fd = os.open(path, os.O_RDONLY)
    if sys.platform == "darwin":
        fcntl.fcntl(fd, fcntl.F_NOCACHE, 1)
    elif hasattr(os, "posix_fadvise"):
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    total = 0
    while True:
        b = os.read(fd, block)
        if not b:
            break
        total += len(b)
    os.close(fd)
    print(json.dumps({"read": total}), flush=True)
    time.sleep(float(os.environ.get("CAL_LINGER_S", "3")))


def wait_first_sample(mon_out, mon, timeout=60):
    """Wait until the monitor has written at least one data row (its baseline)."""
    path = os.path.join(mon_out, "monitor_device.csv")
    t_end = time.time() + timeout
    while time.time() < t_end:
        if mon.poll() is not None:
            raise SystemExit(f"monitor exited early rc={mon.returncode}")
        try:
            with open(path) as f:
                if sum(1 for _ in f) >= 2:
                    return
        except FileNotFoundError:
            pass
        time.sleep(0.02)
    raise SystemExit("monitor produced no baseline sample in time")


def run_monitored(cmd, data_dir, mon_out, interval):
    gate = os.path.join(mon_out, ".start_gate")
    os.makedirs(mon_out, exist_ok=True)
    child = subprocess.Popen(cmd + [gate], stdout=subprocess.PIPE, text=True)
    mon = subprocess.Popen([sys.executable, os.path.join(ROOT, "monitor", "monitor.py"), "--pid", str(child.pid),
                            "--data-dir", data_dir, "--out", mon_out, "--interval", str(interval)])
    wait_first_sample(mon_out, mon)
    open(gate, "w").close()
    out, _ = child.communicate()
    time.sleep(interval * 2)  # tail: catch late writeback on the device series
    mon.terminate()
    mon.wait(timeout=30)
    if child.returncode != 0 or mon.returncode != 0:
        raise SystemExit(f"calibrate: child rc={child.returncode} monitor rc={mon.returncode}")
    return json.loads(out.strip().splitlines()[-1])


def load_csv(path):
    with open(path) as f:
        return list(csv.DictReader(f))


def device_bytes(row, field):
    """Bytes from a device row for 'written'/'read', per backend."""
    if "sectors_written" in row:  # Linux
        return int(row["sectors_" + field]) * 512  # TODO(verify) 512 -> confirmed by this script
    return int(row["bytes_" + ("written" if field == "written" else "read")])  # macOS ioreg


def device_delta(rows, dev, field):
    """Cumulative delta over the whole monitored period; fails on bad rows."""
    rs = [r for r in rows if r["device"] == dev]
    for a, b in zip(rs, rs[1:]):
        if int(b["epoch_ms"]) <= int(a["epoch_ms"]):
            raise SystemExit("calibrate: non-increasing timestamps in monitor_device.csv")
        if device_bytes(b, field) < device_bytes(a, field):
            raise SystemExit("calibrate: device counter decreased (wrap/reset?)")
    return device_bytes(rs[-1], field) - device_bytes(rs[0], field)


def windowed_integral(rows, dev, field, t0_ms, t1_ms):
    """Integrate per-interval bandwidth (Δbytes / actual Δt) over the WRITER's
    own active window [t0, t1] (writer clock), weighting partial intervals by
    overlap and assuming uniform rate inside an interval -- exactly what
    analysis does when it slices a series by harness timestamps. Compared with
    the known byte count this tests clock alignment between processes and the
    rate formula; the error is reported (sampling smear makes it non-zero)."""
    rs = [r for r in rows if r["device"] == dev]
    total = 0.0
    for a, b in zip(rs, rs[1:]):
        ta, tb = int(a["epoch_ms"]), int(b["epoch_ms"])
        rate = (device_bytes(b, field) - device_bytes(a, field)) / ((tb - ta) / 1000.0)
        overlap = max(0, min(tb, t1_ms) - max(ta, t0_ms)) / 1000.0
        total += rate * overlap
    return total


def proc_delta(rows, field):
    key = {"written": ("write_bytes", "ri_diskio_byteswritten"), "read": ("read_bytes", "ri_diskio_bytesread")}[field]
    k = key[0] if key[0] in rows[0] else key[1]
    return int(rows[-1][k]) - int(rows[0][k]), k


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir")
    ap.add_argument("--bytes", default="1GiB")
    ap.add_argument("--block", default="1MiB")
    ap.add_argument("--sync-every", default="64MiB")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--out", default=os.path.join(ROOT, "results"))
    ap.add_argument("--skip-read", action="store_true")
    ap.add_argument("--_writer", nargs=5, help=argparse.SUPPRESS)
    ap.add_argument("--_reader", nargs=3, help=argparse.SUPPRESS)
    a = ap.parse_args()

    if a._writer:
        return writer(a._writer[0], int(a._writer[1]), int(a._writer[2]), int(a._writer[3]), a._writer[4])
    if a._reader:
        return reader(a._reader[0], int(a._reader[1]), a._reader[2])

    if not a.data_dir:
        ap.error("--data-dir is required")
    total, block, sync_every = parse_size(a.bytes), parse_size(a.block), parse_size(a.sync_every)
    data_dir = os.path.abspath(a.data_dir)
    stamp = time.strftime("%Y%m%dT%H%M%S")
    work = os.path.join(data_dir, f".calibration_{stamp}")
    os.makedirs(work)
    target = os.path.join(work, "payload.bin")
    mon_w = os.path.join(a.out, f"calibration_{stamp}", "write")
    mon_r = os.path.join(a.out, f"calibration_{stamp}", "read")

    res = {"start_epoch_ms": now_ms(), "known_bytes": total, "block": block, "sync_every": sync_every,
           "platform": platform_info(), "data_dir": data_dir, "checks": {}, "pass": True}
    failures = []
    try:
        w = run_monitored([sys.executable, __file__, "--_writer", target, str(total), str(block), str(sync_every)],
                          data_dir, mon_w, a.interval)
        res["writer"] = w
        drows, prows = load_csv(os.path.join(mon_w, "monitor_device.csv")), load_csv(
            os.path.join(mon_w, "monitor_process.csv"))
        if len(prows) < 2:
            failures.append("monitor captured fewer than 2 process samples")
        else:
            pdelta, pkey = proc_delta(prows, "written")
            err = pdelta / total - 1
            ok = pdelta > 0 and abs(err) <= PROC_TOL
            res["checks"]["process_write"] = {"counter": pkey, "delta_bytes": pdelta, "ratio": pdelta / total,
                                              "rel_error": err, "tolerance": PROC_TOL, "pass": ok}
            if pdelta == 0:
                failures.append(f"process counter {pkey} did not move")
            elif not ok:
                failures.append(f"process write counter off by {err:+.2%}")
        for dev in sorted({r["device"] for r in drows}):
            cum = device_delta(drows, dev, "written")
            integ = windowed_integral(drows, dev, "written", w["start_epoch_ms"], w["end_epoch_ms"])
            ratio = cum / total
            ok = cum > 0 and DEV_LOW <= ratio <= DEV_HIGH
            res["checks"][f"device_write[{dev}]"] = {
                "delta_bytes": cum, "ratio": ratio, "tolerance": [DEV_LOW, DEV_HIGH], "pass": ok,
                "bandwidth_integrated_over_writer_window_bytes": integ,
                "bandwidth_integration_rel_error": integ / total - 1,
                "bandwidth_integration_note": "reported, not gated: 1-s sampling smears the window edges"}
            if cum == 0:
                failures.append(f"device counter for {dev} did not move")
            elif not ok:
                failures.append(f"device {dev} write ratio {ratio:.3f} outside [{DEV_LOW}, {DEV_HIGH}]")

        if not a.skip_read:
            r = run_monitored([sys.executable, __file__, "--_reader", target, str(block)], data_dir, mon_r, a.interval)
            drows = load_csv(os.path.join(mon_r, "monitor_device.csv"))
            prows = load_csv(os.path.join(mon_r, "monitor_process.csv"))
            rd = {"read_bytes_app": r["read"]}
            if len(prows) >= 2:
                pdelta, pkey = proc_delta(prows, "read")
                rd["process"] = {"counter": pkey, "delta_bytes": pdelta, "ratio": pdelta / total}
            for dev in sorted({x["device"] for x in drows}):
                cum = device_delta(drows, dev, "read")
                rd[f"device[{dev}]"] = {"delta_bytes": cum, "ratio": cum / total}
            # Reads are a WARNING only: cache bypass is best-effort.
            rd["note"] = "warn-only: page-cache bypass is best effort; ratio << 1 means reads were served from cache"
            res["checks"]["read"] = rd
    finally:
        try:
            os.remove(target)
            os.rmdir(work)
        except OSError:
            pass

    res["failures"] = failures
    res["pass"] = not failures
    res["end_epoch_ms"] = now_ms()
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, f"calibration_{stamp}.json")
    with open(path, "w") as f:
        json.dump(res, f, indent=2)
    with open(os.path.join(a.out, "calibration_latest.json"), "w") as f:
        json.dump(dict(res, path=path), f, indent=2)
    print(json.dumps(res["checks"], indent=2))
    print(("PASS" if res["pass"] else "FAIL") + f": calibration written to {path}")
    for msg in failures:
        print("  FAIL:", msg)
    return 0 if res["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
