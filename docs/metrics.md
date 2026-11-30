# What we measure, and how to read it

`analysis/README.md` is the exact contract: every column and every formula. This document explains **what each metric means, why we collect it, how it can mislead you, and which file holds it**.

---

## 1. The central metric: write amplification (WA)

```
            bytes that reached storage
  WA  =  ─────────────────────────────────────    over the same time window
            logical bytes the application wrote
```

**Logical bytes** = Σ (16-byte key + value) over every completed put, counted by the harness. It's `cum_logical_bytes_written` in `harness_timeseries.csv`. Puts to a key that already exists (updates) count again, because the app really did write those bytes again.

WA = 1 means every application byte was written exactly once. WA = 20 means each byte cost 20 bytes of device writes. That uses device bandwidth, can create stalls, and wears out the SSD.

### 1.1 Three ways to measure the numerator, and why we keep all three

| Level | Source | Includes | Misses / pollutes |
|---|---|---|---|
| **Device** | `monitor_device.csv` (`/proc/diskstats` sectors × 512; macOS ioreg `bytes_written`) | everything that hit the disk: WAL, flush, compaction, LMDB page copies and meta pages, **filesystem journal and metadata**, and **other processes** | anything inside the SSD itself |
| **Process** | `monitor_process.csv`, and `summary.json → process_io_at_exit` (`/proc/<pid>/io write_bytes`; macOS `ri_diskio_byteswritten`) | bytes the kernel sent to storage on behalf of *our* process, including RocksDB's background threads | the filesystem journal (written by kernel threads); it does include the harness's own small CSV and summary writes, whose size is recorded |
| **Engine-reported** (RocksDB only) | `engine_stats_timeseries.csv`: `rocksdb.wal.bytes + rocksdb.flush.write.bytes + rocksdb.compact.write.bytes` | what RocksDB believes it wrote | filesystem overhead, the info LOG, OPTIONS files; possibly blob bytes (open question) |

**Why three?** They check each other.
- If device ≈ process ≈ engine, the number is solid.
- If device ≫ process, something else wrote to the disk: other processes, the journal, or (on macOS) the OS. In the Mac pilot, device was up to 2× process for exactly this reason.
- If process ≫ engine, RocksDB is writing things its tickers don't count.

They are **never merged** into one series. Each is reported separately.

### 1.2 Where to take the window

- **Whole phase:** easy, but it mixes the warm-up burst with the steady state.
- **Steady state:** after the rolling write amplification and throughput stop trending, and (for RocksDB) once `rocksdb.estimate-pending-compaction-bytes` is bounded instead of growing. This is the number the blog should use, with the chosen window stated.
- **Instantaneous** (row to row, or a rolling 10–60 s): shows compaction bursts over time. Very noisy at 1 s, and undefined when logical bytes ≈ 0. For example, after a load, compaction keeps writing while the app writes nothing. Plot that as "background write rate" instead.

### 1.3 What WA does **not** include

**SSD-internal write amplification.** Inside an SSD, the flash translation layer moves valid pages around during garbage collection before erasing blocks. That multiplies writes again, invisibly. Neither `/proc/diskstats` nor cloud VMs expose it. So every WA number here is **engine-level** (plus filesystem). The blog must say so.

---

## 2. Throughput

```
ops/s  = Δ cum_ops / Δt          (Δt from epoch_ms, never an assumed 1.000 s)
MB/s   = Δ bytes / Δt / 1e6      (device, process, or logical bytes)
```

- **Phase throughput:** `summary.json → phases[].ops / wall_s`.
- **Over time:** from `harness_timeseries.csv`. This is where you see the LSM slow down once compaction debt builds.
- **Device bandwidth vs the device ceiling:** compare device MB/s with `results/device_ceiling.json → steady_bytes_per_s`. If an engine runs near the ceiling, the disk is the bottleneck and the engine can't go faster on this hardware. If it's far below, the bottleneck is elsewhere: fsync latency, CPU, or a single thread.
- **One op = one engine call.** A range scan of 1000 keys counts as **1 op**. Compare scans by scans/s and by bytes read per second, not by "ops".

---

## 3. Latency

### 3.1 What one sample is

For every op, the harness takes a `steady_clock` timestamp right before the engine call and right after it. When an op closes a commit group, its time **includes the commit**, because that's the latency a real client would see for that write. Commits are also recorded on their own in the commit histogram.

Only the engine call is timed. Key generation, counters and histogram recording sit outside the timer.

### 3.2 Percentiles and why we keep full histograms

- **p50** (median): the typical op. **p99**: 1 in 100 ops is slower than this. **p99.9 / p99.99 / max**: the tail, where compaction stalls and big commits show up.
- **Averages hide the tail.** One 2-second stall among a million fast ops barely moves the mean, but users notice it.
- Percentiles **can't be averaged** across intervals or runs. The p99 of a whole phase isn't the mean of the per-second p99s. That's why the harness saves the **full histogram** per phase (`latency_hist_<phase>.csv`) and builds overall percentiles from it.
- **HdrHistogram** stores values in logarithmic buckets with 3 significant digits. 1,234,567 ns is recorded as about 1,234,000–1,235,000 ns. That's precise enough for latency, uses fixed memory, and is fast enough to record every op.

### 3.3 Two latency series

| File / column | Granularity | Use |
|---|---|---|
| `harness_timeseries.csv` `interval_lat_p50/p99/p999/max_ns` | per interval (1 s) | latency **over time**: spikes lining up with compaction or stalls |
| `latency_hist_<phase>.csv` | whole phase, complete | overall percentiles, distribution shape |
| `..._commit.csv`, `interval_commit_*` | commits only | the cost of a durable commit: 1 sync (RocksDB) vs 2 durable points (LMDB) |

### 3.4 Caveat: coordinated omission (closed loop)

Our harness is **closed loop**: one thread issues the next op only after the previous one finishes. During a 500 ms stall it simply doesn't send ops, so the histogram gets **one** slow sample instead of the hundreds of requests that would have queued up in a real service receiving requests at a fixed rate. The tail is therefore **under-represented in the count**, though the stall itself is visible in `max` and in the time series.

That's fine for comparing engines under the same loop, but it isn't "latency a user would see at X requests/s". An open-loop (fixed-rate) generator would be needed for that, and it isn't implemented. State this in the blog.

### 3.5 Clock resolution

On Apple Silicon, `steady_clock` ticks every ~41.7 ns, so the smallest buckets are 125 ns, 166 ns, and so on. On x86 Linux it's ~1 ns. Sub-microsecond Mac numbers are coarse.

---

## 4. Engine-internal metrics (explain *why* the top-line numbers move)

### RocksDB (`engine_stats_timeseries.csv`)

| Metric | Kind | What it tells you |
|---|---|---|
| `rocksdb.wal.bytes`, `rocksdb.flush.write.bytes`, `rocksdb.compact.write.bytes`, `rocksdb.compact.read.bytes` | cumulative | the WA breakdown: how much came from WAL vs flush vs compaction |
| `rocksdb.stall.micros` | cumulative | total time writes were slowed or stopped |
| `rocksdb.is-write-stopped`, `rocksdb.actual-delayed-write-rate` | gauge | a stall is happening right now |
| `rocksdb.estimate-pending-compaction-bytes` | gauge | **compaction debt**. Growing means not at steady state. |
| `rocksdb.num-files-at-level0..6` | gauge | tree shape. L0 near 20 means a slowdown is coming. |
| `rocksdb.num-running-compactions/flushes` | gauge | background activity |
| `rocksdb.block.cache.hit/miss` | cumulative | read cache effectiveness: hit ratio = Δhit / (Δhit + Δmiss) |
| `rocksdb.bloom.filter.useful` | cumulative | SST reads avoided by the bloom filter |
| `rocksdb.live-sst-files-size`, `total-blob-file-size` | gauge | engine-reported space usage |

The end-of-phase dump `engine_stats_<phase>.txt` also has RocksDB's own per-level compaction table, including a `W-Amp` column. That column uses a **different denominator** from ours, so cross-check it but don't compare it directly.

### LMDB (`engine_stats_timeseries.csv`)

| Metric | What it tells you |
|---|---|
| `lmdb.depth` | tree height: lookup cost and path-copy length |
| `lmdb.leaf_pages`, `branch_pages`, `overflow_pages` | tree size and shape; overflow means large values |
| `lmdb.last_pgno` × `lmdb.psize` | file high-water mark: space used, including freed pages |
| `lmdb.entries` | record count, a sanity check |
| `lmdb.psize` | **page size**, the first thing to check when comparing machines |

---

## 5. Resource metrics (is the comparison fair, and what's the bottleneck?)

| Metric | File | Why |
|---|---|---|
| Harness CPU (`cpu_user_s + cpu_system_s`, Δ/Δt = cores) | `monitor_process.csv` | ≈1.0 core during a foreground phase means the single worker thread is **CPU-bound**, so the disk isn't the limit. RocksDB's background threads are included, so it can exceed 1. |
| System CPU (`cpu_*_s`, incl. `iowait` on Linux) | `monitor_system.csv` | is the machine saturated or idle? `check_run.py` warns if idle < 10%. |
| `rss_bytes` | `monitor_process.csv` | engine memory, LMDB's mapped pages included |
| `meminfo_Dirty`, `meminfo_Writeback` (Linux) | `monitor_system.csv` | how much written data is still waiting in RAM, which shows how far writeback lags |
| `datadir_apparent_bytes`, `datadir_allocated_bytes` | `monitor_system.csv` | **space amplification** = allocated bytes ÷ live logical bytes |
| Disk utilization (`Δms_doing_io / Δt`) | `monitor_device.csv` | % of time the device had I/O in flight. On NVMe this hits 100% long before the bandwidth limit, so don't treat it as "disk full speed". |
| `cum_gen_ns` | harness CSV | harness overhead from generating keys; must stay a tiny share (≤1.3% in pilots) |

---

## 6. Read metrics

- **Point reads:** latency percentiles and ops/s from `read-point`. `cum_not_found` must equal the intended misses (`missing_ratio`), and `checks.unexpected_*` must be 0.
- **Range scans:** latency per scan for lengths 100 and 1000, plus bytes read per second. Scans/s × length = records/s.
- **Read amplification** isn't computed directly, but you can estimate disk reads per lookup on a cold cache: Linux `Δsectors_read × 512` or `Δread_bytes` ÷ number of lookups. Compare that with the record size.
- **Mixed (90% reads / 10% writes):** both latencies under interference. Writes trigger RocksDB flushes and compactions while reads happen, and LMDB commits.

---

## 7. Validity numbers (not results, but you must check them)

| Number | Where | Must be |
|---|---|---|
| calibration ratios | `results/calibration_*.json` | process ≈ 1.00; device within tolerance |
| device ceiling (initial vs steady) | `results/device_ceiling.json` | no sharp-drop warning |
| `stream_digest` | `summary.json` phases | identical for both engines with the same seed |
| `timed_region_allocations` | `summary.json` | 0 for the null engine |
| `checks.*` | `summary.json` | all 0 |
| `status` | `summary.json` | `ok` |
| `check_run.txt` | run folder | PASS; read the WARNs |
| dataset vs usable RAM | `meta.json`, `check_run` | dataset larger than RAM for final runs |
| `drop_caches.ok` | `meta.json` | true for final runs |

---

## 8. Common misreadings to avoid

1. **Comparing a Mac pilot number with a Linux number.** Different page size, fsync semantics and disk.
2. **Averaging per-second p99s.** Use the histogram.
3. **Whole-phase WA for an LSM.** It includes the cheap early burst. Use the steady-state window.
4. **"LSM has higher WA" or "B-tree has higher WA" as a general claim.** It depends on record size, key order, commit size and compaction style. This experiment measures exactly that dependence.
5. **Treating device utilization of 100% as "disk saturated"** on NVMe.
6. **Assuming 1-s intervals.** Always divide by the real Δt.
7. **Forgetting what's excluded:** SSD-internal GC, and (in a closed loop) queueing delay.
