#!/usr/bin/env python3
"""Stream live CPU, Memory, and Disk dashboard tooltips to Waybar custom modules."""

import argparse
from collections import deque
from html import escape
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import time

# Palette (matches the default Waybar dark theme in waybar/style.css)
CYAN = "#33ccff"
MINT = "#00ff99"
WHITE = "#edf4fa"
MUTED = "#8995aa"
TRACK = "#354153"
CHART_BG = "#192330"
AMBER = "#ffcc66"
RED = "#ff6666"

BLOCKS = " ▁▂▃▄▅▆▇█"
FONT_FAMILY = "JetBrainsMono Nerd Font"
FONT_SIZE = 9500
BUSY_THRESHOLD = 70
CRITICAL_THRESHOLD = 90

CPU_HWMON_DRIVERS = {"k10temp", "coretemp", "zenpower"}
CPU_HWMON_FALLBACK_DRIVERS = CPU_HWMON_DRIVERS | {"cpu_thermal"}
CPU_THERMAL_TYPES = {"x86_pkg_temp", "cpu-thermal", "cpu_thermal", "k10temp"}


def span(text, color=WHITE, **attrs):
    """Wrap text in a safely escaped Pango <span> element."""
    attributes = {"foreground": color, **attrs}
    markup = " ".join(
        f'{key}="{escape(str(value), quote=True)}"' for key, value in attributes.items()
    )
    return f"<span {markup}>{escape(str(text))}</span>"


def frame(lines, font_family=FONT_FAMILY, font_size=FONT_SIZE):
    """Wrap tooltip lines in the shared monospace Pango container."""
    family = escape(str(font_family), quote=True)
    size = escape(str(font_size), quote=True)
    return (
        f'<span font_family="{family}" size="{size}" weight="normal">'
        + "\n".join(lines)
        + "</span>"
    )


def color_for(value, normal=MINT):
    """Return the threshold color for a percentage value."""
    if value is None:
        return MUTED
    if value >= CRITICAL_THRESHOLD:
        return RED
    if value >= BUSY_THRESHOLD:
        return AMBER
    return normal


def state_for(value):
    """Return the Waybar CSS class name for a percentage value."""
    if value is None:
        return "unavailable"
    if value >= CRITICAL_THRESHOLD:
        return "critical"
    if value >= BUSY_THRESHOLD:
        return "busy"
    return "normal"


def percent_text(value):
    """Format a percentage right-aligned to 4 characters, or --% when absent."""
    return " --%" if value is None else f"{value:3.0f}%"


def amount(value):
    """Format a byte count using binary IEC units."""
    value = max(0, value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if value < 1024 or unit == "PiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def bar(value, color=None, width=20):
    """Render a horizontal Pango progress bar."""
    fill_color = color_for(value) if color is None else color
    filled = 0 if value is None else min(width, max(0, round(value * width / 100)))
    return span("━" * filled, fill_color) + span("━" * (width - filled), TRACK)


def duration_label(total_seconds):
    """Format the chart heading for the active history span."""
    if abs(total_seconds - round(total_seconds)) < 1e-6:
        whole = int(round(total_seconds))
        unit = "SECOND" if whole == 1 else "SECONDS"
        return f"PAST {whole} {unit}"
    return f"PAST {total_seconds:g} SECONDS"


def axis_label(width, total_seconds):
    """Build the bottom time-axis label aligned to the chart width."""
    if abs(total_seconds - round(total_seconds)) < 1e-6:
        left = f"−{int(round(total_seconds))}s"
    else:
        left = f"−{total_seconds:g}s"
    right = "now"
    padding = " " * max(1, width - len(left) - len(right))
    return left + padding + right


def pair(left, right, color=CYAN, width=60):
    """Render a left-aligned heading and right-aligned value across width columns."""
    gap = " " * max(2, width - len(left) - len(right))
    return span(left, color, weight="bold") + span(gap + right, MUTED)


def chart(history, now, maximum=100, color=CYAN, height=3, width=60, interval=1.0):
    """Render a multi-row Unicode block sparkline with fixed column spacing."""
    # One column per sample interval. Empty columns mean no sample, not zero.
    bins = [None] * width
    step = max(interval, 1e-6)
    for timestamp, value in history:
        age = round(max(0.0, now - timestamp) / step)
        if 0 <= age < width:
            bins[width - 1 - age] = value
    rows = []
    for row in range(height):
        baseline = (height - 1 - row) * 8
        cells = []
        for value in bins:
            if value is None or maximum <= 0:
                level = 0
            else:
                level = round(max(0.0, value) / maximum * height * 8)
            cells.append(BLOCKS[max(0, min(8, level - baseline))])
        rows.append(span("".join(cells), color, background=CHART_BG))
    return "\n".join(rows)


def metric(label, value, total, color):
    """Render one labeled bar row with formatted amount and percentage."""
    percent = min(100.0, max(0.0, value / total * 100)) if total else 0.0
    return (
        span(f"{label:<12}", MUTED)
        + bar(percent, color, width=20)
        + "  "
        + span(f"{amount(value):>10}", color)
        + span(f"  {percent:5.1f}%", MUTED)
    )


def build_payload(percent_value, lines, font_family=FONT_FAMILY):
    """Build a Waybar custom-module JSON record."""
    return {
        "text": percent_text(percent_value).strip(),
        "tooltip": frame(lines, font_family=font_family),
        "percentage": round(percent_value or 0),
        "class": state_for(percent_value),
    }


def unavailable_payload(module, font_family=FONT_FAMILY):
    """Build a fallback Waybar payload when measurements are unavailable."""
    return {
        "text": "--%",
        "tooltip": frame(
            [span(f"{module.title()} data is unavailable.", MUTED)],
            font_family=font_family,
        ),
        "percentage": 0,
        "class": "unavailable",
    }


def emit(record, stream=None):
    """Write one compact JSON line to stdout (or a custom stream)."""
    print(json.dumps(record, ensure_ascii=False), file=stream or sys.stdout, flush=True)


# ===== CPU =====


def read_cpu_counters(path=Path("/proc/stat")):
    """Read total and idle jiffies for aggregate and per-thread CPUs."""
    counters = {}
    for line in path.read_text().splitlines():
        fields = line.split()
        if fields and re.fullmatch(r"cpu\d*", fields[0]):
            # guest and guest_nice are already included in user and nice.
            values = list(map(int, fields[1:9]))
            if len(values) < 4:
                continue
            idle = values[3] + (values[4] if len(values) > 4 else 0)
            counters[fields[0]] = (sum(values), idle)
    if "cpu" not in counters:
        raise ValueError("The CPU counters are unavailable.")
    return counters


def cpu_usage(previous, current):
    """Compute CPU utilization percentages between two counter snapshots."""
    result = {}
    for name, (total, idle) in current.items():
        old = previous.get(name)
        if old is None or total <= old[0] or idle < old[1]:
            result[name] = None
            continue
        elapsed = total - old[0]
        busy = elapsed - (idle - old[1])
        result[name] = max(0.0, min(100.0, 100.0 * busy / elapsed))
    return result


def read_cpu_info(
    cpuinfo_path=Path("/proc/cpuinfo"),
    cpufreq_root=Path("/sys/devices/system/cpu"),
):
    """Read the CPU model name and average clock speed in GHz."""
    model = None
    board_model = None
    hardware_model = None
    frequencies_ghz = []
    try:
        for line in cpuinfo_path.read_text().splitlines():
            key, separator, value = line.partition(":")
            if not separator:
                continue
            name = key.strip()
            text = value.strip()
            if name == "model name" and model is None and text:
                model = re.sub(r"\s+\d+-Core Processor$", "", text)
            elif name == "Model" and board_model is None and text:
                board_model = text
            elif name == "Hardware" and hardware_model is None and text:
                hardware_model = text
            elif name == "cpu MHz":
                frequencies_ghz.append(float(text) / 1000.0)
    except (OSError, ValueError):
        pass

    if not frequencies_ghz and cpufreq_root is not None:
        for freq_path in sorted(cpufreq_root.glob("cpu[0-9]*/cpufreq/scaling_cur_freq")):
            try:
                khz = float(freq_path.read_text().strip())
                if khz > 0:
                    frequencies_ghz.append(khz / 1_000_000.0)
            except (OSError, ValueError):
                continue

    avg_ghz = sum(frequencies_ghz) / len(frequencies_ghz) if frequencies_ghz else None
    return model or board_model or hardware_model or "CPU", avg_ghz


def temperature_paths(
    hwmon_root=Path("/sys/class/hwmon"),
    thermal_root=Path("/sys/class/thermal"),
):
    """Discover CPU package temperature sensor input paths."""
    labeled = []
    fallback_hwmon = []
    if hwmon_root is not None and hwmon_root.exists():
        for sensor in sorted(hwmon_root.glob("hwmon*")):
            try:
                name = (sensor / "name").read_text().strip()
            except OSError:
                continue
            if name in CPU_HWMON_DRIVERS:
                for label in sorted(sensor.glob("temp*_label")):
                    try:
                        text = label.read_text().strip()
                    except OSError:
                        continue
                    if text in {"Tctl", "Tdie"} or text.startswith("Package id"):
                        labeled.append(
                            label.with_name(label.name.replace("_label", "_input"))
                        )
            if name in CPU_HWMON_FALLBACK_DRIVERS:
                fallback_hwmon.extend(sorted(sensor.glob("temp*_input")))

    if labeled:
        return labeled
    if fallback_hwmon:
        return fallback_hwmon

    thermal_paths = []
    if thermal_root is not None and thermal_root.exists():
        for zone in sorted(thermal_root.glob("thermal_zone*")):
            try:
                zone_type = (zone / "type").read_text().strip()
            except OSError:
                continue
            if zone_type in CPU_THERMAL_TYPES:
                temp_file = zone / "temp"
                if temp_file.exists():
                    thermal_paths.append(temp_file)
    return thermal_paths


def read_temperature(paths):
    """Read the highest valid CPU temperature in degrees Celsius."""
    readings = []
    for path in paths:
        try:
            value = float(path.read_text()) / 1000.0
            if 0 < value < 150:
                readings.append(value)
        except (OSError, ValueError):
            continue
    return max(readings) if readings else None


def thread_columns(thread_count, columns=None):
    """Choose a balanced column count for the per-thread load grid."""
    if columns is not None:
        return max(1, columns)
    if thread_count <= 0:
        return 1
    if thread_count <= 64:
        return min(4, thread_count)
    return 8


def cpu_payload(
    loads,
    history,
    now,
    model,
    ghz,
    temp,
    history_size=60,
    interval=1.0,
    columns=None,
    font_family=FONT_FAMILY,
):
    """Render the CPU dashboard tooltip and Waybar JSON payload."""
    total = loads.get("cpu")
    threads = sorted(
        (name for name in loads if name != "cpu"), key=lambda name: int(name[3:])
    )
    window = history_size * interval
    recent = [value for timestamp, value in history if now - timestamp < window]

    lines = [
        span("CPU", CYAN, weight="bold", size="large") + "  " + span(model, MUTED),
        span(percent_text(total).strip(), color_for(total), size="24000", weight="bold")
        + "  "
        + span("total use", MUTED),
    ]
    thread_unit = "thread" if len(threads) == 1 else "threads"
    details = [f"{len(threads)} {thread_unit}"]
    if temp is not None:
        details.append(f"{temp:.0f}°C")
    if ghz is not None:
        details.append(f"{ghz:.2f} GHz average")
    lines.extend([span("   ·   ".join(details), MUTED), ""])

    lines.append(pair(duration_label(window), "0–100%", width=history_size))
    lines.append(
        chart(
            history,
            now,
            maximum=100,
            color=CYAN,
            height=3,
            width=history_size,
            interval=interval,
        )
    )
    lines.append(span(axis_label(history_size, window), MUTED))
    if recent:
        lines.append(
            span(
                f"Average {sum(recent) / len(recent):.0f}%   ·   Peak {max(recent):.0f}%",
                MUTED,
            )
        )

    if threads:
        lines.extend(["", span("THREAD LOAD", CYAN, weight="bold")])
        cols = thread_columns(len(threads), columns)
        id_width = max(2, len(str(int(threads[-1][3:]))))
        separator = "   " if cols <= 4 else "  "
        for start in range(0, len(threads), cols):
            cells = []
            for name in threads[start : start + cols]:
                value = loads[name]
                index = int(name[3:])
                cells.append(
                    span(f"{index:0{id_width}d}", MUTED)
                    + " "
                    + bar(value, width=5)
                    + " "
                    + span(percent_text(value), color_for(value))
                )
            lines.append(separator.join(cells))

    return build_payload(total, lines, font_family=font_family)


# ===== Memory =====


def read_memory(path=Path("/proc/meminfo")):
    """Read RAM and swap usage statistics from /proc/meminfo."""
    data = {}
    for line in path.read_text().splitlines():
        key, _, value = line.partition(":")
        if value.strip():
            data[key] = int(value.split()[0]) * 1024
    total = data["MemTotal"]
    if total <= 0:
        raise ValueError("The RAM total is unavailable.")
    available = max(0, min(total, data["MemAvailable"]))
    swap_total = data.get("SwapTotal", 0)
    swap_used = max(0, min(swap_total, swap_total - data.get("SwapFree", swap_total)))
    # Cache is a separate detail, not a third part of used + available RAM.
    cache = max(
        0,
        data.get("Cached", 0)
        + data.get("Buffers", 0)
        + data.get("SReclaimable", 0)
        - data.get("Shmem", 0),
    )
    return {
        "total": total,
        "used": total - available,
        "available": available,
        "cache": cache,
        "swap_total": swap_total,
        "swap_used": swap_used,
        "percent": (total - available) / total * 100.0,
    }


def memory_payload(
    memory,
    history,
    now,
    history_size=60,
    interval=1.0,
    font_family=FONT_FAMILY,
):
    """Render the Memory dashboard tooltip and Waybar JSON payload."""
    percent = memory["percent"]
    total = memory["total"]
    window = history_size * interval
    lines = [
        span("MEMORY", CYAN, weight="bold", size="large") + "  " + span("System RAM", MUTED),
        span(f"{percent:.0f}%", color_for(percent, CYAN), size="24000", weight="bold")
        + "  "
        + span("in use", MUTED),
        span(f'{amount(total)} total   ·   {amount(memory["available"])} available', MUTED),
        "",
        pair(duration_label(window), "0–100%", width=history_size),
        chart(
            history,
            now,
            maximum=100,
            color=CYAN,
            height=3,
            width=history_size,
            interval=interval,
        ),
        span(axis_label(history_size, window), MUTED),
    ]
    recent = [value for timestamp, value in history if now - timestamp < window]
    if recent:
        lines.append(
            span(
                f"Average {sum(recent) / len(recent):.0f}%   ·   Peak {max(recent):.0f}%",
                MUTED,
            )
        )
    lines.extend(
        [
            "",
            span("RAM DETAILS", CYAN, weight="bold"),
            metric("Used", memory["used"], total, color_for(percent, CYAN)),
            metric("Available", memory["available"], total, MINT),
            metric("Cache", memory["cache"], total, MUTED),
            span("Available RAM includes reusable cache.", MUTED),
            "",
            span("SWAP", CYAN, weight="bold"),
        ]
    )
    if memory["swap_total"]:
        swap_percent = memory["swap_used"] / memory["swap_total"] * 100.0
        lines.append(
            metric("Used", memory["swap_used"], memory["swap_total"], color_for(swap_percent))
        )
        lines.append(
            span(
                f'{amount(memory["swap_total"])} total   ·   '
                f'{amount(memory["swap_total"] - memory["swap_used"])} available',
                MUTED,
            )
        )
    else:
        lines.append(span("Swap is disabled.", MUTED))
    return build_payload(percent, lines, font_family=font_family)


# ===== Disk =====


def disk_capacity(stats):
    """Compute filesystem capacity, reserved space, and inode usage from statvfs."""
    total = stats.f_blocks * stats.f_frsize
    if total <= 0:
        raise ValueError("The filesystem size is unavailable.")
    free = min(total, max(0, stats.f_bfree * stats.f_frsize))
    available = min(free, max(0, stats.f_bavail * stats.f_frsize))
    if stats.f_files > 0:
        inode_percent = min(
            100.0, max(0.0, (stats.f_files - stats.f_ffree) / stats.f_files * 100.0)
        )
    else:
        inode_percent = None
    return {
        "total": total,
        "used": total - free,
        "available": available,
        "reserved": free - available,
        "percent": (total - free) / total * 100.0,
        "inode_percent": inode_percent,
    }


def mount_unescape(value):
    """Decode octal escape sequences used in /proc/self/mountinfo."""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def disk_device(
    path,
    mountinfo_path=Path("/proc/self/mountinfo"),
    sys_block_root=Path("/sys/dev/block"),
):
    """Resolve mount metadata, block device I/O stat path, and drive model."""
    device = os.stat(path).st_dev
    number = f"{os.major(device)}:{os.minor(device)}"
    node = (sys_block_root / number).resolve()
    result = {
        "number": number,
        "stat": node / "stat",
        "name": node.name if node.exists() else "",
        "mount": path,
        "filesystem": "filesystem",
        "model": "",
    }
    # Match the exact device and the longest mount containing the requested path.
    matches = []
    try:
        mountinfo_lines = mountinfo_path.read_text().splitlines()
    except OSError:
        mountinfo_lines = []
    for line in mountinfo_lines:
        left, _, right = line.partition(" - ")
        fields, details = left.split(), right.split()
        if len(fields) < 5 or len(details) < 2 or fields[2] != number:
            continue
        mount = mount_unescape(fields[4])
        if path == mount or path.startswith(mount.rstrip("/") + "/"):
            matches.append((mount, details[0], mount_unescape(details[1])))
    source = ""
    if matches:
        mount, filesystem, source = max(matches, key=lambda item: len(item[0]))
        result.update(mount=mount, filesystem=filesystem, name=Path(source).name)

    # Btrfs and similar filesystems report anonymous st_dev (0:X); follow /dev source if present.
    if not (node / "stat").exists() and source.startswith("/dev/"):
        try:
            source_stat = os.stat(source)
            if stat.S_ISBLK(source_stat.st_mode):
                source_number = f"{os.major(source_stat.st_rdev)}:{os.minor(source_stat.st_rdev)}"
                candidate = (sys_block_root / source_number).resolve()
                if candidate.exists():
                    node = candidate
                    result["stat"] = node / "stat"
                    if not result["name"]:
                        result["name"] = node.name
        except OSError:
            pass

    parent = node.parent if (node / "partition").exists() else node
    try:
        result["model"] = (parent / "device/model").read_text().strip()
    except OSError:
        pass
    return result


def read_io(path):
    """Read cumulative read and write bytes from a sysfs block stat file."""
    try:
        fields = path.read_text().split()
        if len(fields) < 7:
            return None
        # The kernel counts sectors in 512-byte units, even on 4K devices.
        return int(fields[2]) * 512, int(fields[6]) * 512
    except (OSError, ValueError):
        return None


def io_rates(previous, current, elapsed, max_elapsed=3.0):
    """Calculate read and write byte rates, ignoring counter resets and long gaps."""
    if previous is None or current is None or not 0 < elapsed <= max_elapsed:
        return None
    if any(new < old for old, new in zip(previous, current)):
        return None
    return tuple((new - old) / elapsed for old, new in zip(previous, current))


def disk_payload(
    capacity,
    device,
    rates,
    reads,
    writes,
    now,
    history_size=60,
    interval=1.0,
    font_family=FONT_FAMILY,
):
    """Render the Disk dashboard tooltip and Waybar JSON payload."""
    percent = capacity["percent"]
    total = capacity["total"]
    window = history_size * interval
    location = f'{device["mount"]} · {device["filesystem"]}'
    lines = [
        span("DISK", CYAN, weight="bold", size="large") + "  " + span(location[:48], MUTED),
        span(f"{percent:.0f}%", color_for(percent), size="24000", weight="bold")
        + "  "
        + span("space used", MUTED),
        span((device["model"] or device["name"] or "Filesystem")[:60], MUTED),
        "",
        pair("SPACE", f"{amount(total)} total", width=history_size),
        metric("Used", capacity["used"], total, color_for(percent)),
        metric("Available", capacity["available"], total, CYAN),
    ]
    if capacity["reserved"]:
        lines.append(metric("Reserved", capacity["reserved"], total, MUTED))
    lines.append("")

    peaks = [value for timestamp, value in (*reads, *writes) if now - timestamp < window]
    maximum = 2 ** math.ceil(math.log2(max([1024**2, *peaks])))
    lines.append(pair(duration_label(window), f"0–{amount(maximum)}/s", width=history_size))
    for label, color, samples, value in (
        ("READ", CYAN, reads, rates[0] if rates else None),
        ("WRITE", MINT, writes, rates[1] if rates else None),
    ):
        text = "Unavailable" if value is None else f"{amount(value)}/s"
        lines.append(pair(label, text, color, width=history_size))
        lines.append(
            chart(
                samples,
                now,
                maximum=maximum,
                color=color,
                height=2,
                width=history_size,
                interval=interval,
            )
        )
    lines.append(span(axis_label(history_size, window), MUTED))
    lines.append(span(f'I/O device: {device["name"] or "unavailable"}', MUTED))
    if capacity["inode_percent"] is not None:
        lines.append(span(f'Inodes: {capacity["inode_percent"]:.1f}% used', MUTED))
    return build_payload(percent, lines, font_family=font_family)


# ===== Runners & CLI =====


def run_cpu(interval, history_size, once, columns, font_family):
    """Stream CPU dashboard JSON records to stdout."""
    sensors = temperature_paths()
    history = deque(maxlen=history_size)
    gap_threshold = max(3.0, interval * 3.0)
    try:
        previous = read_cpu_counters()
    except (OSError, ValueError):
        previous = None
    previous_time = time.monotonic()
    deadline = previous_time + interval

    while True:
        time.sleep(max(0.0, deadline - time.monotonic()))
        now = time.monotonic()
        elapsed = now - previous_time
        if elapsed > gap_threshold:
            # Resume starts a new chart instead of drawing across a suspend gap.
            history.clear()
        try:
            current = read_cpu_counters()
            loads = (
                cpu_usage(previous, current)
                if previous is not None
                else {name: None for name in current}
            )
            if loads.get("cpu") is not None:
                history.append((now, loads["cpu"]))
            model, ghz = read_cpu_info()
            record = cpu_payload(
                loads,
                history,
                now,
                model,
                ghz,
                read_temperature(sensors),
                history_size=history_size,
                interval=interval,
                columns=columns,
                font_family=font_family,
            )
            previous = current
        except (OSError, ValueError):
            record = unavailable_payload("cpu", font_family=font_family)
            previous = None
            history.clear()
        emit(record)
        if once:
            return
        previous_time = now
        deadline = max(deadline + interval, now + 0.01)


def run_memory(interval, history_size, once, font_family):
    """Stream Memory dashboard JSON records to stdout."""
    history = deque(maxlen=history_size)
    gap_threshold = max(3.0, interval * 3.0)
    previous_time = None
    deadline = time.monotonic()

    while True:
        now = time.monotonic()
        elapsed = now - previous_time if previous_time is not None else 0.0
        if elapsed > gap_threshold:
            history.clear()
        try:
            memory = read_memory()
            history.append((now, memory["percent"]))
            record = memory_payload(
                memory,
                history,
                now,
                history_size=history_size,
                interval=interval,
                font_family=font_family,
            )
        except (OSError, ValueError, KeyError):
            record = unavailable_payload("memory", font_family=font_family)
            history.clear()
        emit(record)
        if once:
            return
        previous_time = now
        deadline = max(deadline + interval, now + 0.01)
        time.sleep(max(0.0, deadline - time.monotonic()))


def run_disk(mount, interval, history_size, once, font_family):
    """Stream Disk dashboard JSON records to stdout."""
    path = str(Path(mount).resolve())
    reads = deque(maxlen=history_size)
    writes = deque(maxlen=history_size)
    gap_threshold = max(3.0, interval * 3.0)
    previous, device = None, None
    try:
        device = disk_device(path)
        previous = read_io(device["stat"])
    except (OSError, ValueError):
        pass
    previous_time = time.monotonic()
    deadline = previous_time + interval

    while True:
        time.sleep(max(0.0, deadline - time.monotonic()))
        now = time.monotonic()
        elapsed = now - previous_time
        if elapsed > gap_threshold:
            reads.clear()
            writes.clear()
        try:
            capacity = disk_capacity(os.statvfs(path))
            detected = disk_device(path)
            if device is None or detected["number"] != device["number"]:
                reads.clear()
                writes.clear()
                previous = None
            device = detected
            current = read_io(device["stat"])
            rates = io_rates(previous, current, elapsed, max_elapsed=gap_threshold)
            if rates is not None:
                reads.append((now, rates[0]))
                writes.append((now, rates[1]))
            previous = current
            record = disk_payload(
                capacity,
                device,
                rates,
                reads,
                writes,
                now,
                history_size=history_size,
                interval=interval,
                font_family=font_family,
            )
        except (OSError, ValueError, KeyError):
            record = unavailable_payload("disk", font_family=font_family)
            previous = None
            reads.clear()
            writes.clear()
        emit(record)
        if once:
            return
        previous_time = now
        deadline = max(deadline + interval, now + 0.01)


def positive_float(raw):
    """Argparse type requiring a finite floating-point value > 0."""
    try:
        value = float(raw)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"invalid float value: {raw!r}") from error
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("value must be greater than 0")
    return value


def positive_int(raw):
    """Argparse type requiring an integer >= 1."""
    try:
        value = int(raw)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from error
    if value < 1:
        raise argparse.ArgumentTypeError("value must be at least 1")
    return value


def build_parser():
    """Create the command-line parser for the hardware panels."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--interval",
        type=positive_float,
        default=1.0,
        help="Sampling interval in seconds (default: 1.0).",
    )
    common.add_argument(
        "--history",
        type=positive_int,
        default=60,
        help="Number of sparkline history columns to retain (default: 60).",
    )
    common.add_argument(
        "--font",
        default=FONT_FAMILY,
        help=f"Monospace font family for tooltip markup (default: {FONT_FAMILY}).",
    )
    common.add_argument(
        "--once",
        action="store_true",
        help="Print one real sample and exit.",
    )

    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="module", required=True)

    cpu_parser = subparsers.add_parser(
        "cpu", parents=[common], help="Stream the CPU dashboard module."
    )
    cpu_parser.add_argument(
        "--columns",
        type=positive_int,
        default=None,
        help="Columns in the per-thread grid (default: auto; 4 up to 64 threads, 8 above).",
    )

    subparsers.add_parser(
        "memory", parents=[common], help="Stream the Memory dashboard module."
    )

    disk_parser = subparsers.add_parser(
        "disk", parents=[common], help="Stream the Disk dashboard module."
    )
    disk_parser.add_argument(
        "--mount",
        "--path",
        dest="mount",
        default="/",
        help="Mount point or path on the target filesystem (default: /).",
    )

    return parser


def main(argv=None):
    """Parse arguments and run the selected Waybar hardware panel."""
    args = build_parser().parse_args(argv)
    if args.module == "cpu":
        run_cpu(args.interval, args.history, args.once, args.columns, args.font)
    elif args.module == "memory":
        run_memory(args.interval, args.history, args.once, args.font)
    else:
        run_disk(args.mount, args.interval, args.history, args.once, args.font)


if __name__ == "__main__":
    try:
        main()
    except (BrokenPipeError, KeyboardInterrupt):
        # Waybar closes the pipe when it exits or reloads its config.
        sys.exit(0)
