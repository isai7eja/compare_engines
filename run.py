#!/usr/bin/env python3
"""Orchestrator: expands a run matrix, runs each (engine, config, repeat) with
the harness and the monitor as independent processes, and stores everything
under results/<run_id>/.

    python run.py --matrix configs/pilot.json [--dry-run] [--data-dir DIR]
                  [--mem-limit 8G] [--pin-harness 2-3] [--pin-monitor 1] [--only REGEX]

Per run:
  1. wipe the data dir contents (only if it carries our marker file)
  2. sync + drop caches (Linux: sudo -n; macOS: sudo -n purge), logged
  3. start the harness behind a start gate, start the monitor on its pid,
     wait for the monitor's baseline sample, then open the gate
  4. wait for the harness; os.sync(); tail period; stop the monitor
  5. write meta.json, run analysis/check_run.py, append to results/runs_index.jsonl

Repeats are interleaved across engines and configs (shuffled per repeat round
with a fixed seed) so thermal / noisy-neighbour drift does not line up with
one engine.
"""
import argparse
import copy
import hashlib
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time

import psutil

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from helpers import fs_info, git_hash, load_json, now_ms, parse_size, platform_info, run  # noqa: E402

BENCH = os.path.join(ROOT, "bench", "build", "bench")
MONITOR = os.path.join(ROOT, "monitor", "monitor.py")
CHECK = os.path.join(ROOT, "analysis", "check_run.py")
MARKER = ".bench_data_dir"
LINUX = sys.platform.startswith("linux")


def log(msg):
    print(f"[run.py {time.strftime('%H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------------------- matrix expansion
def deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def resolve_dataset(spec, usable_ram):
    """'2xRAM' -> 2 * usable RAM (mem limit if set, else physical RAM)."""
    if isinstance(spec, str):
        m = re.fullmatch(r"\s*([0-9.]+)\s*x\s*RAM\s*", spec, re.I)
        if m:
            return int(float(m.group(1)) * usable_ram)
        return parse_size(spec)
    return int(spec)


def expand(matrix, usable_ram):
    """Matrix -> list of run dicts (unordered)."""
    engine_files = {e: load_json(os.path.join(ROOT, p)) for e, p in matrix["engine_option_files"].items()}
    runs = []
    for ent in matrix["entries"]:
        engines = ent.get("engines") or [ent["engine"]]
        for eng in engines:
            cfg = copy.deepcopy(matrix["base"])
            for k in ("value_size", "key_size", "key_pattern", "seed", "interval_ms"):
                if k in ent:
                    cfg[k] = ent[k]
            sync = ent.get("sync", matrix.get("sync"))
            cfg["sync_every_n_ops"], cfg["durable"] = sync["sync_every_n_ops"], sync["durable"]
            cfg["phases"] = copy.deepcopy(matrix["workloads"][ent["workload"]])
            ds = ent.get("dataset_bytes", matrix.get("dataset_bytes"))
            cfg.pop("num_records", None)
            cfg.pop("dataset_bytes", None)
            if "num_records" in ent:
                cfg["num_records"] = ent["num_records"]
            else:
                cfg["dataset_bytes"] = resolve_dataset(ds, usable_ram)
            eo = deep_merge(engine_files[eng], (ent.get("engine_options") or {}).get(eng))
            cfg["engine_options"] = {eng: eo}
            for rep in range(ent.get("repeats", 1)):
                runs.append({"entry": ent["id"], "group": ent.get("group", ""), "engine": eng, "repeat": rep,
                             "config": cfg})
    return runs


def order_runs(runs, seed):
    """Interleave: round r contains every (entry, engine) with repeat r, in a
    seeded shuffled order. Never all of one engine first."""
    rng = random.Random(seed)
    rounds = {}
    for r in runs:
        rounds.setdefault(r["repeat"], []).append(r)
    ordered = []
    for rep in sorted(rounds):
        batch = rounds[rep][:]
        rng.shuffle(batch)
        ordered += batch
    return ordered


# --------------------------------------------------------------------------- system actions
def check_data_dir(d):
    d = os.path.realpath(d)
    forbidden = {"/", os.path.realpath(os.path.expanduser("~")), os.path.realpath(ROOT)}
    if d in forbidden or os.path.realpath(ROOT).startswith(d + os.sep):
        raise SystemExit(f"refusing to use {d} as data dir (too broad / contains the repo)")
    os.makedirs(d, exist_ok=True)
    marker = os.path.join(d, MARKER)
    if not os.path.exists(marker):
        entries = [e for e in os.listdir(d) if not e.startswith(".calibration") and not e.startswith(".device_ceiling")]
        if entries:
            raise SystemExit(f"data dir {d} is not empty and has no {MARKER} marker; refusing to wipe it. "
                             f"Empty it yourself or create the marker if it is really ours.")
        open(marker, "w").write("created by run.py; contents of this directory are wiped before every run\n")
    return d


def wipe_data_dir(d):
    if not os.path.exists(os.path.join(d, MARKER)):
        raise SystemExit(f"marker missing in {d}; not wiping")
    for name in os.listdir(d):
        if name == MARKER:
            continue
        p = os.path.join(d, name)
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p)
        else:
            os.remove(p)


def drop_caches():
    os.sync()
    if LINUX:
        helper = "/usr/local/sbin/bench-drop-caches"  # see SETUP.md (sudoers allows only this)
        cmd = (["sudo", "-n", helper] if os.path.exists(helper)
               else ["sudo", "-n", "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"])
    else:
        cmd = ["sudo", "-n", "purge"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        ok = p.returncode == 0
        return {"cmd": cmd, "ok": ok, "stderr": p.stderr.strip()[:300]}
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"cmd": cmd, "ok": False, "stderr": str(e)}


def harness_prefix(args):
    """taskset / memory-limit wrappers (Linux only). Both exec the next command,
    so the harness keeps the pid we launch. TODO(verify): systemd-run --scope
    execs in place and the user manager delegates the memory controller."""
    pre, notes = [], []
    if args.mem_limit:
        if LINUX:
            lim = str(parse_size(args.mem_limit))
            pre += ["systemd-run", "--user", "--scope", "--quiet", "-p", f"MemoryMax={lim}", "-p", "MemorySwapMax=0"]
        else:
            notes.append("mem-limit skipped: not supported on macOS")
    if args.pin_harness:
        if LINUX:
            pre += ["taskset", "-c", args.pin_harness]
        else:
            notes.append("harness pinning skipped: taskset unavailable on macOS")
    return pre, notes


def find_bench_pid(popen):
    """The pid of the actual bench process (wrappers exec, but be defensive)."""
    for _ in range(200):
        try:
            p = psutil.Process(popen.pid)
            if p.name().startswith("bench"):
                return p.pid
            for c in p.children(recursive=True):
                if c.name().startswith("bench"):
                    return c.pid
        except psutil.NoSuchProcess:
            break
        time.sleep(0.02)
    raise SystemExit("could not find the bench process")


def wait_baseline(run_dir, mon, timeout=60):
    path = os.path.join(run_dir, "monitor_device.csv")
    t_end = time.time() + timeout
    while time.time() < t_end:
        if mon.poll() is not None:
            raise SystemExit(f"monitor exited early rc={mon.returncode}")
        if os.path.exists(path):
            with open(path) as f:
                if sum(1 for _ in f) >= 2:
                    return
        time.sleep(0.02)
    raise SystemExit("monitor produced no baseline sample")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def ref_file(path):
    if not os.path.exists(path):
        return {"path": path, "exists": False}
    d = load_json(path)
    return {"path": path, "exists": True, "sha256": sha256(path), "pass": d.get("pass"),
            "start_epoch_ms": d.get("start_epoch_ms"), "warnings": d.get("warnings"), "checks": d.get("checks"),
            "data_dir": d.get("data_dir") or (d.get("filesystem") or {}).get("path")}


# --------------------------------------------------------------------------- one run
def run_one(r, idx, total, args, ctx):
    eng = r["engine"]
    run_id = f"{ctx['matrix_name']}_{idx:03d}_{r['entry']}_{eng}_r{r['repeat']}_{time.strftime('%Y%m%dT%H%M%S')}"
    run_dir = os.path.join(args.results, run_id)
    os.makedirs(run_dir)
    cfg_path = os.path.join(run_dir, "config.json")
    with open(cfg_path, "w") as f:
        json.dump(r["config"], f, indent=2)

    log(f"[{idx + 1}/{total}] {run_id}")
    wipe_data_dir(ctx["data_dir"])
    caches = drop_caches()
    if not caches["ok"]:
        log(f"  WARNING: cache drop unavailable ({caches['stderr'][:80]}); logged in meta.json")

    pre, notes = harness_prefix(args)
    gate = os.path.join(run_dir, ".start_gate")
    hcmd = pre + [BENCH, "--engine", eng, "--config", cfg_path, "--data-dir", ctx["data_dir"], "--out", run_dir,
                  "--start-gate", gate]
    cfg = r["config"]
    rec_bytes = cfg.get("key_size", 16) + cfg["value_size"]
    n_records = cfg.get("num_records") or cfg["dataset_bytes"] // rec_bytes
    logical = n_records * rec_bytes
    usable = ctx["usable_ram"]
    ds_warn = None
    if logical <= usable:
        ds_warn = (f"dataset {logical / 2**30:.2f} GiB <= usable RAM {usable / 2**30:.2f} GiB: "
                   f"the page cache can hide the disk (fine for pilots, NOT for final runs)")
        if ctx["final"]:
            log("  WARNING: " + ds_warn)

    meta = {
        "run_id": run_id, "matrix": ctx["matrix_name"], "matrix_path": ctx["matrix_path"], "order_index": idx,
        "entry": r["entry"], "group": r["group"], "engine": eng, "repeat": r["repeat"],
        "config": cfg, "sync": {"sync_every_n_ops": cfg["sync_every_n_ops"], "durable": cfg["durable"]},
        "logical_dataset_bytes": logical, "usable_ram_bytes": usable, "dataset_vs_ram_warning": ds_warn,
        "mem_limit": args.mem_limit, "pinning": {"harness": args.pin_harness, "monitor": args.pin_monitor},
        "wrapper_notes": notes, "drop_caches": caches, "platform": ctx["platform"],
        "filesystem": ctx["fs"], "build": ctx["build"], "bench_binary_sha256": ctx["bench_sha"],
        "git": ctx["git"], "device_ceiling": ctx["ceiling"], "calibration": ctx["calibration"],
        "harness_cmd": hcmd, "start_epoch_ms": now_ms(),
    }

    with open(os.path.join(run_dir, "stdout.log"), "w") as so, open(os.path.join(run_dir, "stderr.log"), "w") as se, \
            open(os.path.join(run_dir, "monitor_stdout.log"), "w") as mo:
        h = subprocess.Popen(hcmd, stdout=so, stderr=se)
        mon = None
        # Everything after the harness starts is inside this try: if pid lookup,
        # the monitor launch or the baseline wait fails, the harness (parked at
        # its start gate) is killed instead of being orphaned.
        try:
            hpid = find_bench_pid(h)
            mpre = ["taskset", "-c", args.pin_monitor] if (args.pin_monitor and LINUX) else []
            mcmd = mpre + [sys.executable, MONITOR, "--pid", str(hpid), "--data-dir", ctx["data_dir"],
                           "--out", run_dir, "--interval", str(ctx["interval_s"])]
            meta["monitor_cmd"] = mcmd
            meta["harness_pid"] = hpid
            mon = subprocess.Popen(mcmd, stdout=mo, stderr=subprocess.STDOUT)
            wait_baseline(run_dir, mon)
            open(gate, "w").close()
            meta["gate_open_epoch_ms"] = now_ms()
            try:
                rc = h.wait(timeout=ctx["max_run_s"])
            except subprocess.TimeoutExpired:
                log(f"  run exceeded max_run_s={ctx['max_run_s']}; SIGTERM (harness writes a partial summary)")
                h.send_signal(signal.SIGTERM)
                try:
                    rc = h.wait(timeout=120)
                except subprocess.TimeoutExpired:
                    h.kill()
                    rc = h.wait()
                meta["timed_out"] = True
        except BaseException:
            h.kill()
            h.wait()
            if mon is not None:
                mon.terminate()
            raise
        meta["harness_exit_code"] = rc
        meta["harness_end_epoch_ms"] = now_ms()
        os.sync()                    # push any remaining dirty pages to the device
        time.sleep(ctx["tail_s"])    # let the device-level series record the writeback
        mon.send_signal(signal.SIGTERM)
        try:
            mon.wait(timeout=30)
        except subprocess.TimeoutExpired:
            mon.kill()
        meta["monitor_exit_code"] = mon.returncode

    meta["end_epoch_ms"] = now_ms()
    sp = os.path.join(run_dir, "summary.json")
    if os.path.exists(sp):
        s = load_json(sp)
        meta["harness_status"] = s.get("status")
        meta["engine_version"] = s.get("engine_version")
        meta["effective_engine_config"] = s.get("effective_engine_config")
    with open(os.path.join(run_dir, "meta.json"), "w") as f:
        json.dump(meta, f, indent=2)

    chk = subprocess.run([sys.executable, CHECK, run_dir], capture_output=True, text=True)
    with open(os.path.join(run_dir, "check_run.txt"), "w") as f:
        f.write(chk.stdout + chk.stderr)
    status = "PASS" if chk.returncode == 0 else "FAIL"
    log(f"  harness rc={rc} status={meta.get('harness_status')} check_run={status}")
    with open(os.path.join(args.results, "runs_index.jsonl"), "a") as f:
        f.write(json.dumps({"run_id": run_id, "engine": eng, "entry": r["entry"], "repeat": r["repeat"],
                            "harness_rc": rc, "status": meta.get("harness_status"), "check_run": status}) + "\n")
    return rc == 0 and chk.returncode == 0


# --------------------------------------------------------------------------- dry run / probe
def probe(ctx, engines_sizes, args):
    """Short throughput probe per (engine, value_size): tiny load + 3 s of
    updates and point reads. Small datasets fit in cache, so the estimate is
    OPTIMISTIC for final runs (stated in the output)."""
    rates = {}
    for eng, vs, eo in engines_sizes:
        wipe_data_dir(ctx["data_dir"])
        out = os.path.join(args.results, f".probe_{eng}_{vs}")
        shutil.rmtree(out, ignore_errors=True)
        cfg = {"value_size": vs, "key_size": 16, "num_records": 20000, "key_pattern": "random", "seed": 1,
               "threads": 1, "sync_every_n_ops": ctx["probe_sync"], "durable": True, "interval_ms": 1000,
               "phases": [{"workload": "load"}, {"workload": "update", "duration_s": 3},
                          {"workload": "read-point", "duration_s": 2, "missing_ratio": 0.0}],
               "engine_options": {eng: eo}}
        os.makedirs(out)
        cp = os.path.join(out, "config.json")
        json.dump(cfg, open(cp, "w"))
        pr = subprocess.run([BENCH, "--engine", eng, "--config", cp, "--data-dir", ctx["data_dir"], "--out", out],
                            capture_output=True, text=True)
        sp = os.path.join(out, "summary.json")
        if pr.returncode != 0 or not os.path.exists(sp):
            raise SystemExit(f"probe failed for ({eng}, {vs}) rc={pr.returncode}:\n{pr.stderr.strip()[-2000:]}")
        s = load_json(sp)
        ph = {p["workload"]: p["ops"] / p["wall_s"] for p in s["phases"] if p["wall_s"] > 0}
        if set(ph) != {"load", "update", "read-point"}:
            raise SystemExit(f"probe for ({eng}, {vs}) produced incomplete phases {sorted(ph)}; status={s.get('status')}")
        rates[(eng, vs)] = ph
        shutil.rmtree(out, ignore_errors=True)
    wipe_data_dir(ctx["data_dir"])
    return rates


def estimate(r, rates, overhead_s):
    cfg = r["config"]
    rec = cfg.get("key_size", 16) + cfg["value_size"]
    n = cfg.get("num_records") or cfg["dataset_bytes"] // rec
    pr = rates.get((r["engine"], cfg["value_size"]), {})
    total = overhead_s
    for p in cfg["phases"]:
        w = p["workload"]
        if w == "load":
            ops = n
        elif w == "update" and not p.get("ops") and not p.get("duration_s"):
            ops = n  # harness default: one full overwrite pass
        else:
            ops = p.get("ops", 0)
        rate = pr.get("load" if w == "load" else ("update" if w in ("update", "mixed") else "read-point"), 0)
        t_ops = ops / rate if (ops and rate) else float("inf")  # no op bound -> only duration bounds it
        t = min(t_ops, p["duration_s"]) if p.get("duration_s") else t_ops
        total += t  # settle_before time (compaction wait) is NOT estimated
    return total


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--matrix", required=True)
    ap.add_argument("--data-dir", help="override matrix data_dir")
    ap.add_argument("--results", default=os.path.join(ROOT, "results"))
    ap.add_argument("--mem-limit", help="Linux: cgroup MemoryMax for the harness, e.g. 8G")
    ap.add_argument("--pin-harness", help="Linux: taskset CPU list for the harness, e.g. 2-5")
    ap.add_argument("--pin-monitor", help="Linux: taskset CPU list for the monitor, e.g. 1")
    ap.add_argument("--only", help="regex on entry id")
    ap.add_argument("--max-runs", type=int)
    ap.add_argument("--order-seed", type=int, default=12345)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-probe", action="store_true", help="dry-run without the throughput probe")
    ap.add_argument("--force", action="store_true", help="run a final matrix even if pre-flight checks fail")
    args = ap.parse_args()

    if not os.path.exists(BENCH):
        raise SystemExit(f"{BENCH} not built; see SETUP.md")
    matrix = load_json(args.matrix)
    final = bool(matrix.get("final"))
    data_dir = check_data_dir(args.data_dir or os.path.join(ROOT, matrix["data_dir"]))
    os.makedirs(args.results, exist_ok=True)
    usable_ram = parse_size(args.mem_limit) if (args.mem_limit and LINUX) else psutil.virtual_memory().total

    build = json.loads(subprocess.run([BENCH, "--print-build-info"], capture_output=True, text=True, check=True).stdout)
    if build["build_type"] != "Release":
        raise SystemExit(f"bench is a {build['build_type']} build; rebuild Release")

    ceiling_path = os.path.join(args.results, "device_ceiling.json")
    calib_path = os.path.join(args.results, "calibration_latest.json")
    ctx = {
        "matrix_name": matrix["name"], "matrix_path": os.path.abspath(args.matrix), "final": final,
        "data_dir": data_dir, "usable_ram": usable_ram, "interval_s": matrix.get("interval_s", 1.0),
        "tail_s": matrix.get("tail_s", 3), "max_run_s": matrix.get("max_run_s"),
        "probe_sync": matrix.get("sync", {}).get("sync_every_n_ops", 1000),
        "platform": platform_info(), "fs": fs_info(data_dir), "build": build, "bench_sha": sha256(BENCH),
        "git": git_hash(ROOT), "ceiling": ref_file(ceiling_path), "calibration": ref_file(calib_path),
    }

    # Pre-flight (SETUP.md checklist). Hard requirement for final matrices.
    problems = []
    if not ctx["calibration"]["exists"] or not ctx["calibration"].get("pass"):
        problems.append("calibration missing or failed (run scripts/calibrate.py)")
    elif os.path.realpath(ctx["calibration"].get("data_dir") or "") != data_dir:
        problems.append("calibration was run on a different data dir")
    if not ctx["ceiling"]["exists"]:
        problems.append("device ceiling not measured (run scripts/device_ceiling.py)")
    if final and LINUX and not args.mem_limit:
        problems.append("final matrix without --mem-limit: dataset must exceed usable RAM")
    for p in problems:
        log(("ERROR: " if final else "WARNING: ") + p)
    if final and problems and not args.force and not args.dry_run:
        raise SystemExit("pre-flight failed for a final matrix (use --force to override)")

    runs = expand(matrix, usable_ram)
    if args.only:
        runs = [r for r in runs if re.search(args.only, r["entry"])]
    runs = order_runs(runs, args.order_seed)
    if args.max_runs:
        runs = runs[: args.max_runs]

    if args.dry_run:
        rates = {}
        if not args.no_probe:
            seen, todo = set(), []
            for r in runs:
                k = (r["engine"], r["config"]["value_size"])
                if k not in seen:
                    seen.add(k)
                    todo.append((r["engine"], r["config"]["value_size"], r["config"]["engine_options"][r["engine"]]))
            log(f"probing throughput for {len(todo)} (engine, value_size) pairs ...")
            rates = probe(ctx, todo, args)
        total = 0
        print(f"\nPlan: {len(runs)} runs, matrix={matrix['name']} final={final} data_dir={data_dir}")
        print(f"usable RAM {usable_ram / 2**30:.1f} GiB  (mem-limit={args.mem_limit})")
        for i, r in enumerate(runs):
            c = r["config"]
            n = c.get("num_records") or c["dataset_bytes"] // (c.get("key_size", 16) + c["value_size"])
            est = estimate(r, rates, overhead_s=ctx["tail_s"] + 5) if rates else None
            total += est or 0
            phases = ",".join(p.get("name", p["workload"]) for p in c["phases"])
            print(f"  {i:3d} {r['entry']:28} {r['engine']:8} r{r['repeat']} vs={c['value_size']:<6} "
                  f"{c['key_pattern']:10} n={n:<11} [{phases}]"
                  + (f"  ~{est / 60:.1f} min" if est is not None else ""))
        if rates:
            print(f"\nEstimated total: {total / 3600:.2f} h. The probe uses a tiny in-cache dataset, so real "
                  f"larger-than-RAM runs will be SLOWER than this estimate (treat it as a lower bound).")
            for k, v in sorted(rates.items()):
                print(f"  probe {k}: " + ", ".join(f"{w}={x:,.0f} ops/s" for w, x in v.items()))
        return 0

    log(f"{len(runs)} runs, data_dir={data_dir}, results={args.results}")
    ok = 0
    for i, r in enumerate(runs):
        ok += run_one(r, i, len(runs), args, ctx)
    log(f"done: {ok}/{len(runs)} runs passed check_run")
    return 0 if ok == len(runs) else 1


if __name__ == "__main__":
    sys.exit(main())
