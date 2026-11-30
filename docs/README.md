# docs/

Read in this order:

1. **[engines.md](engines.md)**: how RocksDB (LSM) and LMDB (copy-on-write B+tree) work, where each one's write amplification comes from, and predictions to test.
2. **[metrics.md](metrics.md)**: every metric we collect: what it means, where it lives, how it can mislead.
3. **[systems-concepts.md](systems-concepts.md)**: the OS and hardware topics the code relies on: page cache, fsync, mmap, diskstats, SSD internals, cgroups, pinning, clocks, signals.
4. **[codebase-walkthrough.md](codebase-walkthrough.md)**: the life of a run, every file, every design decision and why, bugs found, and a FAQ.

Reference material that lives elsewhere:
- `../README.md`: purpose, config reference, validity rules, known confounds, unverified items.
- `../SETUP.md`: installation, Azure notes, pre-run checklist.
- `../analysis/README.md`: the data dictionary, with exact columns and formulas.
