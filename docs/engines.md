# The two engines: how RocksDB and LMDB work

This covers what you need to understand everything this repo measures, and no more. Facts marked "(verified)" were checked against the exact versions we use, RocksDB 11.13.2 and LMDB 1.0.3, in their headers or source. Anything else is general knowledge about the designs. Treat it as a model, not a measurement.

Throughout, keep one question in mind: **for each byte the application writes, how many bytes reach the disk, and why?** That's write amplification (WA). The rest of this doc mostly explains where the extra bytes come from.

---

## 1. Shared vocabulary

| Term | Meaning here |
|---|---|
| **Record** | one key + one value. Ours are 16-byte keys and 100 B / 1 KB / 10 KB values. |
| **Logical bytes** | key + value bytes the app handed to the engine. This is the denominator of WA. |
| **Durable** | survives power loss. It requires an explicit sync call, because writing to a file only puts data in the OS page cache, in RAM. See systems-concepts.md. |
| **Commit / group commit** | making a batch of writes durable together, with one sync for N writes instead of N syncs. Our `sync_every_n_ops` is that N. |
| **Embedded engine** | a library linked into your process, with no server and no network. Both engines are embedded. |
| **Amplification** | *write* amp (disk bytes ÷ logical bytes), *read* amp (disk reads per lookup), *space* amp (bytes on disk ÷ live data). Designs trade these against each other. You can't minimize all three at once. |

---

## 2. RocksDB: a Log-Structured Merge tree (LSM)

### 2.1 The big idea

Never update data in place. Buffer writes in memory, write them out as big sorted immutable files, and merge those files in the background. Writes become sequential and cheap. The price is that data gets **rewritten several times** as it's merged, and reads may have to look in several places.

### 2.2 Write path (what a `put` does)

```
put(k,v) ─► WriteBatch (our harness collects N puts here)
             │  db->Write(batch, sync=durable)
             ▼
         1. WAL (write-ahead log) ── append; fdatasync if sync=true   ← durability
         2. memtable (in RAM, a skip list by default — verified)       ← visibility
             │ when memtable reaches write_buffer_size (64 MiB in our config)
             ▼
         3. immutable memtable ─ flush ─► L0 SST file (sorted, immutable)
             │ background compaction
             ▼
         4. L1, L2, … L6 (num_levels = 7, verified default)
```

- **WAL.** Every write is appended to a log file first. If the process crashes, the memtable is rebuilt from the WAL. With `sync=true`, `Write()` returns only after the WAL has been `fdatasync`'d (`F_FULLFSYNC` on macOS; verified in `env/io_posix.cc`). Once a memtable has been flushed to an SST, its WAL segment is no longer needed and gets deleted.
- **Memtable.** A sorted in-memory structure. "Sequential writes" in LSM talk means *disk* I/O. The memtable itself is mutated randomly in RAM, and that's fine.
- **Flush.** When the active memtable is full, it becomes immutable and a new one takes over. `max_write_buffer_number=2` allows one active and one being flushed. A background job writes the immutable one as an **SST** (Sorted String Table) file in **L0**.
- **SST file.** It's made of data blocks (`block_size=4096`), an index block, and a **bloom filter** block (`bloom_bits_per_key=10`). The file is never modified after it's written, only deleted.

### 2.3 Compaction, where LSM write amplification comes from

L0 files overlap each other, because each one is a memtable snapshot covering any keys. From L1 down, each level is one sorted, **non-overlapping** run split into files of about `target_file_size_base` (64 MiB).

**Leveled compaction** (our default, `compaction_style=leveled`):
- When L0 reaches `level0_file_num_compaction_trigger=4` files, they're merged into L1.
- Each level has a size target that is ×10 the previous one (`max_bytes_for_level_multiplier`, default 10, verified; **not** in our config file). With `level_compaction_dynamic_level_bytes=true`, the targets are computed backward from the last level, so the tree has the fewest levels the data needs.
- When level *n* is over target, a file from *n* is merged with **all overlapping files in n+1**. Because n+1 is ~10× bigger, moving 1 byte down typically rewrites several bytes of n+1.
- **Rough WA model:** WAL (1×) + flush (1×) + up to roughly fanout (~10) per level transition after that. Measured values in the literature are often 10–30×, but it varies a lot with record size, key order and how full the levels are. This is exactly why we measure instead of quoting.

**Universal compaction** (tier-3 ablation):
- Files are grouped into sorted runs that get merged when there are "enough" of similar size (tiered).
- Each byte is rewritten **fewer times**, so WA is lower. In exchange, more runs overlap (higher read amp), and a merge temporarily needs extra space (higher space amp).
- Our prediction to test: universal WA < leveled WA, with worse range scans.

**Sequential keys.** If keys arrive in sorted order, new SSTs don't overlap older ones. RocksDB can then **move** files down levels ("trivial move") instead of rewriting them. Expect much lower WA than with random keys. It's a big effect, and it's why the matrix has both key patterns.

**Updates** (our `update` phase). Old versions stay on disk until compaction merges them away. Before that they're garbage, which is space amplification. During that merge they're rewritten, which is write amplification.

### 2.4 Write stalls

Compaction runs in the background with `max_background_jobs=4` threads. If writes arrive faster than compaction can keep up, RocksDB deliberately **slows down or stops writes**. The triggers (verified defaults; **not** in our config):
- L0 has ≥ 20 files → slowdown; ≥ 36 → stop (`level0_slowdown_writes_trigger`, `level0_stop_writes_trigger`).
- Pending compaction bytes ≥ 64 GiB → slowdown; ≥ 256 GiB → stop (`soft_` / `hard_pending_compaction_bytes_limit`).
- Too many memtables waiting to flush.

Stall time shows up in `rocksdb.stall.micros`, `rocksdb.is-write-stopped`, `rocksdb.actual-delayed-write-rate`, and as p99/max latency spikes. **This is the "burst vs steady state" problem.** For the first minutes the LSM absorbs writes into memtables and L0 and looks fast. Later it's paying compaction debt. Measure the steady state.

### 2.5 Read path

**Point lookup** (`get`): check the memtable, then the immutable memtables, then **every L0 file**, newest first, because they overlap. Then at most **one file per level** in L1+, because those levels don't overlap. For each candidate file:
1. Check the **bloom filter**, which is in memory (`cache_index_and_filter_blocks=false` keeps index and filter blocks outside the block cache, pinned in table-reader memory). A bloom filter answers "definitely not here" or "maybe here". At 10 bits per key the false-positive rate is about 1%. That's a well-known figure, not verified against this version.
2. If "maybe", use the index block to find the data block, then read it from the **block cache** (`block_cache_bytes=512 MiB`) or from disk.

Bloom filters only help **point** lookups. A range has no single key to test. This is why missing-key lookups (`missing_ratio=0.1`) are interesting: a good filter makes misses almost free. Our missing keys are interleaved inside the key range (odd ids), so the filter is really tested. If they were all past the max key, the file key ranges alone would reject them.

**Range scan** (`scan`): RocksDB builds a **merging iterator** over the memtables, all L0 files and one iterator per level, and does a k-way merge as you call `Next()`. More overlapping sorted runs means more work per scan. That's why we predict RocksDB is slower than LMDB on range scans, and worse under universal compaction or with compaction debt. `settle_before=true` waits for compaction first, which gives RocksDB its best-case tree. Remember that when interpreting read results.

### 2.6 Key-value separation (BlobDB, tier-3 ablation)

With `enable_blob_files=true`, values ≥ `min_blob_size` (4096 in the ablation) are written to separate **blob files**. The SST stores only key + blob reference. Compaction then rewrites small entries instead of 10 KB values, which can cut WA a lot for large values. The idea comes from the WiscKey paper.

The costs:
- an extra read hop per lookup;
- range scans turn into random reads into blob files;
- garbage in blob files needs **blob GC** (`enable_blob_garbage_collection=true`, `blob_garbage_collection_age_cutoff=0.25`, which relocates live blobs from the oldest 25% of blob files during compaction).

Open question: whether the `rocksdb.blobdb.blob.file.bytes.written` ticker covers all blob writes (see README "Unverified items").

### 2.7 Caching in RocksDB

Our config uses **buffered I/O** (`use_direct_reads=false`), so the same data can sit in the **block cache** *and* in the **OS page cache**. That's double caching. LMDB has only the page cache. An "equal cache budget" between the two engines is therefore impossible to set exactly. The cgroup memory limit caps the total. See systems-concepts.md.

`advise_random_on_open=true` tells the OS not to read ahead on SST files, for parity with LMDB's `MDB_NORDAHEAD`.

### 2.8 What our RocksDB configuration fixes on purpose

- **Compression off.** LMDB has none, and our values are random bytes anyway.
- **Commit model `write_batch`:** N puts are buffered in a `WriteBatch`, then one `Write(sync=true)` runs. That mirrors LMDB's one transaction per N puts. Both give atomic, durable groups.
- **Stats dumps to LOG disabled**, so there are no unplanned writes. The RocksDB `LOG` file still exists, and its writes are included in the measurements.

---

## 3. LMDB: a copy-on-write B+tree on an mmap

### 3.1 The big idea

Keep one B+tree in one file and map the whole file into memory with `mmap`. Reads walk the tree directly in mapped memory, with no copying and no engine cache. Writes **never overwrite a live page**. They write modified copies, and then atomically switch which root is current. There's no WAL, because the old tree stays intact until the switch.

### 3.2 Files and pages

- `data.mdb` holds all pages. `lock.mdb` holds the reader table and the writer mutex.
- **Page size = OS page size** (verified: `ms_psize`). That's **16 KiB on Apple Silicon** and **4 KiB on x86-64 Linux**. It's the single biggest reason pilot (Mac) numbers can't be compared with final (Linux) numbers.
- Page types: branch (internal), leaf, **overflow**, meta (verified `P_*` flags).
- **Overflow pages.** If a node (key + value + header) is bigger than about half a page (`me_nodemax ≈ pagespace / 2`, verified), the value goes to its own run of contiguous overflow pages. On Linux 4 KiB pages: 100 B and 1 KB values stay inline in leaves, and 10 KB values use 3 overflow pages each. On 16 KiB pages, 10 KB values use 1 overflow page each.
- **Two meta pages** (`NUM_METAS 2`, verified). Each records a root page number and a transaction id. The one with the higher txnid is current.

### 3.3 B+tree basics (and a correction to the usual textbook picture)

A B+tree keeps all records in **leaf** pages in key order. **Branch** pages hold separator keys and child pointers. With a fanout of hundreds, a tree over millions of records is only 3–4 levels deep (`lmdb.depth` in our stats). The upper levels are tiny and stay cached.

**Correction:** textbook B+trees link leaf pages to their siblings for fast range scans. **LMDB does not.** Its page header has no sibling pointer. A cursor keeps a **stack of pages from root to leaf** (`mc_pg[CURSOR_STACK]`, verified) and climbs back up to the parent to reach the next leaf. The reason is copy-on-write: with sibling links, changing one leaf would also force copying its neighbors, whose links would change, and so on. Range scans are still fast, because neighboring leaves share parents that are already cached.

### 3.4 Write path: copy-on-write and commit

LMDB allows **one writer at a time** (a mutex in `lock.mdb`). A write transaction:

1. `mdb_put` finds the leaf. If the leaf is already "dirty" in this transaction, it's modified in a private copy. Otherwise LMDB **copies the leaf to a new page**, and also copies **every ancestor up to the root**, because each parent must point at the new child's page number. This is called path copying.
2. If a leaf overflows its page, it **splits** into two pages, and the parent gains a separator.
3. `mdb_txn_commit` (verified in `mdb.c`):
   - writes all dirty pages with `pwrite` (we don't use `MDB_WRITEMAP`);
   - **durable point 1:** `fdatasync` the data file (`F_FULLFSYNC` on macOS);
   - writes the **meta page** pointing at the new root, through a second file descriptor opened `O_DSYNC`, so that write is durable when it returns. This is **durable point 2.** There's no second `fdatasync` on Linux; macOS adds another `F_FULLFSYNC`.
4. Crash safety: if power dies before step 3's meta write, the old meta still points at the old, untouched tree. That gives atomic commits without a log.

**Free pages.** Pages replaced in transaction N become free, but only once **no reader** is still using a snapshot older than N. Free pages are tracked in an internal "free DB" (`FREE_DBI 0`, verified). A long-running read transaction blocks reuse, and the file grows. That's why our harness resets and renews its read transaction around every read.

### 3.5 Where LMDB write amplification comes from (with predictions)

Per commit, LMDB writes **every page touched in that transaction**, in full, plus the meta page. So WA depends on how many distinct pages N puts touch:

- **Random small records (worst case).** N = 1000 random keys land in roughly 1000 *different* leaves, and each one is rewritten whole. Per record, that's about one page for about 116 logical bytes:
  - Linux: 4096 / 116 ≈ **35×** (plus branch pages, splits and the meta page)
  - Mac pilot: 16384 / 116 ≈ 141×. The pilot measured about 105×; it's lower because some leaves receive 2+ keys in the same commit.
- **Larger N** (more ops per commit) means more keys share a leaf, so WA drops. The commit group size directly changes LMDB's WA. Keep that in mind when you choose `sync_every_n_ops`.
- **Sequential keys.** All inserts hit the rightmost leaf. A page fills, splits, and moves on, so each page is written roughly once when full. WA approaches about 1–2×.
- **10 KB values.** They mostly live in overflow pages that are written once, so WA is about (overflow pages × page size) ÷ 10 KB plus a small leaf and branch overhead. That's close to 1.2× on 4 KiB pages.
- **Updates** rewrite the leaf (or the overflow pages), copy-on-write again. Replacing a value in place is never done.

Compare this with RocksDB. LMDB's WA is driven by **page size ÷ record size and scatter**. RocksDB's is driven by **levels × fanout**. That's why "LSM is always better for writes" is wrong: at 10 KB values, or with sequential keys, LMDB can match or beat leveled RocksDB, and at 100 B random writes it probably loses badly. These are predictions. Write your own before the final runs.

### 3.6 Read path

- **Point lookup:** walk from the root down to the leaf in mapped memory. The pages are either already in the page cache or get **page-faulted** in from disk. LMDB has no cache of its own.
- **Range scan:** `MDB_SET_RANGE` positions a cursor at the first key ≥ start, and then `MDB_NEXT` walks leaves in order. The data is physically sorted, so there's no merge across files as in RocksDB.
- **Readers never block** and are never blocked. Each read transaction takes a slot in the reader table (`max_readers=16` in our config) and sees a consistent snapshot (MVCC).
- `MDB_NORDAHEAD` → `madvise(MADV_RANDOM)` (verified) disables OS readahead on the map. With random reads over a larger-than-RAM dataset, readahead would waste I/O and evict useful pages.
- Our harness `memcpy`s every value it reads. Without that, `mdb_get` would only return a pointer, and the page would never actually be touched or faulted in. LMDB would look unrealistically free.

### 3.7 LMDB settings and their meaning

| Flag / option | Effect | Our choice |
|---|---|---|
| `MDB_NOSYNC` | no syncs at commit | only when `durable=false` |
| `MDB_NOMETASYNC` | skips the durable meta write; the last commit can be lost | **refused** with `durable=true` |
| `MDB_WRITEMAP` | write through a writable mmap and msync | off (we use `pwrite`) |
| `MDB_NOTLS` | read txns aren't tied to threads | on: the worker holds a write txn plus its own read txn, and the stats thread reads too |
| `MDB_NORDAHEAD` | no readahead | on |
| `map_size_bytes` | maximum DB size (address-space reservation) | 1 TiB; must be ≥ 2× the dataset |
| `max_readers` | reader-table slots | 16 |

---

## 4. Side by side

| Aspect | RocksDB (leveled) | LMDB |
|---|---|---|
| Structure | memtable + levels of immutable sorted files | one B+tree in one file |
| Update strategy | out of place: new versions appended, merged later | copy-on-write pages, never overwrite a live page |
| Crash safety | WAL replay | two meta pages, atomic root switch |
| Syncs per durable commit | 1 (WAL) | 2 durable points (data, meta) |
| Main WA source | compaction rewrites (levels × fanout) | full-page rewrites per touched page (page size ÷ record size, scatter) |
| Best WA case | sequential keys (trivial moves), BlobDB for big values | sequential keys, big values |
| Worst WA case | random keys, many levels | small random writes, small commit groups |
| Space amp | old versions until compaction; universal needs merge headroom | freelist pages and partly filled leaves (~50–70% after random inserts) |
| Point read | memtable → L0 files → 1 file per level, with bloom filters | one root-to-leaf walk |
| Range scan | k-way merge across sorted runs | in-order leaf walk |
| Cache | block cache + OS page cache | OS page cache only (mmap) |
| Writers | many (we use 1) | exactly 1 |
| Background work | flush and compaction threads, which can stall writes | none; all work happens in the writing thread at commit |
| Latency shape | low p50, compaction-driven p99/max spikes | commit cost proportional to dirty pages; no background stalls |

---

## 5. Things you could be asked, with short answers

- **Why doesn't LMDB need a WAL?** Copy-on-write plus two meta pages: the old tree is valid until the new meta page is durably written.
- **Why does LMDB write amplification depend on `sync_every_n_ops`?** More puts per transaction means more of them share already-dirty pages, so fewer full-page writes per record.
- **Why does RocksDB write amplification depend on key order?** Sorted input produces non-overlapping SSTs, which can be moved between levels without rewriting.
- **Why are range scans slower in an LSM?** A scan must merge every overlapping sorted run (memtables, L0 files, one per level), and bloom filters can't help with ranges.
- **Do bloom filters help range scans?** No. They answer membership for one exact key.
- **Why do we copy every value we read?** So both engines really touch the bytes. For LMDB that forces the page fault, and without it reads would look free.
- **Why `settle_before` before reads?** So the reads measure a stable tree. With RocksDB, without it, you'd measure reads competing with leftover compaction. Both choices are valid; which one we used must be stated.
- **What does page size do to LMDB?** WA for small random writes scales roughly with page size: 4× worse on 16 KiB Mac pages than on 4 KiB Linux pages.
- **What can't we see?** The SSD's internal write amplification (garbage collection inside the drive). Our counters stop at the block layer.
