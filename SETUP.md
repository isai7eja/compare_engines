# SETUP

The target versions match on both platforms: **RocksDB 11.13.2, LMDB 1.0.3, HdrHistogram_c 0.12.1**, nlohmann_json 3.x, fio 3.x, Python 3 with psutil/pandas/matplotlib (`requirements.txt`; the exact tested set is in `requirements.lock.txt`).

`bench --print-build-info` shows the versions actually linked, and every run records them in `summary.json` → `build`. If the versions differ between your pilot machine and the final machine, results from the two are not comparable.

## macOS (dev and pilots only)

```bash
# Homebrew prefix may be non-standard (e.g. ~/homebrew); `brew --prefix` handles it.
xcode-select --install                     # Apple clang
brew install cmake rocksdb lmdb hdrhistogram_c nlohmann-json fio
brew list --versions rocksdb lmdb hdrhistogram_c   # expect 11.13.2, 1.0.3, 0.12.1

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt  # or requirements.lock.txt for the exact tested set
```

RocksDB comes from the Homebrew **bottle**, a prebuilt binary. Two checks confirm it's a release build with durable syncs:

```bash
nm -gU $(brew --prefix)/lib/librocksdb.dylib | grep -c 'DBImpl.*TEST_'   # expect 0: TEST_ methods exist only without NDEBUG
strings $(brew --prefix)/lib/librocksdb.dylib | grep -c 'F_FULLFSYNC'    # expect >0: syncs use F_FULLFSYNC
```

The bottle's exact compiler flags can't be recovered. They're recorded in meta as unknown, which is acceptable because macOS numbers are pilot-only.

## Ubuntu 22.04 / 24.04 (final runs)

Distro packages are too old (`librocksdb-dev` is 8.x and `liblmdb-dev` is 0.9.x), so **build RocksDB, LMDB and HdrHistogram from source** at the pinned versions:

```bash
sudo apt-get update
sudo apt-get install -y build-essential cmake git pkg-config nlohmann-json3-dev fio \
     python3-venv python3-dev zlib1g-dev
mkdir -p ~/src && cd ~/src

# RocksDB 11.13.2 (Release, shared). Compression libs OFF (compression is disabled at runtime anyway).
# WITH_LIBURING=OFF: the macOS build has no io_uring and the harness does not use async/MultiGet I/O.
curl -LO https://github.com/meta/rocksdb/archive/refs/tags/v11.13.2.tar.gz
tar xzf v11.13.2.tar.gz && cd rocksdb-11.13.2
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DROCKSDB_BUILD_SHARED=ON \
      -DWITH_GFLAGS=OFF -DWITH_TESTS=OFF -DWITH_BENCHMARK_TOOLS=OFF -DWITH_TOOLS=OFF -DWITH_CORE_TOOLS=OFF \
      -DWITH_LIBURING=OFF -DWITH_SNAPPY=OFF -DWITH_LZ4=OFF -DWITH_ZSTD=OFF -DWITH_ZLIB=OFF \
      -DFAIL_ON_WARNINGS=OFF
cmake --build build -j"$(nproc)" && sudo cmake --install build && cd ..

# LMDB 1.0.3 (its Makefile uses OPT = -O2 -g; no debug asserts unless MDB_DEBUG is set)
curl -LO https://git.openldap.org/openldap/openldap/-/archive/LMDB_1.0.3/openldap-LMDB_1.0.3.tar.bz2
tar xjf openldap-LMDB_1.0.3.tar.bz2 && make -C openldap-LMDB_1.0.3/libraries/liblmdb
sudo make -C openldap-LMDB_1.0.3/libraries/liblmdb install prefix=/usr/local

# HdrHistogram_c 0.12.1
curl -LO https://github.com/HdrHistogram/HdrHistogram_c/archive/refs/tags/0.12.1.tar.gz
tar xzf 0.12.1.tar.gz && cmake -S HdrHistogram_c-0.12.1 -B hdr-build -DCMAKE_BUILD_TYPE=Release -DHDR_HISTOGRAM_BUILD_PROGRAMS=OFF
cmake --build hdr-build -j"$(nproc)" && sudo cmake --install hdr-build
sudo ldconfig

cd /path/to/storage_decision
python3 -m venv .venv && .venv/bin/pip install -r requirements.lock.txt
```

TODO(verify): the HdrHistogram CMake option name `HDR_HISTOGRAM_BUILD_PROGRAMS`. If CMake warns that it's unused, drop it; it only skips the example programs.

Confirm the build before going further. `bench --print-build-info` must show `"build_type": "Release"`, `"ndebug": true`, `rocksdb_runtime_version` 11.13.2 and `lmdb_runtime_version` 1.0.3.

## Build and smoke test (both platforms)

```bash
cmake -S bench -B bench/build -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH="$(brew --prefix 2>/dev/null || echo /usr/local)"
cmake --build bench/build -j
bench/build/bench --print-build-info

# Smoke: stream digests are engine-independent and deterministic.
bench/build/bench --gen-only --config <any harness config.json>

# Linux-backend parser tests (any OS)
.venv/bin/python tests/test_linux_backend.py

# End-to-end pilot (about 5 min on a laptop); every run must print check_run=PASS
mkdir -p data
.venv/bin/python scripts/calibrate.py --data-dir data
.venv/bin/python scripts/device_ceiling.py --data-dir data --size 2GiB --runtime 15
.venv/bin/python run.py --matrix configs/pilot.json --dry-run
.venv/bin/python run.py --matrix configs/pilot.json
```

## Azure Lsv3 notes

- **The local NVMe is ephemeral.** Its contents are lost on deallocate, resize, host maintenance, and often on a plain stop. **Copy `results/` off the machine before deallocating**, e.g. `rsync -a results/ you@host:...` or `az storage blob upload-batch`. Check the copy before you stop the VM.
- **Stop billing by deallocating**, not by shutting down the OS. Run `az vm deallocate -g <rg> -n <vm>` or use the portal's Stop button, and confirm the status says "Stopped (deallocated)". An OS-level `shutdown` leaves the VM "Stopped" and still billed for compute.
- **Find and format the NVMe.** `lsblk -o NAME,MODEL,SIZE,TYPE,MOUNTPOINT` lists Lsv3 local disks as `nvme*n1` with model "Microsoft NVMe Direct Disk". Don't pick the OS or temp disk.

  ```bash
  sudo mkfs.ext4 -F -E nodiscard /dev/nvme0n1   # whole device, no partition: diskstats then has one line
  sudo mkdir -p /mnt/nvme && sudo mount -o noatime,nodiratime /dev/nvme0n1 /mnt/nvme
  sudo mkdir -p /mnt/nvme/bench && sudo chown "$USER" /mnt/nvme/bench
  findmnt --target /mnt/nvme/bench    # recorded in meta.json anyway
  ```

  Use one filesystem and one set of mount options for every run; ext4 with `noatime` is the default choice. XFS is fine too, but don't switch filesystems mid-matrix. Both journal metadata, and the journal's writes are counted at device level. Don't use `discard` as a mount option, because online TRIM adds device ops in the middle of runs. If you want TRIM, run `fstrim` between runs instead.
- **Disable swap**: `sudo swapoff -a`, then check that `cat /proc/swaps` is empty. Swapping would add unrelated device I/O and change latency.
- **CPU governor.** Azure guests often don't expose cpufreq. If `/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor` exists, set it to `performance` with `sudo cpupower frequency-set -g performance`. Either way it's recorded in meta.
- **Pinning.** `lscpu -e=CPU,CORE,SOCKET,NODE` shows SMT siblings as CPUs with the same CORE. Pin the harness and the monitor to **different physical cores**, never to two siblings of one core, and keep both off CPU 0, which handles most interrupts. Example on a 16-vCPU box: `--pin-harness 4-11 --pin-monitor 2`. The harness has one worker plus RocksDB background threads, so give it several cores.
- **Memory limit.** `--mem-limit 8G` runs the harness under `systemd-run --user --scope -p MemoryMax=8G -p MemorySwapMax=0`. cgroup v2 charges page cache to the cgroup, including LMDB's mmap'd file pages, so `dataset_bytes: "2xRAM"` means twice the limit. TODO(verify): check that the user manager delegates the memory controller with `cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers` (it must list `memory`). Also confirm the limit is in force during a pilot by checking `systemctl --user status` or `/proc/<pid>/cgroup`.
- **Passwordless cache drop** so `run.py` can drop caches non-interactively. Install a root-owned helper and allow only that one command:

  ```bash
  printf '#!/bin/sh\nsync\necho 3 > /proc/sys/vm/drop_caches\n' | sudo tee /usr/local/sbin/bench-drop-caches >/dev/null
  sudo chmod 755 /usr/local/sbin/bench-drop-caches
  echo "$USER ALL=(root) NOPASSWD: /usr/local/sbin/bench-drop-caches" | sudo tee /etc/sudoers.d/bench-dropcaches
  sudo visudo -cf /etc/sudoers.d/bench-dropcaches && sudo -n /usr/local/sbin/bench-drop-caches && echo OK
  ```

  `run.py` uses this helper when it exists. Otherwise it falls back to `sudo -n sh -c ...` and logs a failure if that doesn't work.
- Record the instance size (e.g. `Standard_L8s_v3`) by hand in your notes. `meta.json` captures CPU model, RAM, kernel and disk model, but not the Azure SKU name.

## Pre-run checklist (final runs)

- [ ] `bench --print-build-info` shows Release, `ndebug: true`, and the pinned versions.
- [ ] `tests/test_linux_backend.py` passes.
- [ ] Data dir is on the intended NVMe: `findmnt --target <data_dir>` shows `/dev/nvme...`, not the OS disk.
- [ ] Swap is off, the governor is set if available, and nothing else is running (`top` / `htop`; stop unattended-upgrades, snapd refreshes and the Azure agent's extension runs where possible).
- [ ] `scripts/calibrate.py --data-dir <data_dir>` prints **PASS**. On 4 KiB-logical NVMe this also confirms the 512-byte sector unit.
- [ ] `scripts/device_ceiling.py --data-dir <data_dir>` has been run, with test size larger than RAM, and printed no sharp-drop warning.
- [ ] Passwordless cache drop works (`sudo -n ...` as above).
- [ ] The memory limit is chosen and works (`--mem-limit`). The dry run shows the dataset as larger than usable RAM.
- [ ] `run.py --matrix configs/pilot.json` was run **on this machine**, and `analysis/check_run.py` passes on every pilot run folder.
- [ ] `run.py --matrix configs/final.json --mem-limit ... --pin-harness ... --pin-monitor ... --dry-run` has been run, and the time estimate fits the budget. The estimate is a lower bound. Cut tier 3 first with `--only '^t[12]-'`.
- [ ] A plan exists to copy `results/` off the machine **before** deallocating.
