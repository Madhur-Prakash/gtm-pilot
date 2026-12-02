"""Live charts for a recording, drawn from the samples gputaskman writes.

gtm-pilot still never reads the GPU itself: `gputaskman record` writes one
JSON object per sample, and these charts plot the numbers in it, in the
spirit of gputaskman's own screen (VRAM bar, GPU and memory activity,
temperature, power, system RAM and CPU, the processes using the GPU).
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from rich.text import Text

# Eight heights of block, plus a blank for "no reading in this sample"
BLOCKS = " ▁▂▃▄▅▆▇█"

LABEL_WIDTH = 7
VALUE_WIDTH = 18
# How many samples the charts remember: wider than any terminal row
HISTORY = 400

# gputaskman's colours, roughly: VRAM purple, activity green, RAM blue
VRAM_STYLE = "medium_purple1"
SHARED_STYLE = "dark_orange"
GPU_STYLE = "green3"
MEM_STYLE = "orchid"
TEMP_STYLE = "orange1"
POWER_STYLE = "gold1"
RAM_STYLE = "dodger_blue1"
CPU_STYLE = "green3"


@dataclass(frozen=True)
class Process:
    name: str
    vram: int
    kind: str = ""
    gpu_pct: float | None = None


@dataclass(frozen=True)
class Reading:
    """The numbers the charts plot from one sample; None where gputaskman
    had no value (n/a), as on a GPU without NVML"""
    gpu_name: str | None = None
    vram_used: int | None = None
    vram_total: int | None = None
    shared_used: int | None = None
    gpu_util: float | None = None
    mem_util: float | None = None
    temp: float | None = None
    power: float | None = None
    power_limit: float | None = None
    ram_used: int | None = None
    ram_total: int | None = None
    cpu: float | None = None
    processes: tuple[Process, ...] = field(default_factory=tuple)


def _num(value) -> float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def parse_sample(sample: dict) -> Reading:
    """A Reading from one sample of `gputaskman record` (its --json object)"""
    device = _dict(sample.get("device"))
    system = _dict(sample.get("system"))
    ram = _dict(system.get("ram"))
    cpu = _dict(system.get("cpu"))

    processes = []
    for p in sample.get("processes") or []:
        if not isinstance(p, dict):
            continue
        vram = _num(p.get("vram_bytes")) or _num(p.get("vram_inferred_bytes")) or 0
        processes.append(Process(
            name=str(p.get("name") or "?"),
            vram=int(vram),
            kind=str(p.get("kind") or ""),
            gpu_pct=_num(p.get("gpu_pct")),
        ))
    processes.sort(key=lambda p: (p.vram, p.gpu_pct or 0), reverse=True)

    return Reading(
        gpu_name=sample.get("gpu") if isinstance(sample.get("gpu"), str) else None,
        vram_used=_num(sample.get("vram_used")),
        vram_total=_num(sample.get("vram_total")),
        shared_used=_num(sample.get("shared_used")),
        gpu_util=_num(device.get("util_gpu")),
        mem_util=_num(device.get("util_mem")),
        temp=_num(device.get("temp")),
        power=_num(device.get("power_w")),
        power_limit=_num(device.get("power_limit_w")),
        ram_used=_num(ram.get("used")),
        ram_total=_num(ram.get("total")),
        cpu=_num(cpu.get("pct")),
        processes=tuple(processes),
    )


def parse_lines(lines: list[bytes]) -> list[Reading]:
    """Readings from complete JSONL lines; lines that aren't a sample are skipped"""
    readings = []
    for line in lines:
        try:
            sample = json.loads(line)
        except ValueError:
            continue
        if isinstance(sample, dict):
            readings.append(parse_sample(sample))
    return readings


def tail_lines(path: Path, count: int, chunk: int = 1 << 20) -> list[bytes]:
    """The last count complete lines of a file, reading only its end, so
    a resumed multi-hour recording shows its recent history straight away"""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            data = b""
            pos = size
            while pos > 0 and data.count(b"\n") <= count:
                step = min(chunk, pos)
                pos -= step
                f.seek(pos)
                data = f.read(step) + data
    except OSError:
        return []

    lines = data.split(b"\n")
    if pos > 0:
        lines = lines[1:]  # the first line was cut by where we started reading
    complete = [line for line in lines[:-1] if line.strip()]  # the last may be half-written
    return complete[-count:]


# ---------- drawing ---------- #


def size_text(n: float | None) -> str:
    """Bytes as gputaskman shows them: 2.36 GB, 288 MB"""
    if n is None:
        return "n/a"
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.2f} GB"
    return f"{n / 1024 ** 2:.0f} MB"


def sparkline(values: list[float | None], top: float, width: int) -> str:
    """The last width values as blocks, scaled to 0..top; a blank where a
    sample had no value. Right-aligned, so the newest is always at the end."""
    if width <= 0:
        return ""
    values = values[-width:]
    out = []
    for v in values:
        if v is None:
            out.append(BLOCKS[0])
        elif top <= 0:
            out.append(BLOCKS[1])
        else:
            level = round(min(max(v / top, 0.0), 1.0) * 8)
            out.append(BLOCKS[max(level, 1)])  # never blank for a real reading
    return "".join(out).rjust(width)


def bar(fraction: float | None, width: int, style: str) -> Text:
    text = Text()
    if width <= 0:
        return text
    filled = 0 if fraction is None else round(min(max(fraction, 0.0), 1.0) * width)
    text.append("█" * filled, style=style)
    text.append("░" * (width - filled), style="grey27")
    return text


def _latest(readings: list[Reading], attr: str):
    for r in reversed(readings):
        value = getattr(r, attr)
        if value is not None:
            return value
    return None


def _row(label: str, value: str, values: list[float | None], top: float, width: int, style: str) -> Text:
    spark_width = max(0, width - LABEL_WIDTH - VALUE_WIDTH)
    row = Text(label.ljust(LABEL_WIDTH), style="bold")
    row.append(value.ljust(VALUE_WIDTH)[:VALUE_WIDTH], style=style)
    row.append(sparkline(values, top, spark_width), style=style)
    return row


def render_charts(readings: list[Reading], width: int, processes: int = 3) -> Text:
    """The charts for these readings (oldest first) at this width"""
    if not readings:
        return Text("Charts appear with the first sample...", style="dim")

    width = max(width, LABEL_WIDTH + VALUE_WIDTH + 10)
    last = readings[-1]
    lines: list[Text] = []

    # Header: which GPU, and the latest temperature and power
    head = Text(last.gpu_name or "GPU", style="bold")
    if last.temp is not None:
        head.append(f"   {last.temp:.0f}°C", style=TEMP_STYLE)
    if last.power is not None:
        limit = f"/{last.power_limit:.0f}" if last.power_limit else ""
        head.append(f"   {last.power:.0f}{limit} W", style=POWER_STYLE)
    lines.append(head)

    # VRAM: a bar like gputaskman's, then its history
    vram_total = _latest(readings, "vram_total")
    vram_used = last.vram_used
    used_text = f"{size_text(vram_used)} / {size_text(vram_total)}" if vram_total else size_text(vram_used)
    vram_bar = Text("VRAM".ljust(LABEL_WIDTH), style="bold")
    vram_bar.append(bar(vram_used / vram_total if vram_used is not None and vram_total else None,
                        max(10, width - LABEL_WIDTH - len(used_text) - 22), VRAM_STYLE))
    vram_bar.append(f" {used_text}", style=VRAM_STYLE)
    if last.shared_used is not None:
        vram_bar.append(f"  shared(RAM) {size_text(last.shared_used)}", style=SHARED_STYLE)
    lines.append(vram_bar)
    lines.append(_row("", "", [r.vram_used for r in readings], vram_total or 0, width, VRAM_STYLE))

    def pct(v):
        return "n/a" if v is None else f"{v:.0f}%"

    lines.append(_row("GPU", pct(last.gpu_util), [r.gpu_util for r in readings], 100, width, GPU_STYLE))
    lines.append(_row("Mem", pct(last.mem_util) + " activity" if last.mem_util is not None else "n/a",
                      [r.mem_util for r in readings], 100, width, MEM_STYLE))
    if _latest(readings, "temp") is not None:
        lines.append(_row("Temp", "n/a" if last.temp is None else f"{last.temp:.0f}°C",
                          [r.temp for r in readings], 100, width, TEMP_STYLE))
    if _latest(readings, "power") is not None:
        top = _latest(readings, "power_limit") or max(r.power or 0 for r in readings)
        lines.append(_row("Power", "n/a" if last.power is None else f"{last.power:.0f} W",
                          [r.power for r in readings], top, width, POWER_STYLE))

    # System RAM and CPU, when the recording includes them
    ram_total = _latest(readings, "ram_total")
    if ram_total:
        ram = "n/a" if last.ram_used is None else (
            f"{size_text(last.ram_used)} {last.ram_used / ram_total:.0%}"
        )
        lines.append(_row("RAM", ram, [r.ram_used for r in readings], ram_total, width, RAM_STYLE))
    if _latest(readings, "cpu") is not None:
        lines.append(_row("CPU", pct(last.cpu), [r.cpu for r in readings], 100, width, CPU_STYLE))

    # The processes holding the most VRAM in the latest sample
    top = [p for p in last.processes if p.vram > 0][:processes]
    if top:
        line = Text("top".ljust(LABEL_WIDTH), style="bold")
        for i, p in enumerate(top):
            if i:
                line.append("   ")
            line.append(p.name, style="bold")
            line.append(f" {size_text(p.vram)}", style=VRAM_STYLE)
            if p.kind:
                line.append(f" {p.kind}", style="dim")
        line.truncate(width, overflow="ellipsis")
        lines.append(line)

    scale = Text(f"{'':{LABEL_WIDTH}}last {min(len(readings), width - LABEL_WIDTH - VALUE_WIDTH)} samples, "
                 "newest on the right", style="dim")
    lines.append(scale)
    return Text("\n").join(lines)


class History:
    """The most recent readings, oldest first"""

    def __init__(self, size: int = HISTORY):
        self.readings: deque[Reading] = deque(maxlen=size)

    def add(self, readings: list[Reading]) -> None:
        self.readings.extend(readings)

    def __len__(self) -> int:
        return len(self.readings)

    def render(self, width: int) -> Text:
        return render_charts(list(self.readings), width)
