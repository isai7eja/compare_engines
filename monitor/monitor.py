#!/usr/bin/env python3
"""Independent sampler for one benchmark process.

    python monitor/monitor.py --pid PID (--data-dir DIR | --device NAME) --out DIR [--interval 1]

Writes (all RAW CUMULATIVE counters; no derived rates):
    monitor_device.csv   one row per device per sample (device-level series)
    monitor_process.csv  one row per sample for --pid (process-level series)
    monitor_system.csv   system CPU times, memory, data-dir size
    monitor_meta.json    backend, devices, counter sources, known limits

Timestamps: epoch_ms is wall-clock (CLOCK_REALTIME) in milliseconds, the same
clock the harness uses for its epoch_ms, so the series can be joined later.
mono_ns is this process's monotonic clock (informational only).

Runs until SIGTERM/SIGINT (the orchestrator stops it after the harness exits
plus a tail period, so late writeback is captured). With --exit-with-pid it
stops by itself once the pid is gone.
"""
import argparse
import csv
import json
import os
import signal
import sys
import time

import psutil

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from backends import get_backend  # noqa: E402

_stop = False


def _on_signal(signum, frame):
    global _stop
    _stop = True


def dir_usage(path):
    """(apparent_bytes, allocated_bytes, files). st_blocks is in 512-byte units
    on both Linux and macOS."""
    apparent = allocated = files = 0
    stack = [path]
    while stack:
        p = stack.pop()
        try:
            with os.scandir(p) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue  # compaction deleted it mid-walk
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    else:
                        apparent += st.st_size
                        allocated += st.st_blocks * 512
                        files += 1
        except FileNotFoundError:
            continue
    return apparent, allocated, files


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pid", type=int, required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--data-dir")
    g.add_argument("--device", help="device name as in /proc/diskstats (Linux) or diskN (macOS)")
    ap.add_argument("--size-dir", help="directory whose size to track (default: --data-dir)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--exit-with-pid", action="store_true")
    a = ap.parse_args(argv)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    os.makedirs(a.out, exist_ok=True)

    be = get_backend()
    devices = be.resolve_devices(data_dir=a.data_dir, device=a.device)
    size_dir = a.size_dir or a.data_dir

    try:
        proc = psutil.Process(a.pid)
    except psutil.NoSuchProcess:
        raise SystemExit(f"monitor: pid {a.pid} does not exist")

    meta = {
        "pid": a.pid,
        "pid_create_time": proc.create_time(),
        "interval_s": a.interval,
        "devices": devices,
        "size_dir": size_dir,
        "start_epoch_ms": time.time_ns() // 1_000_000,
        "psutil_version": psutil.__version__,
        "python": sys.version,
        "backend_info": be.describe(devices),
        "cpu_count_logical": psutil.cpu_count(),
        "cpu_count_physical": psutil.cpu_count(logical=False),
        "ram_total_bytes": psutil.virtual_memory().total,
    }
    with open(os.path.join(a.out, "monitor_meta.json"), "w") as f:
        json.dump(meta, f, indent=2)

    sys_cpu_fields = list(psutil.cpu_times()._fields)
    dev_cols = be.device_columns()
    proc_cols = be.process_columns()
    extra_cols = be.system_extra_columns()

    fdev = open(os.path.join(a.out, "monitor_device.csv"), "w", newline="")
    fproc = open(os.path.join(a.out, "monitor_process.csv"), "w", newline="")
    fsys = open(os.path.join(a.out, "monitor_system.csv"), "w", newline="")
    wdev, wproc, wsys = csv.writer(fdev), csv.writer(fproc), csv.writer(fsys)
    wdev.writerow(["epoch_ms", "mono_ns", "device"] + dev_cols)
    wproc.writerow(["epoch_ms", "mono_ns", "pid"] + proc_cols +
                   ["cpu_user_s", "cpu_system_s", "rss_bytes", "num_threads"])
    wsys.writerow(["epoch_ms", "mono_ns", "sample_us"] + ["cpu_" + c + "_s" for c in sys_cpu_fields] +
                  ["mem_total_bytes", "mem_available_bytes"] + extra_cols +
                  ["datadir_apparent_bytes", "datadir_allocated_bytes", "datadir_files"])

    pid_alive = True
    next_t = time.monotonic()
    while True:
        t0 = time.monotonic_ns()
        ems = time.time_ns() // 1_000_000
        # Device and process counters first and back to back: they are the
        # ones used for amplification, so their timestamps should be tightest.
        devs = be.read_devices(devices)
        # is_running() compares the pid's creation time with the one psutil
        # recorded at startup, so a reused pid is never mistaken for the harness.
        if pid_alive and not proc.is_running():
            pid_alive = False
        pio = be.read_process(a.pid) if pid_alive else None
        cpu = None
        if pio is not None:
            try:
                ct = proc.cpu_times()
                mi = proc.memory_info()
                cpu = (ct.user, ct.system, mi.rss, proc.num_threads())
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                cpu = None
        if pio is None:
            pid_alive = False
        sct = psutil.cpu_times()
        vm = psutil.virtual_memory()
        extra = be.read_system_extra()
        du = dir_usage(size_dir) if size_dir and os.path.isdir(size_dir) else (None, None, None)
        sample_us = (time.monotonic_ns() - t0) // 1000

        for d in devices:
            wdev.writerow([ems, t0, d] + [devs[d].get(c) for c in dev_cols])
        if pio is not None:
            wproc.writerow([ems, t0, a.pid] + [pio[c] for c in proc_cols] +
                           (list(cpu) if cpu else [None] * 4))
        wsys.writerow([ems, t0, sample_us] + [getattr(sct, c) for c in sys_cpu_fields] +
                      [vm.total, vm.available] + [extra.get(c) for c in extra_cols] + list(du))
        for f in (fdev, fproc, fsys):
            f.flush()

        if _stop or (a.exit_with_pid and not pid_alive):
            break
        next_t += a.interval
        delay = next_t - time.monotonic()
        if delay < 0:  # fell behind; don't burst-catch-up
            next_t = time.monotonic()
            continue
        # Sleep in short slices so SIGTERM ends the loop promptly.
        end = time.monotonic() + delay
        while not _stop and time.monotonic() < end:
            time.sleep(min(0.05, max(0.0, end - time.monotonic())))
        if _stop:
            # one final sample right away so the series ends at stop time
            continue

    for f in (fdev, fproc, fsys):
        f.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
