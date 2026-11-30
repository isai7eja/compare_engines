"""macOS backend: IOBlockStorageDriver statistics (device level, via ioreg) and
proc_pid_rusage(RUSAGE_INFO_V4) (process level, via ctypes).

Verified on macOS 27.2 / Apple M4:
  * psutil 7.2 has no Process.io_counters() on macOS, hence ctypes.
  * struct rusage_info_v4 layout copied from the SDK's <sys/resource.h>.
  * `ioreg -a -l -r -c IOBlockStorageDriver -d 2` returns a plist whose
    "Statistics" dict holds cumulative "Bytes (Write)" etc. and whose child
    IOMedia carries "BSD Name" (e.g. disk0). ~25 ms per call.

We use ioreg instead of iostat: ioreg gives exact cumulative bytes since boot,
while `iostat -I` reports MB with 0.01 MB resolution and the interval form's
first sample is an average since boot.

Limits (documented in README):
  * The APFS data volume shares its physical disk with the whole OS (swap,
    Spotlight, logs, Time Machine snapshots). Device counters are noisy.
  * TODO(verify): exact attribution rules of ri_diskio_byteswritten for
    writeback of dirty pages (buffered writes flushed later). calibrate.py
    measures how well it tracks a known fsync'd write.
  * TODO(verify): units of ri_user_time / ri_system_time (mach absolute time
    vs ns). We do not use them; CPU comes from psutil.
"""
import ctypes
import ctypes.util
import plistlib
import subprocess

RUSAGE_INFO_V4 = 4

_V4_FIELDS = [
    "ri_user_time", "ri_system_time", "ri_pkg_idle_wkups", "ri_interrupt_wkups", "ri_pageins",
    "ri_wired_size", "ri_resident_size", "ri_phys_footprint", "ri_proc_start_abstime",
    "ri_proc_exit_abstime", "ri_child_user_time", "ri_child_system_time", "ri_child_pkg_idle_wkups",
    "ri_child_interrupt_wkups", "ri_child_pageins", "ri_child_elapsed_abstime", "ri_diskio_bytesread",
    "ri_diskio_byteswritten", "ri_cpu_time_qos_default", "ri_cpu_time_qos_maintenance",
    "ri_cpu_time_qos_background", "ri_cpu_time_qos_utility", "ri_cpu_time_qos_legacy",
    "ri_cpu_time_qos_user_initiated", "ri_cpu_time_qos_user_interactive", "ri_billed_system_time",
    "ri_serviced_system_time", "ri_logical_writes", "ri_lifetime_max_phys_footprint", "ri_instructions",
    "ri_cycles", "ri_billed_energy", "ri_serviced_energy", "ri_interval_max_phys_footprint",
    "ri_runnable_time",
]


class RUsageInfoV4(ctypes.Structure):
    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [(f, ctypes.c_uint64) for f in _V4_FIELDS]


# Process columns we log (raw cumulative except phys_footprint, a gauge).
PROC_FIELDS = ["ri_diskio_bytesread", "ri_diskio_byteswritten", "ri_logical_writes", "ri_pageins",
               "ri_phys_footprint"]

IOREG_STATS = {
    "Bytes (Read)": "bytes_read", "Bytes (Write)": "bytes_written",
    "Operations (Read)": "ops_read", "Operations (Write)": "ops_written",
    "Total Time (Read)": "total_time_read_ns", "Total Time (Write)": "total_time_write_ns",
    "Latency Time (Read)": "latency_time_read_ns", "Latency Time (Write)": "latency_time_write_ns",
    "Errors (Read)": "errors_read", "Errors (Write)": "errors_written",
    "Retries (Read)": "retries_read", "Retries (Write)": "retries_written",
}


def _ioreg_drivers():
    raw = subprocess.run(["ioreg", "-a", "-l", "-r", "-c", "IOBlockStorageDriver", "-d", "2", "-w0"],
                         capture_output=True, check=True).stdout
    return plistlib.loads(raw)


def _diskutil(target):
    p = subprocess.run(["diskutil", "info", "-plist", target], capture_output=True)
    return plistlib.loads(p.stdout) if p.returncode == 0 and p.stdout else {}


def _mount_point(path):
    out = subprocess.run(["df", path], capture_output=True, text=True, check=True).stdout.splitlines()
    return out[-1].split()[-1], out[-1].split()[0]


class MacBackend:
    name = "macos"
    supports_pinning = False

    def __init__(self):
        lib = ctypes.util.find_library("proc") or "/usr/lib/libSystem.B.dylib"
        self._libproc = ctypes.CDLL(lib, use_errno=True)
        self._libproc.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        self._libproc.proc_pid_rusage.restype = ctypes.c_int

    def resolve_devices(self, data_dir=None, device=None):
        if device:
            return [device]
        mnt, _ = _mount_point(data_dir)
        info = _diskutil(mnt)
        stores = [s.get("APFSPhysicalStore") for s in info.get("APFSPhysicalStores") or []]
        part = stores[0] if stores else info.get("DeviceIdentifier")
        if not part:
            raise SystemExit(f"monitor: cannot resolve the physical disk for {data_dir}; pass --device diskN")
        whole = _diskutil(part).get("ParentWholeDisk", part)
        known = self._driver_map()
        if whole not in known:
            raise SystemExit(f"monitor: {whole} has no IOBlockStorageDriver statistics; pass --device")
        return [whole]

    def _driver_map(self):
        out = {}
        for drv in _ioreg_drivers():
            for media in drv.get("IORegistryEntryChildren", []):
                if media.get("BSD Name"):
                    out[media["BSD Name"]] = drv.get("Statistics", {})
        return out

    def device_columns(self):
        return list(IOREG_STATS.values())

    def read_devices(self, devices):
        m = self._driver_map()
        return {d: {v: m[d].get(k) for k, v in IOREG_STATS.items()} for d in devices}

    def process_columns(self):
        return list(PROC_FIELDS)

    def read_process(self, pid):
        buf = RUsageInfoV4()
        if self._libproc.proc_pid_rusage(pid, RUSAGE_INFO_V4, ctypes.byref(buf)) != 0:
            return None  # ESRCH once the process has exited
        return {f: getattr(buf, f) for f in PROC_FIELDS}

    def system_extra_columns(self):
        return []

    def read_system_extra(self):
        return {}

    def describe(self, devices):
        info = {
            "backend": "macos",
            "device_counter_source": "ioreg IOBlockStorageDriver Statistics (cumulative since boot)",
            "process_counter_source": "proc_pid_rusage(RUSAGE_INFO_V4): ri_diskio_bytes*",
            "devices": {},
            "limits": [
                "Physical disk is shared with the whole OS; device counters include all system I/O.",
                "APFS copy-on-write metadata and snapshots add writes not caused by the engine.",
                "ri_diskio_byteswritten attribution for deferred writeback is not documented (TODO(verify)).",
                "No per-process pinning on macOS (taskset unavailable).",
                "SSD-internal (FTL/GC) write amplification is invisible here.",
            ],
        }
        for d in devices:
            du = _diskutil(d)
            info["devices"][d] = {k: du.get(k) for k in ["MediaName", "SolidState", "BusProtocol",
                                                           "DeviceBlockSize", "TotalSize"]}
        return info
