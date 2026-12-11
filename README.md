# GPU Monitor

Windows GPU monitor: real-time GPU/VRAM metrics, per-process VRAM usage, direct process termination, and a system tray icon showing used VRAM.

![GPU Monitor screenshot](docs/screenshot-cyberpunk.png)

## Features

- **Real-time GPU metrics**: utilization (%), clocks, temperature, power, shared/dedicated memory — via NVML (NVIDIA) with a PDH fallback (Windows counters, including AMD integrated GPUs).
- **Per-process VRAM**: dedicated video memory usage per process (PDH "Local Usage" counter).
- **Process table**: PID, name, GPU utilization, per-process VRAM, sortable by column.
- **Kill process**: right-click a row (or press `Delete`) → confirmation → `terminate()` with `kill()` fallback.
- **Tray icon**: shows used VRAM in GB as a large number, color-coded by usage (green < 60%, yellow < 85%, red ≥ 85%); tooltip and menu entry with exact used/total per GPU; menu with "Mostra" (Show) and "Uscita" (Quit).
- **Minimize to tray**: closing the window with the X keeps the app in the tray (one-time balloon notification).

## Requirements

- Windows 10/11
- Python 3.9+
- Dependencies (see `requirements.txt`):
  - `nvidia-ml-py` — NVML for NVIDIA metrics
  - `psutil` — process names
  - `pystray` + `pillow` — system tray (optional: without pystray the app still runs, just without the tray icon)

## Installation

```bat
git clone https://github.com/CarloMaker/gpu-monitor.git
cd gpu-monitor
pip install -r requirements.txt
```

## Usage

```bat
python gpu_monitor.py
```

Command-line options:

| Option | Description |
|---|---|
| `--selftest` | Run internal detection module tests and exit |
| `--smoke N` | Run N sampling cycles without opening the GUI (quick test) |

## Autostart with Windows

`start_gpu_monitor.bat` launches the app in the background (via `pythonw`, no console window). To run it at every login, put a shortcut to it — or a shortcut directly to `pythonw.exe` with `gpu_monitor.py` as argument — in the Windows Startup folder (`shell:startup`).

## Technical notes

- On some machines the PDH "Dedicated Usage" per-process counters report inconsistent values: this tool uses "Local Usage", whose per-process sum stays within physical VRAM.
- The GPU Engine PDH object exposes two counters per instance (`Utilization Percentage` and `Running Time`): discovered paths are filtered to `\Utilization Percentage` only.
- NVML per-process `usedGpuMemory` may return `None` on some configurations: the PDH fallback is used in that case.

## Layout

```
gpu_monitor.py   — application (tkinter GUI + sampler + tray)
requirements.txt — dependencies
docs/plans/      — design document
```

## License

No license specified.
