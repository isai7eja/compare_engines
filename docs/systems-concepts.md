# Systems concepts used in this repo

This covers every OS, hardware and measurement topic the code depends on: what each one is, why it matters for *this* benchmark, and where it appears in the repo. Read engines.md first if you haven't.

---

## 1. Writing to a file is not writing to disk

### 1.1 The page cache

When a program calls `write()`, the kernel copies the bytes into the **page cache**, which is RAM managed by the OS, marks those pages **dirty**, and returns immediately. The data reaches the disk later through **writeback**: kernel threads flush dirty pages after a delay or under memory pressure.

Reads go through the same cache. A read of data that's already cached never touches the disk.

Consequences for us:
- **A fast write isn't a durable write.** Without a sync, a benchmark measures memcpy into RAM.
- **A dataset that fits in RAM hides the disk entirely.** That's why final runs use a dataset 2× the usable memory, and why `check_run.py` warns otherwise.
- **Leftover cache from a previous run would speed up the next one.** So `run.py` drops caches before every run: `echo 3 > /proc/sys/vm/drop_caches` on Linux, `purge` on macOS. Both need root, and the result is logged in `meta.json → drop_caches`.
- On Linux, `meminfo_Dirty_bytes` and `meminfo_Writeback_bytes` in `monitor_system.csv` show how much data is still waiting in RAM.

### 1.2 Making data durable

| Call | What it guarantees | Used by |
|---|---|---|
| `fsync(fd)` | file data **and** metadata (size, mtime) on stable storage | RocksDB if `use_fsync=true`; `calibrate.py` on Linux |
| `fdatasync(fd)` | file data, plus only the metadata needed to read it back (e.g. size, not mtime). Cheaper. | RocksDB WAL sync (Linux); LMDB data pages (Linux) |
| `O_DSYNC` open flag | every `write()` on that fd behaves as if followed by `fdatasync` | LMDB's meta-page fd |
| `fcntl(fd, F_FULLFSYNC)` (macOS) | flushes the **drive's own write cache** too. Plain `fsync()` on macOS does *not* guarantee that. | both engines on macOS, and our scripts |
| `sync()` / `os.sync()` | flush everything system-wide | `run.py` after the harness exits, so late writeback lands inside the monitored window |

Disks have volatile write caches of their own. A "durable" sync must also flush or bypass them. Linux `fsync`/`fdatasync` send a flush command to the device. macOS only does that with `F_FULLFSYNC`, which is why `F_FULLFSYNC` is so much slower and why Mac latency numbers aren't comparable with Linux.

**Group commit** is the reason `sync_every_n_ops` exists. A sync costs roughly the same whether it covers 1 record or 1000, so batching N records per sync divides the cost by N. That's the main reason batching helps, as noted in your carryover notes.

### 1.3 Bypassing the cache

- `O_DIRECT` (Linux) reads and writes straight between your buffer and the device, skipping the page cache. fio uses it (`--direct=1`) to measure the raw device. RocksDB can use it (`use_direct_reads`), but we keep it off.
- `F_NOCACHE` (macOS) does roughly the same thing. It doesn't evict pages that are already cached, though, which is why the macOS read calibration still read from cache.
- `posix_fadvise(POSIX_FADV_DONTNEED)` (Linux) asks the kernel to drop a file's cached pages.

---

## 2. Memory mapping (how LMDB reads)

`mmap` maps a file into the process's address space, so the file's bytes appear as memory. The first time you touch a page that isn't in RAM, the CPU raises a **page fault**, and the kernel reads that page from disk into the page cache and maps it in. Later accesses are plain memory reads.

- LMDB maps its whole data file read-only (we don't use `MDB_WRITEMAP`) and writes changes with `pwrite`.
- **Touching is what triggers I/O.** If our harness only took LMDB's pointer and never read the bytes, no fault would happen and no disk read would be counted. That's why every value is `memcpy`'d.
- **Readahead:** on a fault or a sequential read, the kernel speculatively reads neighboring pages. That helps sequential scans and hurts random lookups on data bigger than RAM, because it wastes I/O and evicts useful pages. `madvise(MADV_RANDOM)` (LMDB `MDB_NORDAHEAD`) and `posix_fadvise(RANDOM)` (RocksDB `advise_random_on_open`) turn it off. We set both, for parity.
- `map_size` reserves *address space*, not disk or RAM. 1 TiB of virtual space costs nothing on a 64-bit machine.
- RSS (resident set size) includes LMDB's mapped pages that are in RAM. Keep that in mind when you read `rss_bytes`.

---

## 3. The storage stack and its counters

```
application ─ write()/pwrite() ─► page cache ─ writeback ─► filesystem (ext4/APFS)
      ─► block layer (requests, merging, scheduler) ─► device driver (NVMe) ─► SSD controller (FTL) ─► flash
         ▲ /proc/diskstats counts here                                            ▲ invisible to us
```

### 3.1 `/proc/diskstats` (device level, Linux)

There's one line per block device and per partition, with cumulative counters since boot: reads and writes completed, **sectors** read and written, time spent, I/Os in flight, discards, flushes. The kernel docs are in Documentation/admin-guide/iostats.rst.

- **Sector = 512 bytes** in the block layer's accounting, regardless of the device's real block size. This matched a known write on a 512-byte device. It's still `TODO(verify)` on 4 KiB NVMe, and `calibrate.py` settles it on the target machine.
- **Partition lines don't count flushes** (we verified this on a real kernel). That's why the monitor logs both the partition and the whole disk.
- It counts **all** I/O to the device, from any process, including the filesystem journal. That's why the final data dir must be on a dedicated NVMe with nothing else running.

### 3.2 `/proc/<pid>/io` (process level, Linux)

| Field | Meaning |
|---|---|
| `rchar`, `wchar` | bytes passed to read/write syscalls, cache hits included |
| `read_bytes`, `write_bytes` | bytes really fetched from or sent to the storage layer for this process |
| `cancelled_write_bytes` | dirty data that never got written because the file was truncated or deleted first |

Net process writes are `write_bytes − cancelled_write_bytes`. Reading another process's file requires the same user (ptrace read permission). The values are lifetime counters for that process. That's why the harness also reports its own final values (`process_io_at_exit`): the monitor's last sample can be up to one interval early.

macOS has no `/proc`. The equivalent is `proc_pid_rusage(RUSAGE_INFO_V4)` → `ri_diskio_bytesread/byteswritten`, which we call via ctypes. The struct layout comes from the SDK header. Device counters there come from `ioreg`'s `IOBlockStorageDriver` statistics for `disk0`.

### 3.3 Filesystems

- **ext4** (our Linux choice) **journals** metadata: changes are written to a journal before they're applied, which adds device writes that aren't the engine's. We use the same filesystem and mount options for every run. `noatime` stops reads from causing metadata writes, and we avoid `discard`, so online TRIM doesn't inject device ops mid-run.
- **APFS** (Mac) is copy-on-write and has snapshots and background services such as Spotlight and Time Machine. That's part of why Mac device counters are noisy (calibration device ratio 1.006× to 1.19×).

### 3.4 SSD internals: why amplification doesn't end at the device

Flash can be **written** only in pages (~4–16 KiB) and **erased** only in large blocks (hundreds of KiB to MiB). It can't overwrite in place. The SSD controller's **FTL** (flash translation layer) remaps logical addresses to fresh pages and runs **garbage collection**: it copies the still-valid pages out of a block and then erases the block. Those copies are **device-internal write amplification**, and they're invisible to us. Cloud VMs don't expose the drive's NAND write counters.

Sequential writes help the FTL only if data written together also dies together, so whole blocks become invalid at once. LSM SSTables, written as a file and deleted as a file, fit that pattern. That's the point from your notes about the cost moving up a layer into compaction.

SSDs often have a fast **SLC cache**: writes are quick until it fills, then drop to the native speed. Cloud disks may also throttle. That's why `device_ceiling.py` runs long, uses a test size larger than RAM, reports **initial vs steady-state** bandwidth, and warns on a sharp drop.

### 3.5 Cloud specifics

- **Network disks** (AWS EBS, Azure managed disks) have provisioned IOPS and throughput caps, and burst credits that run out. A benchmark on them measures the cap. That's why we use **local NVMe** (Azure Lsv3).
- Local NVMe is **ephemeral**: deallocating or moving the VM wipes it. Copy `results/` off before deallocating (SETUP.md).
- **Deallocate**, not just shut down the OS, or compute billing continues.

---

## 4. Memory limits: cgroups v2

A **cgroup** (control group) is a Linux kernel feature that limits the resources of a group of processes. `systemd-run --user --scope -p MemoryMax=8G -p MemorySwapMax=0 -- bench ...` runs the harness in a scope capped at 8 GiB, with no swap.

Why it matters: cgroup v2 charges **page cache** to the cgroup that caused it, so the cap limits how much of the dataset can be cached, LMDB's mmap pages included. That lets "dataset > RAM" hold with a 16 GiB dataset on a machine with far more RAM, which saves hours of load time and money. Things to verify on the target (`TODO(verify)`):
- that the user systemd manager delegates the memory controller;
- that `systemd-run --scope` execs in place, keeping the pid that `run.py` monitors.

**Swap** must be off (`swapoff -a`). Swapping adds unrelated device I/O and destroys latency.

---

## 5. CPUs: pinning, SMT, governors

- **Pinning** (`taskset -c 4-11`): restricts a process to specific CPUs. We pin the harness and the monitor to *different* CPUs so the monitor's sampling doesn't steal cycles from the worker.
- **SMT / hyper-threading:** one physical core shows up as 2 logical CPUs that share execution units. Pinning to two *siblings* of one core doesn't isolate anything. `lscpu -e` shows which CPUs share a CORE.
- **CPU 0** usually handles most interrupts, so keep it out of both sets.
- **Frequency governor:** `performance` keeps the clock high. Power-saving governors add variance. Azure guests often don't expose this setting, and it's logged either way.
- **Laptop thermals:** sustained load causes throttling. That's one more reason pilot numbers aren't publishable, and why repeats are interleaved across engines, so drift doesn't line up with one engine.

---

## 6. Processes, signals, and the orchestration pattern

- `run.py` starts the harness and the monitor with `subprocess.Popen`. They're **independent processes** that share only the wall clock.
- **Start gate:** the harness sleeps until a file exists, and `run.py` creates that file only after the monitor has written its first (baseline) sample. Without it, the monitor started ~0.5 s late and missed ~70% of a 1 GiB calibration write. It's a classic race condition between two processes.
- **Signals:** `SIGTERM` politely asks a process to stop, and the program can catch it; the harness then finishes the phase as `interrupted` and writes its summary. `SIGKILL` can't be caught: the process dies instantly with nothing written. `run.py` sends SIGTERM on timeout and SIGKILL only after 120 s. That's why the compaction wait was changed to check for stop requests every second.
- **exec wrappers:** `taskset` and `systemd-run --scope` replace themselves with the target program (exec), so the pid stays the same. `run.py` still looks the real `bench` process up to be safe.
- **PID reuse:** pids get recycled after a process exits. The monitor compares the process's creation time (psutil `is_running()`) so it never reads a different process that happens to receive the same pid.

---

## 7. Time and clocks

| Clock | Property | Used for |
|---|---|---|
| Wall clock (`CLOCK_REALTIME`, `system_clock`, `time.time_ns()`) | same value in every process; can jump if NTP adjusts it | `epoch_ms` in every CSV, **joining harness and monitor data** |
| Monotonic (`steady_clock`, `time.monotonic_ns()`) | never goes backward; meaningless across processes | measuring durations: per-op latency, intervals |

- Per-op latency uses `steady_clock`. On Apple Silicon it ticks every ~41.7 ns (a 24 MHz timebase), so the smallest histogram buckets are 125, 166, ... ns.
- **Sampling smear:** a 1-second counter sample averages everything inside that second. A 200 ms compaction burst looks like a smaller, longer one. The calibration's windowed integration error (−45% on a ~1.5 s write) shows how badly edges smear on short windows. `interval_ms` is configurable.
- **Never assume Δt = 1.000 s.** Sampling threads wake up late, so always divide by the real timestamp difference.

---

## 8. Measurement-tool concepts

- **HdrHistogram:** a histogram with logarithmic buckets at fixed relative precision (3 significant digits). Recording is O(1) and needs no allocation. An *interval recorder* lets one thread record while another swaps out the full histogram, without locks on the hot path. That's how the stats thread gets per-second percentiles.
- **Coordinated omission:** a closed-loop client sends fewer requests during a stall, so the stall is under-sampled. Our harness is closed-loop (see metrics.md §3.4).
- **fio:** the standard storage benchmark. We use it only to measure the device ceiling on Linux. Its options are `--direct=1` (bypass the cache), `--ioengine=libaio` (Linux async I/O), `--iodepth=32` (32 requests in flight), `--bs=1M`, `--time_based`, and `--write_bw_log` (per-second bandwidth).
- **Release builds:** `-O3 -DNDEBUG`. Debug builds are often 5–20× slower and full of assertions, so the harness refuses to run unless it's a Release build.
- **Allocation in the timed loop:** `malloc`/`new` can take locks and touch fresh memory (page faults), which adds noise. The harness replaces `operator new` with a version that counts calls made inside the timed region. The null engine proves the harness itself makes 0 such calls. Engine-internal allocations are part of the engine's cost and are allowed.
- **Atomics:** the worker publishes counters with relaxed atomic stores, and the stats thread reads them. That's cheap and race-free, which is fine for monotonic counters read approximately once per second.

---

## 9. Quick glossary

| Term | One-line meaning |
|---|---|
| WAL | write-ahead log; append first, so a crash can be replayed |
| SST | sorted, immutable RocksDB data file |
| memtable | RocksDB's in-RAM write buffer (a skip list) |
| compaction | merging SSTs to remove overlap and old versions |
| COW | copy-on-write: modify a copy, never the original |
| MVCC | readers see a consistent snapshot while writers continue |
| bloom filter | compact "definitely not / maybe present" test for one key |
| page fault | CPU trap when a mapped page isn't in RAM; the kernel loads it |
| dirty page | cached page modified but not yet written to disk |
| writeback | the kernel flushing dirty pages to disk |
| FTL | the SSD's address remapping and garbage-collection firmware |
| cgroup | Linux resource-limit group (memory, CPU, I/O) |
| p99 | latency that 99% of ops beat |
| steady state | the regime after warm-up, where rates stop trending |
| ephemeral disk | local disk wiped when the VM is deallocated or moved |
