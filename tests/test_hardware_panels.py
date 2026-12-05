"""Unit tests for hardware-panels.py."""

import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

try:
    import gi

    gi.require_version("Pango", "1.0")
    from gi.repository import Pango
except (ImportError, ValueError):
    Pango = None


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "hardware-panels.py"
SPEC = importlib.util.spec_from_file_location("hardware_panels", SCRIPT_PATH)
hp = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hp)


def parse_pango(markup):
    """Validate Pango markup and return its stripped plain text."""
    if Pango is not None:
        ok, _attrs, text, _accel = Pango.parse_markup(markup, -1, "\x00")
        assert ok, "Pango.parse_markup returned False"
        return text
    root = ET.fromstring(markup)
    return "".join(root.itertext())


def make_loads(thread_count, total=25.0):
    """Build synthetic CPU load data for a given logical thread count."""
    loads = {"cpu": total}
    for index in range(thread_count):
        loads[f"cpu{index}"] = float((index * 17) % 101)
    return loads


class CpuTests(unittest.TestCase):
    def test_read_counters_excludes_guest_and_parses_threads(self):
        # Fields: user nice system idle iowait irq softirq steal guest guest_nice
        sample = (
            "cpu  100 20 30 400 50 5 10 5 80 10\n"
            "cpu0 60 10 20 200 20 2 5 3 40 5\n"
            "cpu1 40 10 10 200 30 3 5 2 40 5\n"
            "intr 12345\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            stat_file = Path(tmp) / "stat"
            stat_file.write_text(sample)
            counters = hp.read_cpu_counters(stat_file)

        # Total sums only first 8 columns (excludes guest=80 and guest_nice=10).
        self.assertEqual(counters["cpu"], (620, 450))
        self.assertEqual(counters["cpu0"], (320, 220))
        self.assertEqual(counters["cpu1"], (300, 230))
        self.assertEqual(set(counters), {"cpu", "cpu0", "cpu1"})

    def test_read_counters_handles_minimal_four_field_stat(self):
        sample = "cpu 100 0 50 350\ncpu0 100 0 50 350\n"
        with tempfile.TemporaryDirectory() as tmp:
            stat_file = Path(tmp) / "stat"
            stat_file.write_text(sample)
            counters = hp.read_cpu_counters(stat_file)
        self.assertEqual(counters["cpu"], (500, 350))

    def test_read_counters_missing_aggregate_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            stat_file = Path(tmp) / "stat"
            stat_file.write_text("intr 999\n")
            with self.assertRaises(ValueError):
                hp.read_cpu_counters(stat_file)

    def test_cpu_usage_idle_busy_guest_resets_and_new_threads(self):
        # Guest ticks are already part of user/nice so read_cpu_counters ignores them.
        previous = {
            "cpu": (1000, 700),
            "cpu0": (500, 500),  # 0% busy next
            "cpu1": (500, 200),  # 100% busy next
            "cpu2": (500, 250),  # counter reset (total drops)
            "cpu3": (500, 250),  # counter stall (total unchanged)
            "cpu4": (500, 250),  # idle counter regression
            "cpu5": (500, 250),  # idle delta exceeds total delta -> clamp to 0
        }
        current = {
            "cpu": (1100, 750),  # 50 busy / 100 total = 50%
            "cpu0": (600, 600),  # 0%
            "cpu1": (600, 200),  # 100%
            "cpu2": (400, 200),  # reset -> None
            "cpu3": (500, 250),  # stall -> None
            "cpu4": (600, 240),  # idle decreased -> None
            "cpu5": (510, 270),  # elapsed=10, idle_delta=20 -> clamped 0.0
            "cpu6": (100, 50),  # newly online thread -> None
        }
        loads = hp.cpu_usage(previous, current)
        self.assertAlmostEqual(loads["cpu"], 50.0)
        self.assertAlmostEqual(loads["cpu0"], 0.0)
        self.assertAlmostEqual(loads["cpu1"], 100.0)
        self.assertIsNone(loads["cpu2"])
        self.assertIsNone(loads["cpu3"])
        self.assertIsNone(loads["cpu4"])
        self.assertAlmostEqual(loads["cpu5"], 0.0)
        self.assertIsNone(loads["cpu6"])

    def test_read_cpu_info_strips_core_suffix_and_averages_mhz(self):
        cpuinfo = (
            "processor\t: 0\n"
            "model name\t: Example Ryzen 9 9950X 16-Core Processor\n"
            "cpu MHz\t\t: 3000.000\n"
            "\n"
            "processor\t: 1\n"
            "model name\t: Example Ryzen 9 9950X 16-Core Processor\n"
            "cpu MHz\t\t: 5000.000\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cpuinfo"
            path.write_text(cpuinfo)
            model, ghz = hp.read_cpu_info(cpuinfo_path=path, cpufreq_root=None)
        self.assertEqual(model, "Example Ryzen 9 9950X")
        self.assertAlmostEqual(ghz, 4.0)

    def test_read_cpu_info_falls_back_to_model_and_cpufreq(self):
        cpuinfo = "Hardware\t: Example SoC\nModel\t\t: ARM Cortex Board\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            info_path = root / "cpuinfo"
            info_path.write_text(cpuinfo)
            for idx, khz in ((0, "1800000"), (1, "2200000")):
                freq = root / f"cpu{idx}" / "cpufreq" / "scaling_cur_freq"
                freq.parent.mkdir(parents=True)
                freq.write_text(khz + "\n")
            model, ghz = hp.read_cpu_info(cpuinfo_path=info_path, cpufreq_root=root)
        self.assertEqual(model, "ARM Cortex Board")
        self.assertAlmostEqual(ghz, 2.0)

    def test_read_cpu_info_missing_files_returns_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing"
            model, ghz = hp.read_cpu_info(cpuinfo_path=missing, cpufreq_root=missing)
        self.assertEqual(model, "CPU")
        self.assertIsNone(ghz)

    def test_temperature_discovery_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            hwmon = Path(tmp) / "hwmon"
            thermal = Path(tmp) / "thermal"

            # Priority 1: labeled k10temp Tctl / coretemp Package id
            h0 = hwmon / "hwmon0"
            h0.mkdir(parents=True)
            (h0 / "name").write_text("k10temp\n")
            (h0 / "temp1_label").write_text("Tctl\n")
            (h0 / "temp1_input").write_text("68500\n")
            (h0 / "temp2_label").write_text("Tccd1\n")
            (h0 / "temp2_input").write_text("55000\n")

            paths = hp.temperature_paths(hwmon_root=hwmon, thermal_root=thermal)
            self.assertEqual(paths, [h0 / "temp1_input"])
            self.assertAlmostEqual(hp.read_temperature(paths), 68.5)

        # Priority 2: unlabeled hwmon fallback (e.g. cpu_thermal)
        with tempfile.TemporaryDirectory() as tmp:
            hwmon = Path(tmp) / "hwmon"
            h0 = hwmon / "hwmon0"
            h0.mkdir(parents=True)
            (h0 / "name").write_text("cpu_thermal\n")
            (h0 / "temp1_input").write_text("49200\n")
            paths = hp.temperature_paths(hwmon_root=hwmon, thermal_root=Path(tmp) / "none")
            self.assertEqual(paths, [h0 / "temp1_input"])
            self.assertAlmostEqual(hp.read_temperature(paths), 49.2)

        # Priority 3: thermal_zone fallback + out-of-range filtering
        with tempfile.TemporaryDirectory() as tmp:
            thermal = Path(tmp) / "thermal"
            z0 = thermal / "thermal_zone0"
            z1 = thermal / "thermal_zone1"
            z0.mkdir(parents=True)
            z1.mkdir(parents=True)
            (z0 / "type").write_text("x86_pkg_temp\n")
            (z0 / "temp").write_text("72000\n")
            (z1 / "type").write_text("x86_pkg_temp\n")
            (z1 / "temp").write_text("250000\n")  # invalid (>= 150C), ignored
            paths = hp.temperature_paths(hwmon_root=Path(tmp) / "none", thermal_root=thermal)
            self.assertEqual(len(paths), 2)
            self.assertAlmostEqual(hp.read_temperature(paths), 72.0)

        # Missing sensors -> None
        self.assertIsNone(hp.read_temperature([]))

    def test_cpu_payload_varying_thread_counts_and_pango_markup(self):
        now = 100.0
        history = [(now - 2, 10.0), (now - 1, 20.0), (now, 30.0)]
        expected_cols = {1: 1, 4: 4, 7: 4, 32: 4, 64: 4, 128: 8}

        for count, cols in expected_cols.items():
            with self.subTest(threads=count):
                self.assertEqual(hp.thread_columns(count), cols)
                loads = make_loads(count, total=30.0)
                record = hp.cpu_payload(
                    loads, history, now, "Example CPU", 3.65, 64.0
                )
                self.assertEqual(record["text"], "30%")
                self.assertEqual(record["percentage"], 30)
                self.assertEqual(record["class"], "normal")
                plain = parse_pango(record["tooltip"])
                self.assertIn("THREAD LOAD", plain)
                if count == 1:
                    self.assertIn("1 thread", plain)
                    self.assertNotIn("1 threads", plain)
                else:
                    self.assertIn(f"{count} threads", plain)
                if count <= 64:
                    self.assertIn(f"{count - 1:02d}", plain)
                else:
                    self.assertIn("000", plain)
                    self.assertIn(f"{count - 1:03d}", plain)
                grid_lines = plain.split("THREAD LOAD\n", 1)[1].splitlines()
                expected_rows = (count + cols - 1) // cols
                self.assertEqual(len(grid_lines), expected_rows)

    def test_cpu_payload_zero_threads_and_custom_columns(self):
        now = 100.0
        record_zero = hp.cpu_payload({"cpu": 12.0}, [(now, 12.0)], now, "CPU", None, None)
        plain_zero = parse_pango(record_zero["tooltip"])
        self.assertNotIn("THREAD LOAD", plain_zero)
        self.assertNotIn("°C", plain_zero)
        self.assertNotIn("GHz", plain_zero)

        loads = make_loads(12, total=95.0)
        record_cols = hp.cpu_payload(loads, [(now, 95.0)], now, "CPU", None, None, columns=6)
        self.assertEqual(record_cols["class"], "critical")
        plain_cols = parse_pango(record_cols["tooltip"])
        grid_lines = plain_cols.split("THREAD LOAD\n", 1)[1].splitlines()
        self.assertEqual(len(grid_lines), 2)

    def test_cpu_payload_threshold_classes(self):
        now = 50.0
        for value, expected_class, expected_text in (
            (None, "unavailable", "--%"),
            (0.0, "normal", "0%"),
            (69.9, "normal", "70%"),
            (70.0, "busy", "70%"),
            (89.9, "busy", "90%"),
            (90.0, "critical", "90%"),
        ):
            record = hp.cpu_payload({"cpu": value}, [], now, "CPU", None, None)
            self.assertEqual(record["class"], expected_class)
            self.assertEqual(record["text"], expected_text)
            parse_pango(record["tooltip"])


class MemoryTests(unittest.TestCase):
    def test_read_memory_used_available_cache_and_swap(self):
        meminfo = (
            "MemTotal:       16777216 kB\n"
            "MemFree:         2097152 kB\n"
            "MemAvailable:   12582912 kB\n"
            "Buffers:          524288 kB\n"
            "Cached:          8388608 kB\n"
            "SwapTotal:       8388608 kB\n"
            "SwapFree:        6291456 kB\n"
            "Shmem:           1048576 kB\n"
            "SReclaimable:    1048576 kB\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "meminfo"
            path.write_text(meminfo)
            mem = hp.read_memory(path)

        gib = 1024**3
        self.assertEqual(mem["total"], 16 * gib)
        self.assertEqual(mem["available"], 12 * gib)
        self.assertEqual(mem["used"], 4 * gib)
        # Cache = Cached(8) + Buffers(0.5) + SReclaimable(1) - Shmem(1) = 8.5 GiB
        self.assertEqual(mem["cache"], int(8.5 * gib))
        self.assertEqual(mem["swap_total"], 8 * gib)
        self.assertEqual(mem["swap_used"], 2 * gib)
        self.assertAlmostEqual(mem["percent"], 25.0)

        record = hp.memory_payload(mem, [(100.0, 25.0)], 100.0)
        self.assertEqual(record["text"], "25%")
        self.assertEqual(record["class"], "normal")
        plain = parse_pango(record["tooltip"])
        self.assertIn("MEMORY", plain)
        self.assertIn("RAM DETAILS", plain)
        self.assertIn("Available RAM includes reusable cache.", plain)
        self.assertIn("SWAP", plain)
        self.assertIn("8.0 GiB total", plain)
        self.assertIn("6.0 GiB available", plain)

    def test_read_memory_no_swap_and_clamping(self):
        meminfo = (
            "MemTotal:       4194304 kB\n"
            "MemAvailable:   5000000 kB\n"
            "Buffers:              0 kB\n"
            "Cached:          100000 kB\n"
            "Shmem:           500000 kB\n"
            "SwapTotal:            0 kB\n"
            "SwapFree:             0 kB\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "meminfo"
            path.write_text(meminfo)
            mem = hp.read_memory(path)

        self.assertEqual(mem["used"], 0)
        self.assertEqual(mem["available"], mem["total"])
        self.assertEqual(mem["cache"], 0)
        self.assertEqual(mem["swap_total"], 0)

        record = hp.memory_payload(mem, [(100.0, 0.0)], 100.0)
        plain = parse_pango(record["tooltip"])
        self.assertIn("Swap is disabled.", plain)

    def test_read_memory_zero_total_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "meminfo"
            path.write_text("MemTotal: 0 kB\nMemAvailable: 0 kB\n")
            with self.assertRaises(ValueError):
                hp.read_memory(path)

    def test_memory_payload_thresholds(self):
        gib = 1024**3
        for pct, expected_class in ((40.0, "normal"), (75.0, "busy"), (92.0, "critical")):
            used = int(10 * gib * pct / 100.0)
            mem = {
                "total": 10 * gib,
                "used": used,
                "available": 10 * gib - used,
                "cache": gib,
                "swap_total": 0,
                "swap_used": 0,
                "percent": pct,
            }
            record = hp.memory_payload(mem, [(10.0, pct)], 10.0)
            self.assertEqual(record["class"], expected_class)
            parse_pango(record["tooltip"])


class DiskTests(unittest.TestCase):
    def test_disk_capacity_reserved_zero_avail_and_inodes(self):
        # 100 blocks * 4096 = 409600 total; 20 free, 15 avail -> 80 used, 5 reserved
        stats = SimpleNamespace(
            f_blocks=100,
            f_frsize=4096,
            f_bfree=20,
            f_bavail=15,
            f_files=1000,
            f_ffree=750,
        )
        cap = hp.disk_capacity(stats)
        self.assertEqual(cap["total"], 409600)
        self.assertEqual(cap["used"], 80 * 4096)
        self.assertEqual(cap["available"], 15 * 4096)
        self.assertEqual(cap["reserved"], 5 * 4096)
        self.assertAlmostEqual(cap["percent"], 80.0)
        self.assertAlmostEqual(cap["inode_percent"], 25.0)

        # Zero available space with reserved blocks and zero total inodes (e.g. FAT/overlay)
        zero_avail = SimpleNamespace(
            f_blocks=100,
            f_frsize=4096,
            f_bfree=5,
            f_bavail=0,
            f_files=0,
            f_ffree=0,
        )
        cap2 = hp.disk_capacity(zero_avail)
        self.assertEqual(cap2["used"], 95 * 4096)
        self.assertEqual(cap2["available"], 0)
        self.assertEqual(cap2["reserved"], 5 * 4096)
        self.assertIsNone(cap2["inode_percent"])

        # Zero total blocks raises
        bad = SimpleNamespace(
            f_blocks=0, f_frsize=4096, f_bfree=0, f_bavail=0, f_files=0, f_ffree=0
        )
        with self.assertRaises(ValueError):
            hp.disk_capacity(bad)

    def test_mount_unescape(self):
        self.assertEqual(hp.mount_unescape(r"/mnt/my\040drive\011a\134b"), "/mnt/my drive\ta\\b")

    def test_disk_device_selects_longest_mount_and_reads_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target"
            target.mkdir()
            dev = os.stat(target).st_dev
            dev_num = f"{os.major(dev)}:{os.minor(dev)}"

            # Fake sysfs block partition pointing to parent device with model
            parent_dev = root / "sys_devices" / "nvme0n1"
            (parent_dev / "device").mkdir(parents=True)
            (parent_dev / "device" / "model").write_text("NVMe Test Drive 2TB\n")
            part_dir = parent_dev / "nvme0n1p2"
            part_dir.mkdir()
            (part_dir / "partition").write_text("2\n")
            (part_dir / "stat").write_text("0 0 2048 0 0 0 4096 0 0 0 0\n")

            sys_block = root / "sys_block"
            sys_block.mkdir()
            (sys_block / dev_num).symlink_to(part_dir)

            mountinfo = root / "mountinfo"
            mountinfo.write_text(
                f"20 1 {dev_num} / / rw - ext4 /dev/nvme0n1p1 rw\n"
                f"21 20 {dev_num} / {target} rw - ext4 /dev/nvme0n1p2 rw\n"
                f"22 20 999:99 / {target} rw - xfs /dev/sda1 rw\n"
            )

            info = hp.disk_device(
                str(target), mountinfo_path=mountinfo, sys_block_root=sys_block
            )

        self.assertEqual(info["mount"], str(target))
        self.assertEqual(info["filesystem"], "ext4")
        self.assertEqual(info["name"], "nvme0n1p2")
        self.assertEqual(info["model"], "NVMe Test Drive 2TB")
        self.assertEqual(info["stat"], part_dir / "stat")

    def test_read_io_and_io_rates_resets_and_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            stat_path = Path(tmp) / "stat"
            # fields[2] = sectors read, fields[6] = sectors written (512B units)
            stat_path.write_text("10 0 2048 5 20 0 4096 8 0 1 2\n")
            self.assertEqual(hp.read_io(stat_path), (2048 * 512, 4096 * 512))

            short_path = Path(tmp) / "short"
            short_path.write_text("1 2 3\n")
            self.assertIsNone(hp.read_io(short_path))

            self.assertIsNone(hp.read_io(Path(tmp) / "missing"))

        # Normal rate over 2 seconds
        rates = hp.io_rates((1024, 2048), (5120, 10240), elapsed=2.0)
        self.assertEqual(rates, (2048.0, 4096.0))

        # Counter reset (read decreased or write decreased)
        self.assertIsNone(hp.io_rates((5000, 2000), (1000, 3000), elapsed=1.0))
        self.assertIsNone(hp.io_rates((1000, 5000), (2000, 3000), elapsed=1.0))

        # Bad elapsed: zero, negative, or suspend gap > max_elapsed
        self.assertIsNone(hp.io_rates((0, 0), (100, 100), elapsed=0.0))
        self.assertIsNone(hp.io_rates((0, 0), (100, 100), elapsed=-1.0))
        self.assertIsNone(hp.io_rates((0, 0), (100, 100), elapsed=3.5))
        self.assertEqual(
            hp.io_rates((0, 0), (500, 1000), elapsed=5.0, max_elapsed=15.0),
            (100.0, 200.0),
        )
        self.assertIsNone(hp.io_rates(None, (100, 100), elapsed=1.0))

    def test_disk_payload_scaling_reserved_inodes_and_unavailable_io(self):
        gib = 1024**3
        mib = 1024**2
        cap = {
            "total": 100 * gib,
            "used": 72 * gib,
            "available": 23 * gib,
            "reserved": 5 * gib,
            "percent": 72.0,
            "inode_percent": 3.4,
        }
        dev = {
            "mount": "/",
            "filesystem": "ext4",
            "model": "Test NVMe SSD",
            "name": "nvme0n1p2",
        }
        now = 200.0
        reads = [(now - 1, 5 * mib)]
        writes = [(now, 2 * mib)]
        record = hp.disk_payload(cap, dev, (5 * mib, 2 * mib), reads, writes, now)
        self.assertEqual(record["text"], "72%")
        self.assertEqual(record["class"], "busy")
        plain = parse_pango(record["tooltip"])
        self.assertIn("Reserved", plain)
        self.assertIn("0–8.0 MiB/s", plain)
        self.assertIn("Inodes: 3.4% used", plain)
        self.assertIn("I/O device: nvme0n1p2", plain)

        # Without reserved blocks, without inodes, without IO rates (minimum scale 1.0 MiB/s)
        cap_simple = {**cap, "reserved": 0, "inode_percent": None, "percent": 15.0}
        record2 = hp.disk_payload(cap_simple, dev, None, [], [], now)
        self.assertEqual(record2["class"], "normal")
        plain2 = parse_pango(record2["tooltip"])
        self.assertNotIn("Reserved", plain2)
        self.assertNotIn("Inodes:", plain2)
        self.assertIn("0–1.0 MiB/s", plain2)
        self.assertIn("Unavailable", plain2)


class ChartAndFormattingTests(unittest.TestCase):
    def test_chart_padding_absent_samples_and_scaling(self):
        now = 100.0
        # 0% at -2s, 50% at -1s, 100% at now; all other 57 columns absent
        history = [(now - 2.04, 0.0), (now - 0.96, 50.0), (now, 100.0)]
        rendered = hp.chart(history, now, maximum=100, height=3, width=60, interval=1.0)
        plain_rows = parse_pango(f"<span>{rendered}</span>").splitlines()
        self.assertEqual(len(plain_rows), 3)
        for row in plain_rows:
            self.assertEqual(len(row), 60)

        # First 57 columns have no samples -> blank spaces on all 3 rows
        for row in plain_rows:
            self.assertEqual(row[:57], " " * 57)

        # Column 57 (age 2, value 0%): spaces on all 3 rows
        self.assertEqual([row[57] for row in plain_rows], [" ", " ", " "])
        # Column 58 (age 1, value 50% -> level 12 out of 24): top=" ", mid="▄", bot="█"
        self.assertEqual([row[58] for row in plain_rows], [" ", "▄", "█"])
        # Column 59 (age 0, value 100% -> level 24): full blocks on all 3 rows
        self.assertEqual([row[59] for row in plain_rows], ["█", "█", "█"])

    def test_chart_custom_width_interval_and_clamping(self):
        now = 100.0
        history = [(now - 4.0, 200.0), (now, 50.0)]
        rendered = hp.chart(history, now, maximum=100, height=2, width=10, interval=2.0)
        plain_rows = parse_pango(f"<span>{rendered}</span>").splitlines()
        self.assertEqual(len(plain_rows), 2)
        self.assertEqual(len(plain_rows[0]), 10)
        # age = 4/2 = 2 -> index 10 - 1 - 2 = 7, clamped to full block
        self.assertEqual([row[7] for row in plain_rows], ["█", "█"])
        # index 8 absent
        self.assertEqual([row[8] for row in plain_rows], [" ", " "])
        # age = 0 -> index 9, 50% of 16 levels = 8 -> top=" ", bot="█"
        self.assertEqual([row[9] for row in plain_rows], [" ", "█"])

    def test_amount_and_axis_labels(self):
        self.assertEqual(hp.amount(-5), "0 B")
        self.assertEqual(hp.amount(512), "512 B")
        self.assertEqual(hp.amount(1024), "1.0 KiB")
        self.assertEqual(hp.amount(1024**2 * 16), "16.0 MiB")
        self.assertEqual(hp.amount(1024**3 * 46.2), "46.2 GiB")
        self.assertEqual(hp.amount(1024**4 * 3.5), "3.5 TiB")
        self.assertEqual(hp.amount(1024**5 * 2), "2.0 PiB")

        self.assertEqual(hp.duration_label(60), "PAST 60 SECONDS")
        self.assertEqual(hp.duration_label(1), "PAST 1 SECOND")
        axis = hp.axis_label(60, 60)
        self.assertEqual(len(axis), 60)
        self.assertTrue(axis.startswith("−60s"))
        self.assertTrue(axis.endswith("now"))

    def test_markup_escaping_for_special_characters(self):
        now = 10.0
        # Special XML/Pango characters in CPU model and font name
        cpu_rec = hp.cpu_payload(
            {"cpu": 42.0, "cpu0": 42.0},
            [(now, 42.0)],
            now,
            'Core <i9> & "Pro" \'Edition\'',
            4.2,
            55.0,
            font_family='Mono & "Sans"',
        )
        cpu_plain = parse_pango(cpu_rec["tooltip"])
        self.assertIn('Core <i9> & "Pro" \'Edition\'', cpu_plain)

        # Special characters in disk mount, filesystem, model, and device name
        gib = 1024**3
        disk_rec = hp.disk_payload(
            {
                "total": 10 * gib,
                "used": 3 * gib,
                "available": 7 * gib,
                "reserved": 0,
                "percent": 30.0,
                "inode_percent": 1.0,
            },
            {
                "mount": "/mnt/data & <backup>",
                "filesystem": "fuse<ext>",
                "model": 'SSD "Ultra" & <Pro>',
                "name": "dm-<0>&1",
            },
            (1024.0, 2048.0),
            [(now, 1024.0)],
            [(now, 2048.0)],
            now,
        )
        disk_plain = parse_pango(disk_rec["tooltip"])
        self.assertIn("/mnt/data & <backup>", disk_plain)
        self.assertIn('SSD "Ultra" & <Pro>', disk_plain)
        self.assertIn("dm-<0>&1", disk_plain)

    def test_unavailable_payload_and_emit(self):
        for module in ("cpu", "memory", "disk"):
            rec = hp.unavailable_payload(module)
            self.assertEqual(rec["text"], "--%")
            self.assertEqual(rec["class"], "unavailable")
            self.assertEqual(rec["percentage"], 0)
            plain = parse_pango(rec["tooltip"])
            self.assertIn(f"{module.title()} data is unavailable.", plain)
            buf = io.StringIO()
            hp.emit(rec, stream=buf)
            self.assertEqual(json.loads(buf.getvalue()), rec)

    def test_cli_parser_options_and_validation(self):
        parser = hp.build_parser()

        args_cpu = parser.parse_args(
            ["cpu", "--interval", "2.5", "--history", "30", "--columns", "8", "--once"]
        )
        self.assertEqual(args_cpu.module, "cpu")
        self.assertAlmostEqual(args_cpu.interval, 2.5)
        self.assertEqual(args_cpu.history, 30)
        self.assertEqual(args_cpu.columns, 8)
        self.assertTrue(args_cpu.once)

        args_mem = parser.parse_args(["memory", "--font", "FiraCode Nerd Font"])
        self.assertEqual(args_mem.module, "memory")
        self.assertEqual(args_mem.font, "FiraCode Nerd Font")
        self.assertFalse(args_mem.once)

        args_disk = parser.parse_args(["disk", "--mount", "/home", "--once"])
        self.assertEqual(args_disk.module, "disk")
        self.assertEqual(args_disk.mount, "/home")

        # --path alias also works
        args_disk_alias = parser.parse_args(["disk", "--path", "/var"])
        self.assertEqual(args_disk_alias.mount, "/var")

        # Invalid values exit with error
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            for bad in (
                ["cpu", "--interval", "0"],
                ["cpu", "--interval", "-1"],
                ["cpu", "--interval", "nan"],
                ["memory", "--history", "0"],
                ["cpu", "--columns", "0"],
            ):
                with self.assertRaises(SystemExit):
                    parser.parse_args(bad)

    def test_pango_library_is_active(self):
        self.assertIsNotNone(Pango, "Expected gi.repository.Pango to validate tooltip markup")


if __name__ == "__main__":
    unittest.main()
