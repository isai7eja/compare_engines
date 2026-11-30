"""Linux backend: /proc/diskstats (device level) and /proc/<pid>/io (process level).

Verified against the kernel's Documentation/admin-guide/iostats.rst (fields
1-17, cumulative, reset on boot/overflow) and proc_pid_io(5).

TODO(verify): /proc/diskstats "sectors" are documented only as "sectors". The
block layer counts in 512-byte units regardless of the device's logical block
size (SECTOR_SHIFT = 9), but the iostats page does not say so explicitly.
scripts/calibrate.py checks this empirically: a known write must move
sectors_written * 512 by the right amount.

The parsers are pure functions over text so tests/test_linux_backend.py can run
them on recorded fixtures on any OS.
"""
import os

SECTOR_BYTES = 512  # TODO(verify) on real hardware via calibrate.py

# Field order per iostats.rst. Kernels before 4.18 have 11 fields, before 5.5
# have 15; missing trailing fields are reported as empty.
DISKSTATS_FIELDS = [
    "reads_completed", "reads_merged", "sectors_read", "ms_reading",
    "writes_completed", "writes_merged", "sectors_written", "ms_writing",
    "ios_in_progress", "ms_doing_io", "weighted_ms_doing_io",
    "discards_completed", "discards_merged", "sectors_discarded", "ms_discarding",
    "flushes_completed", "ms_flushing",
]

PROC_IO_FIELDS = ["rchar", "wchar", "syscr", "syscw", "read_bytes", "write_bytes", "cancelled_write_bytes"]

MEMINFO_FIELDS = ["MemTotal", "MemAvailable", "Cached", "Dirty", "Writeback"]


def parse_diskstats(text):
    """Return {device_name: {field: int}} from /proc/diskstats text."""
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3 + 11:
            continue
        name = parts[2]
        vals = [int(v) for v in parts[3:]]
        out[name] = {f: (vals[i] if i < len(vals) else None) for i, f in enumerate(DISKSTATS_FIELDS)}
    return out


def parse_proc_io(text):
    """Return {field: int} from /proc/<pid>/io text."""
    out = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            k = k.strip()
            if k in PROC_IO_FIELDS:
                out[k] = int(v.strip())
    missing = [f for f in PROC_IO_FIELDS if f not in out]
    if missing:
        raise ValueError(f"/proc/<pid>/io missing fields {missing}")
    return out


def parse_meminfo(text):
    """Return selected /proc/meminfo values in BYTES (meminfo reports kB)."""
    out = {}
    for line in text.splitlines():
        k, _, rest = line.partition(":")
        if k in MEMINFO_FIELDS:
            num = rest.split()
            out[k] = int(num[0]) * (1024 if len(num) > 1 and num[1] == "kB" else 1)
    return out


def _read(path):
    with open(path) as f:
        return f.read()


def _sysfs(path, default=None):
    try:
        return _read(path).strip()
    except OSError:
        return default


class LinuxBackend:
    name = "linux"
    supports_pinning = True

    def resolve_devices(self, data_dir=None, device=None):
        """Device(s) backing data_dir: the partition, its whole disk, and for
        dm/md devices their slaves. Logged separately, never merged."""
        if device:
            names = [device]
        else:
            st = os.stat(data_dir)
            maj, mnr = os.major(st.st_dev), os.minor(st.st_dev)
            if maj == 0:
                raise SystemExit(
                    f"monitor: {data_dir} is on a virtual device (major 0; btrfs/overlay/tmpfs?). "
                    "Pass --device explicitly.")
            real = os.path.realpath(f"/sys/dev/block/{maj}:{mnr}")
            names = [os.path.basename(real)]
            if os.path.exists(os.path.join(real, "partition")):
                names.append(os.path.basename(os.path.dirname(real)))  # whole disk
            slaves = os.path.join(real, "slaves")
            if os.path.isdir(slaves):
                names += sorted(os.listdir(slaves))
        present = parse_diskstats(_read("/proc/diskstats"))
        for n in names:
            if n not in present:
                raise SystemExit(f"monitor: device {n} not found in /proc/diskstats")
        return names

    def device_columns(self):
        return list(DISKSTATS_FIELDS)

    def read_devices(self, devices):
        allstats = parse_diskstats(_read("/proc/diskstats"))
        return {d: allstats[d] for d in devices}

    def process_columns(self):
        return list(PROC_IO_FIELDS)

    def read_process(self, pid):
        try:
            return parse_proc_io(_read(f"/proc/{pid}/io"))
        except (FileNotFoundError, ProcessLookupError):
            return None
        except PermissionError as e:
            # proc_pid_io(5): governed by ptrace PTRACE_MODE_READ_FSCREDS.
            raise SystemExit(f"monitor: cannot read /proc/{pid}/io ({e}); run as the same user or root")

    def system_extra_columns(self):
        return ["meminfo_" + f + "_bytes" for f in MEMINFO_FIELDS]

    def read_system_extra(self):
        m = parse_meminfo(_read("/proc/meminfo"))
        return {"meminfo_" + f + "_bytes": m.get(f) for f in MEMINFO_FIELDS}

    def describe(self, devices):
        info = {
            "backend": "linux",
            "device_counter_source": "/proc/diskstats",
            "process_counter_source": "/proc/<pid>/io",
            "sector_bytes_assumed": SECTOR_BYTES,
            "sector_bytes_verified": False,  # TODO(verify): set by calibrate.py result
            "devices": {},
            "limits": [
                "Device counters include ALL I/O to the device (other processes, filesystem journal, metadata).",
                "Partition lines do not track flush requests (fields 16-17).",
                "/proc/<pid>/io write_bytes counts bytes sent to the storage layer attributed to the process; "
                "writeback by kernel threads of pages the process dirtied is still attributed to it, "
                "but truncated/deleted dirty data appears in cancelled_write_bytes.",
                "SSD-internal (FTL/GC) write amplification is invisible here.",
            ],
        }
        for d in devices:
            base = f"/sys/class/block/{d}"
            disk = d
            if os.path.exists(os.path.join(base, "partition")):
                disk = os.path.basename(os.path.dirname(os.path.realpath(base)))
            q = f"/sys/block/{disk}/queue"
            info["devices"][d] = {
                "whole_disk": disk,
                "is_partition": disk != d,
                "logical_block_size": _sysfs(f"{q}/logical_block_size"),
                "physical_block_size": _sysfs(f"{q}/physical_block_size"),
                "rotational": _sysfs(f"{q}/rotational"),
                "scheduler": _sysfs(f"{q}/scheduler"),
                "write_cache": _sysfs(f"{q}/write_cache"),
                "model": _sysfs(f"/sys/block/{disk}/device/model"),
            }
        return info
