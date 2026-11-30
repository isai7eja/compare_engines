# Codebase walkthrough

This explains how the code works, file by file, and *why* each design choice was made. It assumes engines.md, metrics.md and systems-concepts.md for background.

---

## 1. Life of one run (follow this first)

```
python run.py --matrix configs/pilot.json
```

1. **Pre-flight** (`run.py: main`):
   - load the matrix;
   - check that the data dir is safe to use (`check_data_dir`: never `/`, `$HOME` or the repo, and it must carry the `.bench_data_dir` marker);
   - get build info from `bench --print-build-info` and refuse anything but Release;
   - look up `results/calibration_latest.json` and `results/device_ceiling.json`. For a `"final": true` matrix, missing or failed checks stop the run unless `--force` is given.
2. **Expand the matrix** (`expand`). Every entry × engine × repeat becomes one run config. The base config plus entry overrides, the phase list from `workloads`, and the engine options file deep-merged with the entry's overrides. `"2xRAM"` is resolved against `--mem-limit`, or against physical RAM if there's no limit.
3. **Order the runs** (`order_runs`). Runs are grouped by repeat number and shuffled within each group using a fixed seed. Both engines appear in every round, so slow drift (heat, noisy neighbors) doesn't line up with one engine.
4. **For each run** (`run_one`):
   1. wipe the data dir (everything except the marker), then sync and drop caches, logging the result;
   2. write `config.json`, then start `bench ... --start-gate <file>`, optionally behind `systemd-run` (memory limit) and `taskset` (pinning);
   3. find the real `bench` pid and start `monitor/monitor.py --pid <pid>`;
   4. wait until `monitor_device.csv` has a data row (the baseline), then create the gate file. The harness starts working only now;
   5. wait for the harness. On `max_run_s` timeout, send SIGTERM, then SIGKILL after 120 s;
   6. `os.sync()` and sleep `tail_s`, so late writeback is captured, then SIGTERM the monitor;
   7. write `meta.json`, run `analysis/check_run.py`, and append a line to `results/runs_index.jsonl`.
   If anything fails after the harness has started (pid lookup, monitor launch), the harness is killed rather than left waiting at its gate.

---

## 2. The harness (`bench/`)

### 2.1 Files

| File | Role |
|---|---|
| `CMakeLists.txt` | builds `bench`; defaults to Release; compiles the build type, flags and compiler into the binary (`BENCH_*` macros) so every run records them |
| `src/engine.h` | the `Engine` interface: `open, close, put, get, scan, commit, stat_columns, sample_stats, effective_config, stats_dump, version, settle, save_artifacts` |
| `src/rocksdb_engine.cc` | RocksDB adapter |
| `src/lmdb_engine.cc` | LMDB adapter |
| `src/null_engine.cc` | does nothing (memcpy only); used to measure harness overhead and prove the loop is allocation-free; also holds `require_exact_keys` |
| `src/keygen.h` | deterministic generation: SplitMix64 PRNG, `Permutation` (Feistel), `encode_key`, `ValuePool` |
| `src/main.cc` | everything else: CLI, config parsing, op stream, timed loop, stats thread, outputs |

### 2.2 `main.cc` in reading order

1. **Allocation counter.** A replaced global `operator new` (plain, array and aligned forms) increments `g_timed_allocs` when the thread-local flag `t_in_timed` is set. The flag is on only around the engine call.
2. **`build_info()`:** build type, flags, compiler, RocksDB/LMDB/HdrHistogram versions, uname.
3. **Config** (`parse_config`). It validates every field and rejects unknown ones. `load` must come first and always writes `num_records`. Each phase needs `ops` and/or `duration_s`. Phase names must be unique (they're used in file names). Only `threads=1` is accepted.
4. **`OpStream`.** It fills a `Chunk` of 4096 pre-generated ops (keys, value offsets, op types, expected-found flags). Per workload:
   - `load`: record `i` (sequential) or `perm(i)` (random); key id `2·rec`.
   - `update`: walks a second permutation, so every key is overwritten once per pass, with a new value version.
   - `read-point`: random record; with probability `missing_ratio`, uses id `2·rec+1`, an odd id and therefore a guaranteed miss *inside* the key range.
   - `read-range`: start record chosen so that a full `range_scan_len` fits.
   - `mixed`: random record; read with probability `read_write_ratio`, otherwise overwrite.
   - It also computes `stream_digest`, a hash of every op, so you can prove both engines received identical streams.
5. **`Counters`:** cumulative atomics (ops, bytes, commits, ...). Only the worker writes them, using a relaxed load+store (`bump`), and the stats thread reads them.
6. **`Recorder` and `Hist`:** HdrHistogram wrappers, from 1 ns to 1 h at 3 significant digits.
7. **`Sampler`, the stats thread.** Every `interval_ms`:
   - swap the interval histograms;
   - add them into the phase totals;
   - write one `harness_timeseries.csv` row;
   - call `engine->sample_stats()` and write one `engine_stats_timeseries.csv` row;
   - `fflush` both files, so a crash keeps the data.

   An exception while sampling engine stats is caught: the row is written with `-1` values and counted. `stop()` is idempotent, and a destructor plus `SamplerGuard` guarantee the thread is stopped on every exit path. Without that, an exception would leave it writing into destroyed histograms and `std::terminate` the process (found in code review).
8. **`run_phase`, the timed loop.** Per op:
   - take the next op from the chunk, refilling it outside the timer and adding the refill time to `gen_ns`;
   - read the clock, set the flag, call the engine (`put`, plus `commit` when this op completes a group of N), clear the flag, read the clock again;
   - record the latency and update the counters;
   - check the deadline and stop flag.

   After the loop, a final partial commit group is closed. The phase result then records ops, bytes, percentiles, the validity checks, the digest and the final engine stats, and the per-phase histogram CSVs and engine dump are written.
9. **`main`.** Parse arguments, which offer three modes: `--print-build-info`, `--gen-only` (stream digests without an engine), and a normal run. Then:
   - refuse a missing `--data-dir` or a non-Release build;
   - refuse to load into a non-empty engine dir, since the harness never deletes anything;
   - install SIGINT/SIGTERM handlers that set `g_stop_requested`;
   - **wait at the start gate**;
   - open the engine and write the CSV headers;
   - for each phase: optional **settle** (compaction wait, still sampled, stoppable within ~1 s), then `run_phase`, then rewrite `summary.json` atomically (write to `.tmp`, then rename);
   - at the end: close the engine, **read process I/O counters before copying artifacts**, copy the RocksDB OPTIONS and LOG files, and set the final status (`ok`, `invalid`, `interrupted` or `error`). Exit codes are 0 ok, 3 invalid/interrupted, 1 error, 2 usage.

### 2.3 Adapter details worth knowing

**RocksDB** (`rocksdb_engine.cc`):
- `open` maps every config key onto `rocksdb::Options` and `BlockBasedTableOptions`. Compression is forced off. Statistics are created, and ticker names are resolved through `TickersNameMap` at startup, so a renamed ticker fails loudly instead of logging zeros.
- `put`: in `write_batch` mode it appends to `batch_`; in `per_op` mode it calls `db->Put(sync=false)`.
- `commit`: `db->Write(wo_commit_, &batch_)` then `batch_.Clear()` (keeps capacity); in `per_op` mode, `SyncWAL()`.
- `get` uses a reused `PinnableSlice` (no per-op string allocation) and `memcpy`s the value. `scan` creates a new iterator per scan, as applications normally do.
- `settle`: `WaitForCompact(flush=true)` in 1 s slices, checking for a stop request between slices.
- `save_artifacts` copies the newest `OPTIONS-*` file and `LOG`.

**LMDB** (`lmdb_engine.cc`):
- `open`: env flags (`MDB_NOTLS` always; `MDB_NORDAHEAD`, `MDB_WRITEMAP`, `MDB_NOSYNC` from config). It refuses `MDB_NOMETASYNC` under `durable`, and refuses a map smaller than 2× the dataset. It opens one long-lived read txn and cursor, kept in the "reset" state.
- `put` lazily begins a write txn; `commit` commits it.
- `get`/`scan`: `mdb_txn_renew`, read, `memcpy`, `mdb_txn_reset`. That's always the latest committed snapshot, with no allocation and no long-lived snapshot holding back page reuse.
- `sample_stats`, on the stats thread, opens its own short read txn (allowed by `MDB_NOTLS`).

---

## 3. The monitor (`monitor/`)

- `monitor.py` is platform-neutral. It parses args, resolves devices through the backend, writes `monitor_meta.json`, then loops: read the device counters and process counters back to back (they're the ones used for WA, so their timestamps should be tight), then psutil CPU and memory, system CPU, meminfo extras, and the data-dir size walk. It writes one row per file and flushes. It stops on SIGTERM after taking one last sample. It stops reading the process once the pid is gone, or once a reused pid fails the creation-time check.
- `backends/linux.py` has **pure parser functions** (`parse_diskstats`, `parse_proc_io`, `parse_meminfo`) so they can be tested on recorded text. `resolve_devices` maps the data dir to `st_dev` and then through `/sys/dev/block/MAJ:MIN` to the partition, its whole disk and any dm/md slaves. Virtual devices (major 0: overlay, btrfs, tmpfs) are rejected with a message.
- `backends/macos.py` gets device counters from `ioreg -a -l -r -c IOBlockStorageDriver -d 2` (a plist parsed with `plistlib`) and process counters from `proc_pid_rusage` through ctypes, with the struct copied from the SDK header. It maps the data dir to `df` → `diskutil` → APFS physical store → whole disk.

---

## 4. Scripts (`scripts/`)

- **`calibrate.py`:** spawns itself as a child writer (`--_writer`) that waits at a gate, writes N bytes of random data with a durable sync every 64 MiB, and lingers 3 s. It runs the real monitor on that child, then compares the counter deltas with N:
  - process counter within ±2%;
  - device counter within [0.98, 1.05] on Linux, [0.98, 1.15] on macOS.

  It also reports bandwidth integrated over the writer's own time window (a clock-alignment and smear check; reported only, not gated) and runs a best-effort read-back check (warn only). It exits 1 if a counter didn't move or is outside tolerance.
- **`device_ceiling.py`:** on Linux, three fio jobs (sequential write, sequential read, 50/50 mixed; direct I/O, libaio, iodepth 32, 1 MiB blocks, size 2×RAM, 300 s each). On macOS, a Python writer and reader with `F_FULLFSYNC`/`F_NOCACHE`. It summarizes initial (first 10%) vs steady (last 50%) bandwidth and warns on a drop below 70%. Output is `results/device_ceiling.json`.
- **`helpers.py`:** sizes (`parse_size`), the durable sync used by the scripts (`full_sync`, which is `F_FULLFSYNC` on macOS), platform and filesystem facts for metadata (the hostname is hashed, not stored), and the git hash.

---

## 5. Validation (`analysis/check_run.py`)

It runs on every run folder. FAIL checks cover:
- required files present, CSVs parse;
- monotonic timestamps; cumulative counters never decrease;
- monitor baseline before the start gate; time ranges overlap and the monitor covers the harness;
- CSV totals = `summary.json` totals; histogram counts = op counts; sum of interval counts = total ops;
- harness status `ok`, all phases valid.

WARN checks cover: sampling gaps, dataset ≤ RAM, harness CPU-bound, system CPU saturated, caches not dropped, calibration not passed.

---

## 6. Design decisions and the reasons behind them

| Decision | Why |
|---|---|
| Harness in C++, monitor in Python, separate processes | No language bindings in the hot path, and the monitor's overhead doesn't land inside the measured process. Python is fine for once-per-second sampling. |
| One `Engine` interface, one shared timed loop | Any difference in results comes from the engine, not from different benchmark code. |
| Pre-generated ops in chunks | No RNG or string building inside the timer. Chunks instead of a full array keep memory O(1) even at 10⁹ records. |
| Feistel permutation, own PRNG | `std::shuffle` and the `<random>` distributions differ between libc++ (macOS) and libstdc++ (Linux). Ours is identical everywhere. |
| Odd ids for missing keys | Misses land inside the key range, so RocksDB's bloom filters are really exercised. |
| `memcpy` every value read | LMDB returns a pointer into the mmap; without touching it, no I/O would happen. |
| `write_batch` commit model | One atomic, durable group of N per commit, which is LMDB's transaction semantics. |
| Readahead off in both | Equal treatment for random reads larger than RAM. |
| Every engine option required in JSON | A typo can't silently fall back to a default; the config *is* the documentation of what ran. (Known gap: RocksDB's stall triggers and level multiplier still run at their defaults; see engines.md §2.4.) |
| Stats thread does all output | The worker never prints or touches files. |
| Raw cumulative counters, wall-clock `epoch_ms` | Analysis can pick any window later, and there are no baked-in rates to second-guess. |
| Device and process series kept apart | They measure different things and check each other. |
| Start gate | A real race found by calibration (~70% of a write was missed). |
| `process_io_at_exit` read before artifact copies | Otherwise copying RocksDB's LOG would inflate process WA (found in code review). |
| Settle in 1 s slices | So SIGTERM is honored; otherwise run.py's SIGKILL would lose the entire run (found in code review). |
| Data-dir marker and refusal rules | Wiping the wrong directory is the most destructive possible bug. |
| JSON matrices, not YAML | The allowed Python dependencies have no YAML parser. |
| Interleaved, shuffled repeats | Spreads drift across engines. |
| `--dry-run` with a probe | You see the plan and a (lower-bound) time estimate before spending money. |

---

## 7. Bugs found and fixed (useful to understand the code's defenses)

1. **Monitor startup race:** calibration missed ~70% of a 1 GiB write, so the start gate was added to both calibration and the harness.
2. **Dry-run time estimate** (`run.py`): phases bounded only by duration were estimated at 0 s.
3. **Null engine "invalid":** it answered "found" for every key. Validity checks are now skipped for null.
4. **Code review findings:**
   - the stats thread could outlive the histograms it wrote into after an exception;
   - the compaction wait ignored SIGTERM;
   - process I/O was polluted by artifact copies;
   - an exception on the stats thread aborted the process;
   - `run.py` could orphan a harness waiting at its gate;
   - the probe ignored failures;
   - the LMDB Linux sync description was wrong (the meta page goes through an `O_DSYNC` fd, with no second `fdatasync`);
   - aligned `new` wasn't counted;
   - LMDB `maxreaders` was hard-coded;
   - the calibration integration check was a tautology;
   - the value pool's tail bytes were zero;
   - the monitor didn't guard against pid reuse.
5. **Stop during settle** still started the next phase. Fixed by breaking out right after an interrupted settle.

---

## 8. FAQ: questions you should be able to answer

- **Where is write amplification computed?** It isn't, yet. Collection stores raw counters; `analysis/analyze.py` is a placeholder. The formulas are in `analysis/README.md`.
- **How do I know both engines got the same workload?** `stream_digest` per phase in `summary.json` is identical, and `bench --gen-only` prints it without any engine.
- **How do I know the harness isn't the bottleneck?** The null engine's throughput (harness overhead alone), `gen_ns` share (≤1.3%), harness CPU in `monitor_process.csv`, and `check_run`'s CPU-bound warning.
- **What happens if the machine reboots mid-matrix?** Completed runs are on disk with their checks, and `runs_index.jsonl` lists them. Rerun the rest with `--only`. On Azure the NVMe would be wiped on deallocation, so copy `results/` often.
- **Can the harness delete my files?** No. It never deletes anything. `run.py` only wipes a directory carrying its own marker and refuses `/`, `$HOME` and the repo.
- **Why is there a `null` engine?** To prove the timed loop is allocation-free (0 allocations) and to measure the harness's own per-op cost.
- **Why are the pilot WA numbers different from what the final runs will show?** 16 KiB vs 4 KiB LMDB pages, `F_FULLFSYNC`, the shared APFS disk, and datasets that fit in RAM.
- **What's still unverified?** See README "Unverified items": the 512-byte sector unit on NVMe, the blob ticker coverage, macOS fadvise, macOS rusage attribution, fio libaio, systemd-run behavior, and a HdrHistogram CMake flag. A full Linux build and pilot haven't been done yet.
- **What would change the results most?** Page size, commit group size (`sync_every_n_ops`), key order, value size, compaction style, dataset vs memory, and whether reads run after `settle_before`.
