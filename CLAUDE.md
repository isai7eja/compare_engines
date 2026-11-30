# CLAUDE.md

## Project

This project compares RocksDB 11.13.2 (LSM) and LMDB 1.0.3 (copy-on-write B+tree) on write amplification, throughput, tail latency and range scans. The results will feed a blog post. The blog must not just confirm "LSM is better for writes", because that claim depends on the workload.

**This repo is collection only.** It produces complete raw logs, and analysis is written later from `analysis/README.md` (the data dictionary). Final runs happen once, on paid Azure Lsv3 hardware, so collection correctness matters more than anything else.

Read `README.md` for the design and its confounds, `SETUP.md` for installation and the pre-run checklist, and `analysis/README.md` for every file, column and formula. `carryover.md` has background on how DDIA-level concepts are understood so far.

## How to work with the user

- They're an intern, comfortable with JS/TS and weaker on low-level systems. They're learning from DDIA.
- **Don't agree blindly.** If an assumption or a piece of terminology is off, say so and explain why. They want to improve, not be flattered.
- When quizzing them, expect two- or three-sentence answers. Check the reasoning and flag loose terminology.
- Stop and ask only when a decision affects measurement validity. Otherwise pick the sensible option and say what you picked.

## Commands

```bash
cmake -S bench -B bench/build -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH="$(brew --prefix)"   # Linux: /usr/local
cmake --build bench/build -j
bench/build/bench --print-build-info
bench/build/bench --gen-only --config <cfg.json>                 # engine-independent stream digests
.venv/bin/python tests/test_linux_backend.py                     # runs on any OS
.venv/bin/python scripts/calibrate.py --data-dir data            # must PASS before measured runs
.venv/bin/python scripts/device_ceiling.py --data-dir data --size 2GiB --runtime 15
.venv/bin/python run.py --matrix configs/pilot.json [--dry-run]  # every run must say check_run=PASS
.venv/bin/python analysis/check_run.py results/<run_id>
```

## Hard rules

- **Verification rule.** Never write a RocksDB/LMDB option, a stat or ticker name, a flag or an OS counter from memory. Check it against the installed headers, the library source (fetch it with `brew fetch --build-from-source <formula>`), the man pages or the kernel docs. If you can't verify it, write `TODO(verify)` and add it to the "Unverified items" section of README.md. Example: RocksDB 11 removed the raw-pointer `DB::Open` overload.
- **Python dependencies are psutil, pandas and matplotlib only**, plus the stdlib. That's why the matrices are JSON, not YAML.
- **The harness never deletes anything.** `run.py` wipes the data dir only when it carries the `.bench_data_dir` marker.
- **Keep the timed loop clean.** Inside the per-op timer there must be no allocation, printing, file I/O, RNG or string building. Re-check with the null engine: `timed_region_allocations` must be 0.
- **Keep the start gate.** The harness must not do any I/O until the monitor's baseline sample exists. Without it, calibration missed about 70% of a write.
- **Raw cumulative counters only** go in CSVs, with `epoch_ms` wall-clock timestamps. Device-level and process-level series stay separate and are never merged.
- **Same durability for both engines.** Use the same `sync_every_n_ops` and `durable` settings, and log the effective sync mechanism. Don't add a weaker-durability shortcut such as `MDB_NOMETASYNC` or `disableWAL` under `durable=true`.
- **Every engine option is explicit** in `configs/engines/*.json`. Adapters reject missing or unknown keys, so new options must be added in both the adapter and the config file.
- **Pilot (macOS) numbers never go in the blog.** macOS uses `F_FULLFSYNC`, 16 KiB LMDB pages and an APFS disk shared with the OS.
- **Claims are always "this engine, this config, this machine."**

## Layout

`bench/src/` holds the C++ harness:
- `main.cc`: CLI, config, timed loop, stats thread, outputs.
- `engine.h`: the shared interface.
- `*_engine.cc`: the adapters.
- `keygen.h`: Feistel permutation, value pool, interleaved missing keys.

The rest:
- `monitor/`: the sampler, with `backends/linux.py` and `backends/macos.py`.
- `scripts/`: `calibrate.py`, `device_ceiling.py`, `helpers.py`.
- `configs/`: the matrices and engine option sets.
- `analysis/`: the data dictionary, `check_run.py`, and placeholders.
- `results/` and `data/` are gitignored.

## Status (2026-11-30)

- **Done:** the harness with all workloads, the monitor with both backends, calibration (macOS PASS), the device ceiling, the orchestrator, and `check_run.py`. The pilot matrix passes 8/8 on macOS, and the docs are written.
- **Not yet done on real Linux:** the harness build, the full pilot, fio, the taskset and systemd-run wrappers, and the cache-drop helper. See "Unverified items" in README.md.
- **Next:**
  1. A Linux pilot, either in a VM or on the Azure box.
  2. Write predictions before the final runs.
  3. Run the final matrix.
  4. Write `analysis/analyze.py` and `analysis/plots.py`.
  5. Write the blog.
