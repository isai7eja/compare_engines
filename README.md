# RocksDB vs LMDB: write amplification data collection

## Purpose and the exact question

For a given record size, key pattern and durability policy, the question is: **how many bytes does each engine write to the device per byte the application writes, and what throughput, tail latency and range-scan speed come with that?**

The engines are RocksDB 11.13.2 (an LSM, leveled or universal compaction, optionally with key-value separation) and LMDB 1.0.3 (a copy-on-write B+tree).

Every claim is scoped to **"this engine, this version, this config, this machine"**. A result here does not say anything about LSMs or B-trees in general. The engines also differ in caching, logging and page size, not just in data structure.

This repo **collects raw logs only**. Analysis comes later and reads the saved files; `analysis/README.md` is the data dictionary for that.

### What is and isn't measured

| Measured | Not measured |
|---|---|
| Device-level bytes and ops (`/proc/diskstats`; ioreg on macOS) | **SSD-internal write amplification** (FTL garbage collection, wear levelling). These counters can't see it, and cloud VMs expose no SMART host/NAND counters for it. Engine-level amplification only. |
| Process-level bytes (`/proc/<pid>/io`; `proc_pid_rusage` on macOS) | Energy, cost per op |
| Logical bytes the app wrote and read (harness) | Multi-threaded clients (`threads` is fixed at 1) |
| Engine-reported flush, compaction, WAL bytes and stalls (RocksDB); tree shape (LMDB) | Crash recovery correctness |
| Per-op and per-commit latency, full histograms | Network or server overhead (both engines are embedded) |
| CPU (harness and system), memory, data-dir size over time | |

## Architecture

```
            run.py (orchestrator)
              │  per run: wipe data dir → drop caches → write meta.json
              │
   ┌──────────┴──────────┐  subprocess (optionally under taskset / systemd-run MemoryMax)
   ▼                     ▼
 bench (C++17)        monitor/monitor.py (Python, separate process, own core)
  waits on start gate ◄── orchestrator creates the gate only after the monitor's baseline sample
  worker thread: timed loop → Engine interface → rocksdb | lmdb | null adapter
  stats thread (1 s): HdrHistogram interval swap + atomic counters + engine stats
   │                      │ samples every interval: device counters, process counters, CPU, data-dir size
   ▼                      ▼
 harness_timeseries.csv   monitor_device.csv  monitor_process.csv  monitor_system.csv
 engine_stats_timeseries.csv, latency_hist_*.csv, engine_stats_*.txt, summary.json
              │
              ▼
 run.py: os.sync() → tail period → stop monitor → meta.json → analysis/check_run.py → runs_index.jsonl
```

The harness and the monitor are independent processes with no bindings between them. They share only the wall clock: rows carry `epoch_ms`, and analysis joins on it.

Learning docs: **`docs/`** (engines, metrics, systems concepts, codebase walkthrough).

## Layout

```
bench/       C++ harness: CMakeLists.txt, src/main.cc (timed loop, stats thread, outputs),
             src/{rocksdb,lmdb,null}_engine.cc (adapters), src/keygen.h (deterministic streams)
monitor/     monitor.py + backends/{linux,macos}.py
scripts/     calibrate.py, device_ceiling.py, helpers.py
configs/     pilot.json, final.json (run matrices), engines/*.json (full engine option sets)
analysis/    README.md (data dictionary), check_run.py, analyze.py + plots.py (placeholders)
tests/       test_linux_backend.py + fixtures recorded on a Linux 6.8 kernel
run.py       orchestrator
results/     run output (gitignored)
```

The matrices are **JSON**, not YAML. The spec allowed either, and the allowed Python dependencies (psutil, pandas, matplotlib) don't include a YAML parser.

## Metrics

Definitions and formulas are in **`analysis/README.md`**: write amplification at device, process and engine level, instantaneous amplification, MB/s from actual timestamp deltas, steady-state windows and CPU share. In short:

```
WA_device  = Δ device bytes written      / Δ logical bytes written   (same window)
WA_process = Δ process bytes written     / Δ logical bytes written
WA_engine  = Δ (WAL + flush + compaction bytes) / Δ logical bytes written      (RocksDB)
logical bytes = Σ (key_size + value_size) over completed puts, counted by the harness
```

## Config reference

A run config, written by `run.py` from a matrix entry, contains:

| Field | Meaning |
|---|---|
| `value_size`, `key_size` | bytes; key_size ≥ 8 |
| `num_records` or `dataset_bytes` | one of the two (`final.json` uses `"2xRAM"`, resolved against `--mem-limit`) |
| `key_pattern` | `random` (keyed Feistel permutation of the key space) or `sequential` |
| `seed` | same seed ⇒ identical op stream for every engine and platform |
| `threads` | must be 1 |
| `sync_every_n_ops` | commit group size N |
| `durable` | `true` ⇒ each commit is synced to stable storage |
| `interval_ms` | sampling interval (configurable, because 1 s smears bursts) |
| `phases[]` | `load` (always first; writes `num_records`); `update` (overwrite existing keys in permutation order; default one full pass); `read-point` (`missing_ratio`); `read-range` (`range_scan_len`); `mixed` (`read_write_ratio` = fraction of ops that are reads, the rest overwrite random keys). Each phase takes `ops` and/or `duration_s`, plus `settle_before` (wait for flush and compaction first) and an optional `name`. |

Unknown or missing keys are **errors**, so a typo can't silently fall back to a default.

### RocksDB options (`configs/engines/rocksdb_leveled.json`; every key required)

| Option | Value | Why |
|---|---|---|
| `compaction_style` | `leveled` (tier 3: `universal`) | the variable under study |
| compression (all levels, bottommost, blobs) | none, hard-coded | LMDB has no compression; incompressible values anyway |
| `enable_blob_files`, `min_blob_size`, `blob_file_size`, `enable_blob_garbage_collection`, `blob_garbage_collection_age_cutoff` | off / 0 / 256 MiB / off / 0.25 (tier 3: on, 4096, GC on) | key-value separation ablation at 10 KB values |
| `write_buffer_size`, `max_write_buffer_number`, `min_write_buffer_number_to_merge` | 64 MiB, 2, 1 | memtable sizing sets flush frequency and L0 file size |
| `max_background_jobs` | 4 | compaction parallelism; affects stalls |
| `level0_file_num_compaction_trigger`, `max_bytes_for_level_base`, `target_file_size_base`, `level_compaction_dynamic_level_bytes` | 4, 256 MiB, 64 MiB, true | level shape, which drives leveled write amplification |
| `block_cache_bytes`, `bloom_bits_per_key`, `block_size`, `cache_index_and_filter_blocks` | 512 MiB, 10, 4096, false | read path; bloom only helps point lookups |
| `use_direct_reads`, `use_direct_io_for_flush_and_compaction` | false, false | buffered I/O: RocksDB uses the page cache **and** its block cache |
| `advise_random_on_open` | true | readahead parity with LMDB's `MDB_NORDAHEAD` |
| `bytes_per_sync`, `wal_bytes_per_sync` | 0, 0 | no incremental background syncs; the commit policy controls durability |
| `use_fsync` | false | Sync → `fdatasync` (Linux) or `F_FULLFSYNC` (macOS) |
| `max_open_files` | -1 | keep all table readers open |
| `write_mode` | `write_batch` | puts are buffered in a WriteBatch and `Write(sync=durable)` runs every N ops, mirroring one LMDB txn per N ops. `per_op` = `Put(sync=false)` per op plus `SyncWAL()` every N ops. |

The harness also sets `stats_dump_period_sec=0` and `stats_persist_period_sec=0` so that no unplanned stats writes land in the data dir. Every run saves the effective options as RocksDB's own `rocksdb_OPTIONS.ini` plus the `GetStringFrom*Options` output in `summary.json`.

### LMDB options (`configs/engines/lmdb_default.json`)

| Option | Value | Why |
|---|---|---|
| `map_size_bytes` | 1 TiB | must be ≥ 2× the logical dataset (checked); the file grows as needed |
| `no_readahead` | true (`MDB_NORDAHEAD` → `madvise(MADV_RANDOM)`) | readahead hurts random access on a larger-than-RAM dataset; matches `advise_random_on_open` |
| `write_map` | false | dirty pages are written with `pwrite`, not msync'd from a writable mmap |
| `no_meta_sync` | false; **refused** with `durable=true` | `MDB_NOMETASYNC` can lose the last commit |
| `max_readers` | 16 (must be ≥ 4) | reader-table slots; the worker's read txn and the stats thread's need 2 |

`MDB_NOTLS` is always set. It lets the worker hold a write txn while using its own read txn, and lets the stats thread take short read txns.

### Durability mapping (verified in both engines' source)

| | RocksDB (`write_batch`, `durable=true`) | LMDB (`durable=true`) |
|---|---|---|
| Unit of commit | one `WriteBatch` of N puts → `Write(sync=true)` | one write txn of N puts → `mdb_txn_commit` |
| Durable points per commit | 1 (WAL sync) | 2 (data pages, then meta page) |
| Linux primitive | `fdatasync` | data pages: `fdatasync` (`fsync` on ext3/4 with kernel < 3.6); meta page: `pwrite` on a second fd opened `O_DSYNC`, with **no** second `fdatasync` |
| macOS primitive | `fcntl(F_FULLFSYNC)` (`HAVE_FULLFSYNC`, confirmed in the dylib) | `fcntl(F_FULLFSYNC)` for data pages; meta page `pwrite` on the `O_DSYNC` fd followed by another `F_FULLFSYNC` |
| `durable=false` | `Write(sync=false)` | `MDB_NOSYNC` |

On macOS, plain `fsync()` does not flush the drive's cache. Both engines use `F_FULLFSYNC`, and so do the calibration and device-ceiling scripts, so the comparison is fair. `F_FULLFSYNC` is much slower than Linux `fdatasync` on NVMe, which is one more reason macOS numbers are pilot-only.

## Running

```bash
# once per machine (see SETUP.md)
.venv/bin/python scripts/calibrate.py      --data-dir DATA
.venv/bin/python scripts/device_ceiling.py --data-dir DATA

# pilot (macOS-safe, about 5 min)
.venv/bin/python run.py --matrix configs/pilot.json --dry-run
.venv/bin/python run.py --matrix configs/pilot.json

# final (Linux + local NVMe)
.venv/bin/python run.py --matrix configs/final.json --data-dir /mnt/nvme/bench \
     --mem-limit 8G --pin-harness 4-11 --pin-monitor 2 --dry-run
.venv/bin/python run.py --matrix configs/final.json --data-dir /mnt/nvme/bench \
     --mem-limit 8G --pin-harness 4-11 --pin-monitor 2          # add --only '^t[12]-' to cut tier 3

.venv/bin/python analysis/check_run.py results/<run_id>       # run.py does this for every run
```

The final matrix has three tiers:

1. Write-only (load + 30 min update) for both engines at 100 B, 1 KB and 10 KB, with random and sequential keys, 3 repeats each (36 runs).
2. The 1 KB read suite (point reads with 10% interleaved misses, scans of 100 and 1000, 90/10 mixed), 3 repeats each (6 runs).
3. RocksDB universal compaction at 1 KB and 10 KB, plus blob-on at 10 KB, 2 repeats each (6 runs).

Repeats are shuffled within each repeat round with a fixed seed, so runs of one engine never all come first.

## Validity rules (enforced or checked)

- **Timed loop.** Keys and values are generated in chunks outside the per-op timer. No printing, file I/O, string building or RNG happens inside it; the stats thread does all output. With the null engine, the loop makes **0** `operator new` calls (`timed_region_allocations`). With RocksDB the counter also sees engine-internal allocations, about 1.5 per Get and 10 per Scan. With LMDB it reads 0 only because LMDB allocates with `malloc`, which this counter doesn't see, so that 0 is **not** proof that LMDB doesn't allocate. Generator time is reported as `gen_ns`; it was ≤1.3% of load wall time in the pilots.
- **Same op stream.** The same seed gives the same per-phase `stream_digest` for every engine (checked in pilots).
- **Equal durability.** Both engines use the same N and the same `durable` flag, and every run logs its sync mechanism. LMDB still has 2 durable points per commit against RocksDB's 1. That's inherent to the engines, and it's part of what's being measured.
- **Start gate.** The harness does no I/O, including opening the engine, until the monitor's baseline sample exists. Without the gate, calibration showed the monitor missing about 70% of a 1 GiB write.
- **Steady state, not burst.** Final update phases run 30 minutes. Analysis must pick the steady-state window explicitly (see the data dictionary).
- **Dataset larger than usable RAM.** `--mem-limit` caps memory through a cgroup, and the dataset is 2× that limit. `check_run.py` warns when this doesn't hold. Pilots deliberately don't satisfy it.
- **Repeats.** Use 3 (2 for ablations), interleaved, and report the spread.
- **Before measured runs:** calibration PASS, device ceiling measured, caches dropped (logged per run), and `check_run.py` PASS on every run.

## Known confounds

- **Caching isn't comparable.** LMDB relies entirely on the OS page cache through mmap. RocksDB uses its block cache plus the page cache (buffered I/O). An "equal cache budget" isn't achievable. The cgroup limit caps the total, and RAM and the limit are recorded.
- **LMDB page size = OS page size**: 16 KiB on Apple Silicon and 4 KiB on x86 Linux. LMDB write amplification for small random writes scales with the page size. In the pilot, LMDB at 100 B random showed about 105× (pipeline sanity check only).
- **macOS fsync semantics.** `F_FULLFSYNC` everywhere, which is slow and not comparable to Linux.
- **The macOS disk is shared with the OS.** Device-level amplification in the pilots was up to about 2× the process-level figure from background I/O. Use the process series on macOS. On Linux, use a dedicated NVMe.
- **LMDB has a single writer.** All writes go through one write txn per commit group. Multi-writer comparisons are out of scope.
- **Laptop thermals and power management** affect pilot runs; this is one reason pilot numbers never go in the blog.
- **1-second sampling smears short bursts** such as flushes and compaction spikes. `interval_ms` and `--interval` are configurable. Histograms are complete regardless of interval.
- **The filesystem journal and metadata** are inside the device-level numbers. Use the same filesystem and mount options for every run.
- **Read phases start right after the load** (and after `settle_before` when set), without a cache drop between phases. With `settle_before`, RocksDB reads see a fully compacted tree, which is its best case for reads; without it, they see compaction debt. Record which one you used.
- **The RocksDB info LOG and OPTIONS files** add small writes to the data dir; they're included in device and process bytes.
- **Closed-loop latency (coordinated omission).** The single worker issues the next op only after the previous one returns, so a stall is recorded as one slow op rather than as the many requests that would queue behind it at a fixed arrival rate. Tails are under-counted (`max` and the time series still show the stall). Comparisons between engines under the same loop are valid; "user-visible latency at X req/s" is not measured. See `docs/metrics.md` §3.4.
- **Some RocksDB settings run at their defaults:** `max_bytes_for_level_multiplier` (10), `level0_slowdown_writes_trigger` (20), `level0_stop_writes_trigger` (36), `soft_`/`hard_pending_compaction_bytes_limit` (64/256 GiB), `num_levels` (7), and the skip-list memtable. These defaults were checked against the 11.13.2 headers, and the effective values are in `rocksdb_OPTIONS.ini` for every run, but they aren't keys in `configs/engines/rocksdb_leveled.json`.
- **Clock resolution.** On Apple Silicon `steady_clock` ticks at about 41.7 ns, so sub-100 ns latencies are quantized.

## Unverified items (`TODO(verify)` in the code)

1. **512-byte unit of `/proc/diskstats` sectors.** Confirmed on a Linux 6.8 virtio disk with 512-byte logical blocks (1.0027× a known write), but **not yet on a 4 KiB-logical NVMe**. `calibrate.py` on the target settles it. (`monitor/backends/linux.py`, `scripts/calibrate.py`)
2. **Whether integrated BlobDB counts all blob writes in `rocksdb.blobdb.blob.file.bytes.written`**, and whether flush and compaction tickers already include blob bytes. Cross-check with device counters and the `Wblob` column. (`bench/src/rocksdb_engine.cc`, `analysis/README.md`)
3. **Whether RocksDB's `advise_random_on_open` is a no-op on macOS**, where there's no `posix_fadvise`. (`bench/src/rocksdb_engine.cc`)
4. **macOS `ri_diskio_byteswritten` attribution for deferred writeback.** Calibration matched a fsync'd write exactly, but buffered writeback attribution isn't documented. (`monitor/backends/macos.py`)
5. **Units of `ri_user_time` and `ri_system_time`.** Not used; CPU comes from psutil. (`monitor/backends/macos.py`)
6. **fio `libaio` availability and the bandwidth-log column layout on the target fio build.** Checked locally with fio 3.43 on macOS. (`scripts/device_ceiling.py`)
7. **`systemd-run --user --scope` behavior**: that it execs in place (same pid) and that the user manager delegates the memory controller. Also whether cgroup page-cache accounting covers LMDB's mmap pages as expected. (`run.py`, `SETUP.md`)
8. **The HdrHistogram CMake option `HDR_HISTOGRAM_BUILD_PROGRAMS`** in the SETUP build steps. (`SETUP.md`)

**Not yet tested on real Linux hardware:** building the C++ harness on Linux (its Linux-only code paths are `/proc/self/io` at exit and the non-Apple sync strings), the full Linux pilot, fio-based ceilings, taskset and systemd-run wrappers, and the cache-drop helper. The Linux monitor backend has only been tested on recorded kernel output plus one live session in a Linux VM (`tests/test_linux_backend.py`).
