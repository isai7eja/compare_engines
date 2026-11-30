#!/usr/bin/env python3
"""Validate one run folder (or several). Prints PASS / WARN / FAIL per check;
exits 1 if any check FAILs. WARNs do not fail the run but must be read.

    python analysis/check_run.py results/<run_id> [results/<run_id> ...]

Checks: expected files exist; CSVs parse; timestamps monotonic; cumulative
counters never decrease; monitor baseline precedes the start gate; harness and
monitor time ranges overlap (and the monitor covers the harness); final logical
bytes and op counts match summary.json; histogram counts match op counts;
harness status/validity; dataset-vs-RAM; harness and system CPU saturation;
cache drop and calibration status.
"""
import json
import os
import sys

import pandas as pd

HARNESS_CUM = ["cum_ops", "cum_write_ops", "cum_read_ops", "cum_scan_ops", "cum_logical_bytes_written",
               "cum_logical_bytes_read", "cum_commits", "cum_not_found", "cum_gen_ns"]
DEVICE_GAUGES = {"ios_in_progress"}  # everything else in monitor_device.csv is cumulative
PROCESS_GAUGES = {"rss_bytes", "num_threads", "ri_phys_footprint"}
ROCKSDB_CUM = ["rocksdb.bytes.written", "rocksdb.wal.bytes", "rocksdb.wal.synced", "rocksdb.flush.write.bytes",
               "rocksdb.compact.read.bytes", "rocksdb.compact.write.bytes", "rocksdb.stall.micros",
               "rocksdb.blobdb.blob.file.bytes.written", "rocksdb.bytes.read", "rocksdb.block.cache.hit",
               "rocksdb.block.cache.miss", "rocksdb.bloom.filter.useful"]
LMDB_CUM = ["lmdb.last_txnid"]
CPU_WARN = 0.90  # harness is single-threaded: >0.9 cores busy means CPU-bound


class Report:
    def __init__(self, run_dir):
        self.run_dir = run_dir
        self.rows = []

    def add(self, status, name, detail=""):
        self.rows.append((status, name, detail))

    def ok(self, cond, name, detail="", warn=False):
        self.add("PASS" if cond else ("WARN" if warn else "FAIL"), name, detail)
        return cond

    @property
    def failed(self):
        return any(s == "FAIL" for s, _, _ in self.rows)

    def print(self):
        print(f"== {self.run_dir}")
        for s, n, d in self.rows:
            print(f"  {s:4}  {n}" + (f": {d}" if d else ""))
        print(f"  => {'FAIL' if self.failed else 'PASS'}")


def monotonic(df, col, strict=False):
    d = df[col].diff().dropna()
    return bool((d > 0).all() if strict else (d >= 0).all())


def check(run_dir):
    R = Report(run_dir)
    p = lambda f: os.path.join(run_dir, f)  # noqa: E731

    # ---- files
    base = ["summary.json", "meta.json", "harness_timeseries.csv", "engine_stats_timeseries.csv",
            "monitor_device.csv", "monitor_process.csv", "monitor_system.csv", "monitor_meta.json",
            "stdout.log", "stderr.log", "config.json"]
    missing = [f for f in base if not os.path.exists(p(f))]
    if not R.ok(not missing, "required files exist", ", ".join(missing)):
        if "summary.json" in missing or "harness_timeseries.csv" in missing:
            return R
    summary = json.load(open(p("summary.json")))
    meta = json.load(open(p("meta.json"))) if os.path.exists(p("meta.json")) else {}
    phases = summary.get("phases", [])
    per_phase = []
    for ph in phases:
        for f in (f"latency_hist_{ph['name']}.csv", f"latency_hist_{ph['name']}_commit.csv",
                  f"engine_stats_{ph['name']}.txt"):
            if not os.path.exists(p(f)):
                per_phase.append(f)
    R.ok(not per_phase, "per-phase files exist", ", ".join(per_phase))

    # ---- harness status
    R.ok(summary.get("status") == "ok", "harness status ok", f"status={summary.get('status')} {summary.get('error', '')}")
    bad = [ph["name"] for ph in phases if not ph.get("valid")]
    R.ok(not bad, "all phases valid (no unexpected misses/short scans/interrupts)", ", ".join(bad))
    n_cfg = len(summary.get("config", {}).get("phases", []))
    R.ok(len(phases) == n_cfg, "all configured phases ran", f"{len(phases)}/{n_cfg}")

    # ---- CSVs parse
    dfs = {}
    for f in ["harness_timeseries.csv", "engine_stats_timeseries.csv", "monitor_device.csv",
              "monitor_process.csv", "monitor_system.csv"]:
        try:
            dfs[f] = pd.read_csv(p(f))
            R.ok(len(dfs[f]) > 0, f"{f} parses and is non-empty", f"{len(dfs[f])} rows")
        except Exception as e:  # noqa: BLE001
            R.add("FAIL", f"{f} parses", str(e))
    if any(f not in dfs for f in ["harness_timeseries.csv", "monitor_device.csv", "monitor_process.csv"]):
        return R
    H, D, P, S = (dfs["harness_timeseries.csv"], dfs["monitor_device.csv"], dfs["monitor_process.csv"],
                  dfs.get("monitor_system.csv"))
    E = dfs.get("engine_stats_timeseries.csv")

    # ---- timestamps
    R.ok(monotonic(H, "epoch_ms") and monotonic(H, "mono_ns", strict=True), "harness timestamps monotonic")
    if E is not None and len(E):
        R.ok(monotonic(E, "epoch_ms") and monotonic(E, "mono_ns", strict=True), "engine-stats timestamps monotonic")
    dev_ok = all(monotonic(g, "epoch_ms") and monotonic(g, "mono_ns", strict=True) for _, g in D.groupby("device"))
    R.ok(dev_ok, "device timestamps monotonic (per device)")
    R.ok(monotonic(P, "epoch_ms") and monotonic(P, "mono_ns", strict=True), "process timestamps monotonic")
    if S is not None:
        R.ok(monotonic(S, "epoch_ms") and monotonic(S, "mono_ns", strict=True), "system timestamps monotonic")
    # Interval regularity: detect sampling gaps (> 3x interval) that smear rates.
    iv = meta.get("config", {}).get("interval_ms", 1000)
    gaps = int((H["epoch_ms"].diff() > 3 * iv).sum())
    R.ok(gaps == 0, "harness sampling has no gaps > 3x interval", f"{gaps} gaps", warn=True)

    # ---- cumulative counters never decrease
    dec = [c for c in HARNESS_CUM if c in H and not monotonic(H, c)]
    R.ok(not dec, "harness cumulative counters never decrease", ", ".join(dec))
    dec = []
    for dev, g in D.groupby("device"):
        for c in g.columns:
            if c in ("epoch_ms", "mono_ns", "device") or c in DEVICE_GAUGES or g[c].isna().all():
                continue
            if not monotonic(g.dropna(subset=[c]), c):
                dec.append(f"{dev}.{c}")
    R.ok(not dec, "device cumulative counters never decrease", ", ".join(dec))
    dec = [c for c in P.columns if c not in ("epoch_ms", "mono_ns", "pid") and c not in PROCESS_GAUGES
           and not P[c].isna().all() and not monotonic(P.dropna(subset=[c]), c)]
    R.ok(not dec, "process cumulative counters never decrease", ", ".join(dec))
    if E is not None and len(E):
        cols = [c for c in ROCKSDB_CUM + LMDB_CUM if c in E]
        dec = [c for c in cols if not monotonic(E, c)]
        R.ok(not dec, "engine cumulative stats never decrease", ", ".join(dec) or f"{len(cols)} checked")
    if S is not None:
        cpu = [c for c in S.columns if c.startswith("cpu_")]
        dec = [c for c in cpu if not monotonic(S, c)]
        R.ok(not dec, "system CPU times never decrease", ", ".join(dec))

    # ---- time coverage
    h0, h1 = H["epoch_ms"].min(), H["epoch_ms"].max()
    m0, m1 = D["epoch_ms"].min(), D["epoch_ms"].max()
    overlap = max(0, min(h1, m1) - max(h0, m0))
    R.ok(overlap > 0, "harness and monitor time ranges overlap", f"overlap {overlap / 1000:.1f}s")
    gate = meta.get("gate_open_epoch_ms") or summary.get("start_gate_released_epoch_ms")
    if gate:
        R.ok(m0 <= gate, "monitor baseline sample precedes start gate", f"baseline {m0} gate {gate}")
    else:
        R.add("WARN", "monitor baseline sample precedes start gate", "no gate timestamp recorded")
    R.ok(m1 >= h1, "monitor covers the end of the harness series", f"monitor end {m1} harness end {h1}")
    if meta.get("harness_end_epoch_ms"):
        R.ok(m1 >= meta["harness_end_epoch_ms"], "monitor ran past harness exit (tail captured)", warn=True)

    # ---- totals match summary
    last = H.iloc[-1]
    lw = sum(ph["logical_bytes_written"] for ph in phases)
    lr = sum(ph["logical_bytes_read"] for ph in phases)
    ops = sum(ph["ops"] for ph in phases)
    R.ok(int(last["cum_logical_bytes_written"]) == lw, "final logical bytes written match summary",
         f"csv {int(last['cum_logical_bytes_written'])} summary {lw}")
    R.ok(int(last["cum_logical_bytes_read"]) == lr, "final logical bytes read match summary",
         f"csv {int(last['cum_logical_bytes_read'])} summary {lr}")
    R.ok(int(last["cum_ops"]) == ops, "final op count matches summary", f"csv {int(last['cum_ops'])} summary {ops}")
    ld = [ph for ph in phases if ph["workload"] == "load"]
    if ld:
        exp = summary["derived"]["logical_dataset_bytes"]
        R.ok(ld[0]["logical_bytes_written"] == exp, "load wrote the full dataset", f"{ld[0]['logical_bytes_written']} / {exp}")
    hist_bad = []
    for ph in phases:
        f = p(f"latency_hist_{ph['name']}.csv")
        if os.path.exists(f):
            n = int(pd.read_csv(f)["count"].sum())
            if n != ph["ops"]:
                hist_bad.append(f"{ph['name']}: hist {n} vs ops {ph['ops']}")
    R.ok(not hist_bad, "latency histogram counts match op counts", "; ".join(hist_bad))
    # interval rows add up to the phase histograms
    iv_sum = int(H["interval_lat_count"].sum())
    R.ok(iv_sum == ops, "sum of interval latency counts equals total ops", f"{iv_sum} vs {ops}")

    # ---- process tail (summary's exit counters >= last monitor sample)
    pe = summary.get("process_io_at_exit") or {}
    wkey = "write_bytes" if "write_bytes" in P else "ri_diskio_byteswritten"
    if wkey in pe:
        R.ok(pe[wkey] >= int(P[wkey].iloc[-1]), "process I/O at exit >= last monitor sample",
             f"exit {pe[wkey]} last sample {int(P[wkey].iloc[-1])}")

    # ---- warnings: dataset vs RAM, CPU saturation, cache drop, calibration
    usable = meta.get("usable_ram_bytes")
    logical = summary.get("derived", {}).get("logical_dataset_bytes")
    if usable and logical:
        R.ok(logical > usable, "dataset larger than usable RAM",
             f"dataset {logical / 2**30:.2f} GiB vs usable {usable / 2**30:.2f} GiB", warn=True)
    if {"cpu_user_s", "cpu_system_s"} <= set(P.columns) and len(P) >= 2:
        cpu = (P["cpu_user_s"] + P["cpu_system_s"]).diff()
        dt = P["epoch_ms"].diff() / 1000.0
        share = (cpu / dt).dropna()
        hi = float((share > CPU_WARN).mean()) if len(share) else 0.0
        R.ok(hi < 0.5, "harness not CPU-bound", f"{hi:.0%} of intervals > {CPU_WARN} cores; "
             f"median {share.median():.2f} cores", warn=True)
    if S is not None and "cpu_idle_s" in S and len(S) >= 2:
        tot = S[[c for c in S.columns if c.startswith("cpu_") and c.endswith("_s")]].sum(axis=1).diff()
        idle = S["cpu_idle_s"].diff()
        frac = float((idle / tot).dropna().median())
        R.ok(frac > 0.10, "system CPU not saturated", f"median idle {frac:.0%}", warn=True)
    dc = meta.get("drop_caches", {})
    R.ok(bool(dc.get("ok")), "caches dropped before run", dc.get("stderr", "")[:80], warn=True)
    cal = meta.get("calibration", {})
    R.ok(bool(cal.get("pass")), "calibration passed before run", cal.get("path", ""), warn=True)
    allocs = {ph["name"]: ph.get("timed_region_allocations") for ph in phases}
    if summary.get("engine") == "null":
        R.ok(all(v == 0 for v in allocs.values()), "no allocation in timed loop (null engine)", str(allocs))
    return R


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    failed = False
    for d in argv:
        r = check(d)
        r.print()
        failed |= r.failed
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
