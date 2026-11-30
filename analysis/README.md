# Data dictionary

This file is the contract between collection and analysis. You should be able to write the analysis using only this file, without reading any collection code.

## Conventions

- **`epoch_ms`**: wall-clock time (CLOCK_REALTIME) in integer milliseconds since the Unix epoch. The harness (C++ `system_clock`) and the monitor (Python `time.time_ns()`) use the same clock on the same machine. **Join harness and monitor series on `epoch_ms`.**
- **`mono_ns`**: monotonic clock of the process that wrote the row. It's only good for ordering rows inside one file and must never be compared across files or processes.
- **Cumulative** columns are raw counters that only go up within a run (`check_run.py` enforces this). Compute every rate or ratio from **deltas between two rows**.
- **Gauge** columns are instantaneous values such as memory size or pending compaction bytes. Never take deltas of gauges.
- **Interval** columns describe only the samples taken since the previous row. The only ones are the harness's `interval_*` latency columns.
- **Never assume the sample interval is exactly 1.000 s.** Always divide by the actual timestamp delta.
- All byte counts are in bytes, and all latencies are in nanoseconds unless the name says otherwise.

## Files in `results/<run_id>/`

| File | Writer | One row per | Notes |
|---|---|---|---|
| `harness_timeseries.csv` | harness stats thread | interval (default 1 s), plus a final row per phase or settle period | logical work and latency |
| `engine_stats_timeseries.csv` | harness stats thread | same rows as above | columns differ per engine |
| `monitor_device.csv` | monitor | sample × device | device-level I/O, raw OS counters |
| `monitor_process.csv` | monitor | sample (while the harness pid exists) | process-level I/O and CPU |
| `monitor_system.csv` | monitor | sample | system CPU, memory, data-dir size |
| `monitor_meta.json` | monitor | — | backend, devices, counter sources, known limits |
| `latency_hist_<phase>.csv` | harness | histogram bucket | full per-op latency histogram for the phase |
| `latency_hist_<phase>_commit.csv` | harness | histogram bucket | commit-only latency histogram |
| `engine_stats_<phase>.txt` | harness | — | raw engine dump at phase end (RocksDB `rocksdb.stats` + all tickers; LMDB env/stat) |
| `summary.json` | harness | — | config, build, engine version and options, per-phase results |
| `meta.json` | orchestrator | — | environment, commands, references to calibration and device ceiling |
| `config.json` | orchestrator | — | exact harness config used |
| `stdout.log`, `stderr.log` | harness | — | |
| `monitor_stdout.log` | monitor | — | |
| `check_run.txt` | `check_run.py` | — | validation result for this folder |
| `rocksdb_OPTIONS.ini`, `rocksdb_LOG.txt` | harness (RocksDB only) | — | RocksDB's own effective options file and info log |

`results/runs_index.jsonl` gets one line per run: run_id, engine, entry, repeat, exit code, status and check result.
`results/device_ceiling.json` and `results/calibration_*.json` are machine-level files. Each `meta.json` references them by path and sha256.

## `harness_timeseries.csv`

| Column | Kind | Meaning |
|---|---|---|
| `epoch_ms`, `mono_ns` | — | sample time |
| `phase` | — | phase name (e.g. `load`, `update`, `read-range-100`), or `settle:<next phase>` while waiting for compaction |
| `cum_ops` | cumulative | ops completed in the run (puts + gets + scans; one scan = one op) |
| `cum_write_ops`, `cum_read_ops`, `cum_scan_ops` | cumulative | the same, split by type |
| `cum_logical_bytes_written` | cumulative | Σ(key_size + value_size) over completed puts. **This is the denominator for write amplification.** |
| `cum_logical_bytes_read` | cumulative | Σ(key + value bytes) returned by gets and scans |
| `cum_commits` | cumulative | commit calls (one per `sync_every_n_ops` puts, plus one final partial group per phase) |
| `cum_not_found` | cumulative | gets that missed (intended misses come from `missing_ratio`) |
| `interval_lat_count` | interval | ops recorded since the previous row |
| `interval_lat_p50_ns`, `_p99_ns`, `_p999_ns`, `_max_ns` | interval | per-op latency percentiles over this interval. An op that closes a commit group includes the commit time. 0 if count is 0. |
| `interval_commit_count`, `interval_commit_p50_ns`, `_p99_ns`, `_max_ns` | interval | commit-only latency |
| `cum_gen_ns` | cumulative | time the worker spent generating key/value chunks. This time is outside the per-op timer but inside wall time; it should be a negligible share. |

Per-op latency is measured with `steady_clock` around the engine call only. On Apple Silicon the real tick is about 41.7 ns (histogram buckets 125, 166, ... ns). On Linux x86 it's about 1 ns.

## `engine_stats_timeseries.csv`

### RocksDB

Tickers (cumulative). The names are RocksDB's own (`monitoring/statistics.cc`, v11.13.2):

| Column | Meaning |
|---|---|
| `rocksdb.bytes.written` | bytes passed to `Write()` (user keys + values + batch overhead) |
| `rocksdb.wal.bytes` | bytes written to the WAL |
| `rocksdb.wal.synced` | number of WAL syncs |
| `rocksdb.flush.write.bytes` | bytes written by memtable flushes (new L0 SSTs) |
| `rocksdb.compact.read.bytes`, `rocksdb.compact.write.bytes` | bytes read and written by compaction |
| `rocksdb.stall.micros` | cumulative write-stall time, µs |
| `rocksdb.blobdb.blob.file.bytes.written` | blob file bytes written (TODO(verify): whether integrated BlobDB counts both flush-time and compaction-time blob writes here) |
| `rocksdb.bytes.read`, `rocksdb.block.cache.hit`, `rocksdb.block.cache.miss`, `rocksdb.bloom.filter.useful` | read-path counters |

Properties (gauges):

| Column | Meaning |
|---|---|
| `rocksdb.estimate-pending-compaction-bytes` | compaction debt |
| `rocksdb.num-running-compactions`, `rocksdb.num-running-flushes` | background jobs in progress |
| `rocksdb.compaction-pending` | 0/1 |
| `rocksdb.is-write-stopped` | 0/1 |
| `rocksdb.actual-delayed-write-rate` | bytes/s, 0 when not delayed |
| `rocksdb.cur-size-all-mem-tables`, `rocksdb.num-immutable-mem-table` | memtable state |
| `rocksdb.live-sst-files-size`, `rocksdb.total-sst-files-size`, `rocksdb.live-blob-file-size`, `rocksdb.total-blob-file-size` | on-disk size by engine accounting |
| `rocksdb.block-cache-usage`, `rocksdb.estimate-num-keys` | |
| `rocksdb.num-files-at-level<N>` | SST count per level, N = 0..num_levels-1 |

A value of -1 means the property was unavailable.

### LMDB

All columns are gauges except `lmdb.last_txnid`, which is cumulative.

| Column | Meaning |
|---|---|
| `lmdb.psize` | page size in bytes. **16384 on Apple Silicon macOS, 4096 on x86-64 Linux.** |
| `lmdb.depth` | B+tree depth |
| `lmdb.branch_pages`, `lmdb.leaf_pages`, `lmdb.overflow_pages` | page counts of the main DB. Values larger than a page live in overflow pages. |
| `lmdb.entries` | records |
| `lmdb.last_pgno` | highest page number used; the file's high-water mark |
| `lmdb.last_txnid` | last committed transaction id (cumulative) |
| `lmdb.map_size`, `lmdb.num_readers` | |

Every engine-stats row also carries `sample_us`, the time the stats thread spent sampling. It's informational.

## `monitor_device.csv` (device level; never merge with process level)

There is one row per device per sample. On Linux, `device` is the partition, then the whole disk, then dm/md slaves where present, each logged separately. Use the **whole disk** row for amplification, because partition rows don't count flushes.

**Linux** (`/proc/diskstats`, Documentation/admin-guide/iostats.rst). All columns are cumulative except `ios_in_progress`, which is a gauge:
`reads_completed, reads_merged, sectors_read, ms_reading, writes_completed, writes_merged, sectors_written, ms_writing, ios_in_progress, ms_doing_io, weighted_ms_doing_io, discards_completed, discards_merged, sectors_discarded, ms_discarding, flushes_completed, ms_flushing`.
**Sector = 512 bytes**, the kernel block-layer unit regardless of the device's logical block size. That was confirmed on a 512-byte device; TODO(verify) on a 4 KiB-logical NVMe, which `calibrate.py` settles. Counters reset on reboot or overflow, so treat a decrease as a reset.

**macOS** (ioreg `IOBlockStorageDriver` "Statistics", cumulative since boot):
`bytes_read, bytes_written, ops_read, ops_written, total_time_read_ns, total_time_write_ns, latency_time_read_ns, latency_time_write_ns, errors_read, errors_written, retries_read, retries_written`.
These are physical-disk counters (`disk0`), shared with the whole OS.

## `monitor_process.csv` (process level)

**Linux** (`/proc/<pid>/io`, proc_pid_io(5)), cumulative: `rchar, wchar, syscr, syscw, read_bytes, write_bytes, cancelled_write_bytes`.
`write_bytes` counts bytes sent to the storage layer that are attributed to the process. Net written bytes = `write_bytes - cancelled_write_bytes`, where cancelled bytes are dirty data that was truncated or deleted before writeback.

**macOS** (`proc_pid_rusage(RUSAGE_INFO_V4)`): `ri_diskio_bytesread`, `ri_diskio_byteswritten`, `ri_logical_writes`, `ri_pageins` are cumulative; `ri_phys_footprint` is a gauge.

Both platforms also log `cpu_user_s`, `cpu_system_s` (cumulative CPU seconds of the harness, all threads), `rss_bytes` (gauge) and `num_threads` (gauge).

Rows stop when the harness exits. The exact counters at exit are in `summary.json` → `process_io_at_exit`, read right after the engine is closed and **before** the harness copies its artifacts (RocksDB LOG/OPTIONS). **Use it as the final process-level value**, because the last monitor row can be up to one interval early. It still includes the harness's own CSV and `summary.json` writes made during the run. Their approximate size is in `process_io_at_exit.harness_output_bytes_in_out_dir_at_read`, which is a lower bound because `summary.json` is rewritten after each phase. Subtract it when it isn't negligible compared with the engine's writes.

## `monitor_system.csv`

`sample_us` is the time the monitor spent sampling.
`cpu_<field>_s` are cumulative system-wide CPU seconds; the field names come from psutil and differ by platform (Linux adds `iowait`, `irq`, `softirq`, `steal`, ...).
`mem_total_bytes` and `mem_available_bytes` are gauges.
On Linux, `meminfo_{MemTotal,MemAvailable,Cached,Dirty,Writeback}_bytes` are gauges. `Dirty` and `Writeback` show how much written data is still waiting in RAM.
`datadir_apparent_bytes` (Σ st_size), `datadir_allocated_bytes` (Σ st_blocks × 512) and `datadir_files` are gauges.

## Latency histograms (`latency_hist_<phase>[_commit].csv`)

Columns: `lowest_equivalent_ns, highest_equivalent_ns, count`. These are HdrHistogram buckets with 3 significant digits, from 1 ns to 1 h, and only non-empty buckets are written. Σcount equals the phase's `ops` (or `commits`). To get a percentile, sort by value, take the cumulative count, and find the first bucket whose cumulative count is at least p × total. Report `highest_equivalent_ns`, which is HdrHistogram's convention.

## `summary.json` (harness)

Top level:

| Key | Meaning |
|---|---|
| `engine`, `engine_version` | |
| `config` | the exact input config |
| `derived` | `num_records`, `logical_dataset_bytes`, `value_pool_digest` |
| `build` | build type, flags, compiler, library versions |
| `effective_engine_config` | everything the engine actually uses, including the sync mechanism |
| `pid` | |
| `start_gate_released_epoch_ms` | |
| `process_io_at_exit` | exact process I/O counters at exit (see above) |
| `status` | `ok`, `invalid`, `interrupted` or `error` |

Each entry in `phases[]`:

| Key | Meaning |
|---|---|
| `name`, `workload`, `spec` | |
| `start_epoch_ms`, `end_epoch_ms`, `wall_s` | |
| `ops` | ops completed |
| `logical_bytes_written`, `logical_bytes_read`, `commits`, `not_found`, `gen_ns` | |
| `op_latency`, `commit_latency` | count, min, mean (upper bound), p50/p90/p99/p99.9/p99.99, max |
| `checks` | unexpected misses or hits, value-size mismatches, short scans; any non-zero value makes the phase invalid |
| `engine_stats_sample_errors`, `engine_stats_last_error` | engine-stats samples that failed; their row is written with -1 values |
| `timed_region_allocations` | operator-new calls inside the timed region (see README) |
| `stream_digest` | identical across engines for the same seed and config |
| `final_engine_stats` | |
| `settle_before` | times and result of the compaction wait, or null |

## Formulas

Use the same window [t0, t1] for every series. Pick rows from each file with `epoch_ms` closest to t0 and t1, and record which rows were used.

**Write amplification, device level.** Use the whole-disk row.

```
WA_dev = Δ(device bytes written) / Δ(cum_logical_bytes_written)
         Linux: Δsectors_written × 512;  macOS: Δbytes_written
```

It includes everything that hit the device: WAL, flush, compaction, LMDB page copies and meta pages, plus the filesystem journal and metadata, and any other process's I/O. Subtract nothing silently. Report the background rate from a pre-run idle window if you correct for it.

**Write amplification, process level.**

```
WA_proc = Δ(write_bytes − cancelled_write_bytes) / Δ(cum_logical_bytes_written)     (Linux)
WA_proc = Δ(ri_diskio_byteswritten)               / Δ(cum_logical_bytes_written)     (macOS)
```

For the whole run, use `process_io_at_exit` as the end value and 0 as the start value (counters are per process lifetime).

**Write amplification, engine-reported (RocksDB).**

```
WA_engine = Δ(rocksdb.wal.bytes + rocksdb.flush.write.bytes + rocksdb.compact.write.bytes
              [+ rocksdb.blobdb.blob.file.bytes.written if not already inside flush/compaction — TODO(verify)])
            / Δ(cum_logical_bytes_written)
```

Cross-check against WA_dev and WA_proc and against the `W-Amp` column of `rocksdb.stats` in `engine_stats_<phase>.txt`. Note that RocksDB's `W-Amp` column uses a different denominator (bytes flushed or written into the level), so it's not directly comparable.

**Instantaneous write amplification.** Use consecutive rows i−1 → i, or a rolling window k of 10–60 s to damp the 1-s smear. It's undefined when Δlogical is about 0, for example during settle or compaction after the load. Plot those points as background write rate instead.

```
WA_inst(i) = Δdevice_bytes(i) / Δlogical_bytes(i)
```

**Bandwidth (MB/s)** is `Δbytes / ((epoch_ms_i − epoch_ms_{i−1}) / 1000) / 1e6`. Use the actual timestamp delta, never an assumed 1.000 s. Compare it with `results/device_ceiling.json` (`steady_bytes_per_s`).

**Throughput (ops/s)** is `Δcum_ops / Δt` over the same windows, or `phases[].ops / phases[].wall_s` for whole phases.

**Steady state.** Exclude the first part of a phase until the rolling 60-s WA_inst and throughput stop trending; for LSMs, look also at whether pending-compaction-bytes is bounded. Report the chosen window, because whole-phase averages mix the burst with the steady state.

**Device utilization (Linux).** `Δms_doing_io / Δt_ms` per interval. On NVMe with deep queues this saturates early and does not mean the device is at its bandwidth ceiling; compare against the device ceiling instead.

**Harness CPU share.** `Δ(cpu_user_s + cpu_system_s) / Δt`, measured in cores. RocksDB's background threads count as part of the harness process. A value near 1.0 during foreground-bound phases means the single worker thread is CPU-bound.
