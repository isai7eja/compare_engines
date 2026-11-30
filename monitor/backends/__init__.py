"""Platform backends for the monitor.

Each backend exposes the same interface; monitor.py never branches on platform.

    resolve_devices(data_dir, device) -> list[str]      device names to sample
    device_columns() -> list[str]                       raw counter names
    read_devices(devices) -> dict[str, dict[str, int]]  raw cumulative counters
    process_columns() -> list[str]
    read_process(pid) -> dict[str, int] | None          None once the pid is gone
    system_extra_columns() -> list[str]
    read_system_extra() -> dict[str, int]
    describe(devices) -> dict                           metadata + known limits
    supports_pinning: bool

All values are RAW and CUMULATIVE where the OS exposes them that way; no rates.
"""
import sys


def get_backend():
    if sys.platform.startswith("linux"):
        from . import linux

        return linux.LinuxBackend()
    if sys.platform == "darwin":
        from . import macos

        return macos.MacBackend()
    raise SystemExit(f"monitor: unsupported platform {sys.platform}")
