"""Shared helpers for scripts/ and run.py (stdlib + psutil only)."""
import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time

_UNITS = {"": 1, "b": 1, "k": 1000, "kb": 1000, "m": 1000**2, "mb": 1000**2, "g": 1000**3, "gb": 1000**3,
          "kib": 1024, "mib": 1024**2, "gib": 1024**3, "tib": 1024**4}


def parse_size(s):
    if isinstance(s, (int, float)):
        return int(s)
    m = re.fullmatch(r"\s*([0-9.]+)\s*([a-zA-Z]*)\s*", s)
    if not m or m.group(2).lower() not in _UNITS:
        raise ValueError(f"bad size {s!r}")
    return int(float(m.group(1)) * _UNITS[m.group(2).lower()])


def now_ms():
    return time.time_ns() // 1_000_000


def full_sync(fd):
    """Durable flush. macOS fsync() does not flush the drive cache; F_FULLFSYNC
    does (see fcntl(2)). Both engines use F_FULLFSYNC on macOS, so match it."""
    if sys.platform == "darwin":
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    else:
        os.fsync(fd)


def run(cmd, check=False, **kw):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, check=check, **kw)
        return p.stdout.strip()
    except (OSError, subprocess.CalledProcessError) as e:
        return f"<unavailable: {e}>"


def platform_info():
    """OS, kernel, CPU, RAM and disk facts for meta.json."""
    import psutil

    info = {
        "system": platform.system(),
        "release": platform.release(),
        "version": platform.version(),
        "machine": platform.machine(),
        "python": sys.version.split()[0],
        "hostname_sha256_8": hashlib.sha256(platform.node().encode()).hexdigest()[:8],  # same machine? without its name
        "cpu_logical": psutil.cpu_count(),
        "cpu_physical": psutil.cpu_count(logical=False),
        "ram_total_bytes": psutil.virtual_memory().total,
    }
    if sys.platform == "darwin":
        info["cpu_model"] = run(["sysctl", "-n", "machdep.cpu.brand_string"])
        info["os_version"] = run(["sw_vers", "-productVersion"])
        info["os_build"] = run(["sw_vers", "-buildVersion"])
    else:
        try:
            with open("/proc/cpuinfo") as f:
                m = re.search(r"model name\s*:\s*(.*)", f.read())
                info["cpu_model"] = m.group(1) if m else None
        except OSError:
            info["cpu_model"] = None
        info["lscpu"] = run(["lscpu"])
        info["os_release"] = run(["cat", "/etc/os-release"])
        info["governor"] = run(["cat", "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"])
        info["swaps"] = run(["cat", "/proc/swaps"])
        info["transparent_hugepage"] = run(["cat", "/sys/kernel/mm/transparent_hugepage/enabled"])
    return info


def fs_info(path):
    """Filesystem type, mount options and backing device for `path`."""
    path = os.path.abspath(path)
    out = {"path": path}
    if sys.platform == "darwin":
        df = run(["df", path]).splitlines()[-1].split()
        out["device"], out["mount_point"] = df[0], df[-1]
        out["mount_line"] = next((l for l in run(["mount"]).splitlines() if f" on {df[-1]} " in l), None)
        out["diskutil"] = run(["diskutil", "info", df[-1]])
    else:
        out["findmnt"] = run(["findmnt", "-n", "-o", "SOURCE,FSTYPE,OPTIONS", "--target", path])
        out["lsblk"] = run(["lsblk", "-o", "NAME,MODEL,SIZE,ROTA,TYPE,MOUNTPOINT,FSTYPE"])
    du = shutil.disk_usage(path)
    out["disk_total_bytes"], out["disk_free_bytes"] = du.total, du.free
    return out


def git_hash(root):
    h = run(["git", "-C", root, "rev-parse", "HEAD"])
    dirty = run(["git", "-C", root, "status", "--porcelain"])
    if h.startswith("<unavailable") or not h:
        return {"hash": None, "note": "not a git repository"}
    return {"hash": h, "dirty": bool(dirty) and not dirty.startswith("<unavailable")}


def load_json(path):
    with open(path) as f:
        return json.load(f)
