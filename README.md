# waybar-hardware-panels

Live **CPU, Memory, and Disk** dashboard tooltips for [Waybar](https://github.com/Alexays/Waybar), driven by a single zero-dependency Python 3 script.

| CPU | Memory | Disk |
| :---: | :---: | :---: |
| ![CPU panel](screenshots/cpu.png) | ![Memory panel](screenshots/memory.png) | ![Disk panel](screenshots/disk.png) |

Each module shows its live usage percentage on the bar and reveals a rich monospace Pango tooltip on hover with a 60-second Unicode sparkline chart and live breakdowns. Bar text and tooltip metrics shift from accent colors to amber at **70%** and red at **90%**.

## How it works

`hardware-panels.py <cpu|memory|disk>` streams newline-delimited Waybar custom-module JSON records to stdout. Waybar manages one lightweight process per module; no background daemon, cache file, or third-party library is required.

| Subcommand | Data sources | Tooltip contents |
| --- | --- | --- |
| `cpu` | `/proc/stat`, `/proc/cpuinfo`, `/sys/devices/system/cpu/*/cpufreq`, `/sys/class/hwmon`, `/sys/class/thermal` | Total CPU use, model name, thread count, package temperature and average clock speed (when available), 60-second sparkline (`0–100%`) with average & peak, and an auto-sized per-thread load grid |
| `memory` | `/proc/meminfo` | RAM usage (`MemTotal - MemAvailable`), 60-second sparkline (`0–100%`) with average & peak, bars for Used, Available, and reusable Cache (`Cached + Buffers + SReclaimable - Shmem`), and Swap status |
| `disk` | `os.statvfs()`, `/proc/self/mountinfo`, `/sys/dev/block/*/stat`, `/sys/dev/block/*/device/model` | Used space percentage, mount point & filesystem type, drive model, bars for Used, Available, and Reserved blocks, auto-scaled 60-second Read & Write throughput sparklines (minimum `0–1.0 MiB/s`, scaling in powers of two), I/O device name, and inode usage |

Measurement details and resilience:

- **CPU counters** exclude Linux's `guest` and `guest_nice` columns because the kernel already includes them in `user` and `nice`. Counter resets and newly online threads are handled without spurious spikes.
- **CPU thread grid** adapts automatically to any logical CPU count (1–128+ threads): up to 4 columns for ≤ 64 threads, 8 columns above 64 threads, with aligned zero-padded thread indices (`00`–`99` or `000`–`127`), or a fixed count via `--columns`.
- **Sparkline timing** assigns one fixed column per sample interval. Missing samples stay blank rather than shifting earlier history, and suspend/resume gaps (`> 3×` interval) reset the chart cleanly instead of bridging across sleep.
- **Disk I/O** reads kernel 512-byte sector counters directly from sysfs (including following block `/dev/*` sources for filesystems like Btrfs that report anonymous `st_dev` numbers). Counter resets, mount changes, and virtual filesystems degrade cleanly to `Unavailable`.
- **Error recovery** emits an `unavailable` (`--%`) payload and retries on the next tick rather than crashing the bar module.

## Requirements

- Linux (`/proc` and `/sys`)
- [Waybar](https://github.com/Alexays/Waybar)
- Python 3 (standard library only — no pip packages)
- A monospace font with Unicode block characters (`▁`–`█`) and box-drawing glyphs (`━`); the default config uses [JetBrainsMono Nerd Font](https://www.nerdfonts.com/) for both the bar icons and tooltip layout

## Install

```sh
git clone https://github.com/KeganHollern/waybar-hardware-panels
cd waybar-hardware-panels

mkdir -p ~/.config/waybar/scripts
install -m 755 hardware-panels.py ~/.config/waybar/scripts/
```

Then:

1. Merge [`waybar/config.jsonc`](waybar/config.jsonc) into `~/.config/waybar/config.jsonc` and add `"group/hardware"` to one of your module lists, e.g. `"modules-right": ["group/hardware", ...]`.
2. Append [`waybar/style.css`](waybar/style.css) to `~/.config/waybar/style.css`.
3. Reload Waybar: `pkill -SIGUSR2 waybar`

Sanity-check each module from a terminal first:

```sh
~/.config/waybar/scripts/hardware-panels.py cpu --once
~/.config/waybar/scripts/hardware-panels.py memory --once
~/.config/waybar/scripts/hardware-panels.py disk --once
```

## Configuration

Every subcommand accepts common options:

- `--interval SECONDS` — sampling interval in seconds (default: `1.0`).
- `--history COUNT` — number of sparkline columns to keep (default: `60`).
- `--font FAMILY` — monospace font family used inside the Pango tooltip (default: `JetBrainsMono Nerd Font`).
- `--once` — print a single real JSON sample and exit.

Subcommand-specific options:

- `cpu --columns N` — override the automatic per-thread grid column count.
- `disk --mount PATH` — target mount point or any path on the desired filesystem (default: `/`).

### Monitoring multiple disks

Add another `custom/disk-*` module in `waybar/config.jsonc` and include it in `group/hardware`:

```jsonc
"custom/disk-home": {
    "exec": "~/.config/waybar/scripts/hardware-panels.py disk --mount /home",
    "return-type": "json",
    "format": " {text}",
    "restart-interval": 5,
    "tooltip": true,
    "escape": false
}
```

### Dropping modules

Remove any module you do not want from `group/hardware` and from your Waybar config. Each subcommand is independent.

## Theming

- **Tooltip colors & thresholds**: edit `CYAN`, `MINT`, `WHITE`, `MUTED`, `TRACK`, `CHART_BG`, `AMBER`, `RED`, `BUSY_THRESHOLD`, and `CRITICAL_THRESHOLD` at the top of `hardware-panels.py`.
- **Tooltip font**: pass `--font "Your Monospace Font"` in `waybar/config.jsonc` or edit `FONT_FAMILY` / `FONT_SIZE` in `hardware-panels.py`.
- **Island container**: `#hardware` in `waybar/style.css` uses a gradient-border pill; drop or adjust that block if your Waybar theme already styles module groups.
- **Tooltip surface**: the `tooltip` and `tooltip label` rules in `waybar/style.css` style Waybar's dark popup container.
- **State classes**: every module emits `class` (`normal`, `busy`, `critical`, `unavailable`) and `percentage` (`0`–`100`) for custom CSS rules.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
