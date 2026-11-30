#!/usr/bin/env python3
"""Linux backend parser tests on RECORDED kernel output (runs on any OS).

Fixtures in tests/fixtures/ were captured on Linux 6.8.0 (Colima VM, virtio
disk vdb, ext4 Docker volume) around a 256 MiB write + fsync:
    diskstats_{before,after}.txt   /proc/diskstats
    proc_self_io_{before,after}.txt /proc/self/io of the writing process

Status: parsers tested on real kernel output; device resolution and the live
read path were exercised once inside that VM. NOT yet tested on the target
hardware (Azure Lsv3 NVMe, 4 KiB logical blocks) -- the 512-byte sector
assumption is only confirmed on a 512-byte-logical-block device so far.

    python tests/test_linux_backend.py
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "monitor"))
from backends.linux import DISKSTATS_FIELDS, SECTOR_BYTES, parse_diskstats, parse_meminfo, parse_proc_io  # noqa: E402

FX = os.path.join(HERE, "fixtures")
KNOWN = 256 << 20  # bytes written + fsync'd between the before/after captures


def fx(name):
    with open(os.path.join(FX, name)) as f:
        return f.read()


class DiskstatsTest(unittest.TestCase):
    def setUp(self):
        self.before = parse_diskstats(fx("diskstats_before.txt"))
        self.after = parse_diskstats(fx("diskstats_after.txt"))

    def test_all_17_fields_on_modern_kernel(self):
        row = self.after["vdb"]
        self.assertEqual(list(row.keys()), DISKSTATS_FIELDS)
        self.assertTrue(all(v is not None for v in row.values()), "6.8 kernel must expose all 17 fields")

    def test_known_write_moves_partition_and_disk(self):
        for dev in ("vdb1", "vdb"):
            d = (self.after[dev]["sectors_written"] - self.before[dev]["sectors_written"]) * SECTOR_BYTES
            ratio = d / KNOWN
            self.assertGreaterEqual(ratio, 0.99, dev)
            self.assertLessEqual(ratio, 1.05, dev)  # + ext4 journal/metadata

    def test_partition_does_not_track_flushes(self):
        # iostats.rst: fields 16-17 "Not tracked for partitions."
        self.assertEqual(self.after["vdb1"]["flushes_completed"], 0)
        self.assertGreater(self.after["vdb"]["flushes_completed"], 0)

    def test_counters_monotonic_between_captures(self):
        for dev in self.after:
            if dev not in self.before:
                continue
            for f in DISKSTATS_FIELDS:
                if f == "ios_in_progress" or self.after[dev][f] is None:
                    continue
                self.assertGreaterEqual(self.after[dev][f], self.before[dev][f], f"{dev}.{f}")

    def test_old_kernel_short_lines(self):
        # 11-field line (pre-4.18): trailing fields reported as None, not crash.
        row = parse_diskstats("   8       0 sda 1 2 3 4 5 6 7 8 9 10 11\n")["sda"]
        self.assertEqual(row["weighted_ms_doing_io"], 11)
        self.assertIsNone(row["discards_completed"])
        self.assertIsNone(row["flushes_completed"])


class ProcIoTest(unittest.TestCase):
    def test_known_write(self):
        b, a = parse_proc_io(fx("proc_self_io_before.txt")), parse_proc_io(fx("proc_self_io_after.txt"))
        self.assertEqual(a["write_bytes"] - b["write_bytes"], KNOWN)
        self.assertGreaterEqual(a["wchar"] - b["wchar"], KNOWN)

    def test_missing_field_raises(self):
        with self.assertRaises(ValueError):
            parse_proc_io("rchar: 1\nwchar: 2\n")


class MeminfoTest(unittest.TestCase):
    def test_kb_to_bytes(self):
        m = parse_meminfo("MemTotal:       16384 kB\nDirty:              8 kB\n")
        self.assertEqual(m["MemTotal"], 16384 * 1024)
        self.assertEqual(m["Dirty"], 8 * 1024)


if __name__ == "__main__":
    unittest.main(verbosity=2)
