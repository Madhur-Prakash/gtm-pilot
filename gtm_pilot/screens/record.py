"""Run `gputaskman record` with live progress, pause and resume, then show its summary."""

from __future__ import annotations

import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import Screen
from textual.widgets import Button, Footer, Header, ProgressBar, Static

from .. import commands
from ..charts import History, parse_lines, tail_lines
from ..gputaskman import Gputaskman, Result
from ..sessions import RecordingTotals, load_recording_totals, save_recording_totals
from .fit import FitsTerminal
from .output import OutputScreen

# How long to let record finish its last sample after Pause or Stop before killing it
STOP_GRACE = 10.0

# How often the running totals are saved while recording, so a crash or a
# closed terminal loses at most this much of them
SAVE_EVERY = 30.0

# Where a recording is: "recording" (record running), "pausing" (asked to end,
# finishing its sample), "paused" (no record running), "stopping", "finished"
RECORDING, PAUSING, PAUSED, STOPPING, FINISHED = "recording", "pausing", "paused", "stopping", "finished"


def read_new_lines(path: Path, pos: int) -> tuple[list[bytes], int]:
    """(complete lines appended after byte pos, new pos). A half-written
    last line is left for the next call."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return [], pos

    if size <= pos:
        return [], pos

    with open(path, "rb") as f:
        f.seek(pos)
        chunk = f.read(size - pos)

    end = chunk.rfind(b"\n") + 1
    return chunk[:end].splitlines(), pos + end


def count_new_samples(path: Path, pos: int) -> tuple[int, int]:
    """(complete lines appended after byte pos, new pos), read a block at a
    time so a recording of many hours isn't loaded whole"""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return 0, pos

    count, last_newline = 0, pos
    with open(path, "rb") as f:
        f.seek(pos)
        offset = pos
        while offset < size:
            block = f.read(min(1 << 20, size - offset))
            if not block:
                break
            count += block.count(b"\n")
            newline = block.rfind(b"\n")
            if newline >= 0:
                last_newline = offset + newline + 1
            offset += len(block)
    return count, last_newline


def elapsed_text(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def remaining_duration(duration: float | None, recorded: float) -> float | None:
    """Seconds left of a timed recording after recorded seconds; None when
    it runs until stopped. Never below zero."""
    if not duration:
        return None
    return max(0.0, duration - recorded)


class RecordScreen(FitsTerminal, Screen):
    """Runs gputaskman record. Pause ends the current record run cleanly
    (every finished sample is already in the file); Resume starts a new run
    that appends to the same file, for whatever time a timed recording has
    left. The same on every OS: no process is frozen."""

    # Scroll the box rather than letting the buttons fall off a short terminal
    BODY = "#record-box"
    BOX = None
    # Room for the live charts below the buttons
    BODY_MAX = 64

    BINDINGS = [
        Binding("p", "toggle_pause", "Pause / Resume"),
        Binding("space", "toggle_pause", "Pause / Resume", show=False),
        Binding("s", "stop", "Stop recording"),
        Binding("c", "toggle_charts", "Charts"),
        Binding("escape", "stop", "Stop", show=False),
    ]

    def __init__(self, runner: Gputaskman, path: Path, gpu: int, interval: float,
                 duration: float | None, system: bool, resuming: bool = False,
                 sessions: Path | None = None):
        super().__init__()
        self.runner = runner
        self.path = path
        self.gpu = gpu
        self.interval = interval
        self.duration = duration
        self.system = system
        # Continuing a recording saved earlier (Resume Recording)
        self.resuming = resuming
        # Where the recording's running totals are kept (None: not kept)
        self.sessions = sessions

        self.proc: subprocess.Popen | None = None
        self.stderr = tempfile.TemporaryFile()
        self.state = RECORDING
        self.samples = 0
        self.earlier_samples = 0
        self.pos = 0
        # Totals from earlier sessions that added to this file; this
        # session's own are counted below and added on top
        self.earlier = RecordingTotals()
        self.pauses = 0
        # Seconds spent recording (paused time left out) by finished runs;
        # the run going on now adds the time since run_started
        self.recorded = 0.0
        self.run_started = 0.0
        # Seconds spent paused by finished pauses; the pause going on now
        # adds the time since paused_at
        self.paused = 0.0
        self.paused_at = 0.0
        self.end_requested_at: float | None = None
        self.saved_at = 0.0
        # Recent readings for the live charts
        self.history = History()

    @property
    def finished(self) -> bool:
        return self.state == FINISHED

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll(id="record-box"):
            yield Static(id="record-title", classes="dialog-title")
            yield Static(id="record-status")
            yield ProgressBar(total=commands.expected_samples(self.interval, self.duration),
                              show_eta=False, id="record-progress")
            yield Static(
                "Samples are written as they are taken, so pausing or stopping keeps every one so far. "
                "Nothing is sampled while paused.",
                classes="hint",
            )
            with Horizontal(classes="buttons"):
                yield Button("Pause", id="pause", variant="warning")
                yield Button("Stop recording", id="stop", variant="error")
            yield Static("Live from the recording  (c hides)", id="record-charts-title")
            yield Static(id="record-charts")
        yield Footer()

    def on_mount(self) -> None:
        self.sub_title = "Recording"
        how_long = f"for {elapsed_text(self.duration)}" if self.duration else "until you stop it"
        verb = "Continuing" if self.resuming else "Recording"
        self.query_one("#record-title", Static).update(Text(
            f"{verb} GPU {self.gpu} every {commands.secs(self.interval)} s {how_long}\n{self.path}"
        ))
        if not self.duration:
            self.query_one("#record-progress").display = False

        self.path.parent.mkdir(parents=True, exist_ok=True)
        # record appends: count this session's lines apart from earlier ones
        if self.path.exists():
            self.pos = self.path.stat().st_size
            self.earlier_samples = count_new_samples(self.path, 0)[0]
        if self.earlier_samples:
            self.earlier = self._earlier_totals()
            # Resuming: the charts start with the recording's recent history
            self.history.add(parse_lines(tail_lines(self.path, self.history.readings.maxlen)))
        self._draw_charts()

        if self._start_run(self.duration):
            self.set_interval(0.5, self._poll)
            self._poll()

    def _earlier_totals(self) -> RecordingTotals:
        """What earlier sessions added up to: saved by gtm-pilot, or for a
        recording it never saved totals for, its samples times the interval
        (no pauses known)"""
        saved = load_recording_totals(self.sessions, self.path) if self.sessions else None
        return saved or RecordingTotals(recorded=self.earlier_samples * self.interval)

    # ---------- live charts ---------- #

    def _draw_charts(self) -> None:
        charts = self.query_one("#record-charts", Static)
        if charts.display:
            # The width the charts get inside the box (fall back before layout)
            width = charts.content_size.width or max(40, self.size.width - 12)
            charts.update(self.history.render(width))

    def on_resize(self) -> None:
        self.call_after_refresh(self._draw_charts)

    def action_toggle_charts(self) -> None:
        shown = not self.query_one("#record-charts").display
        self.query_one("#record-charts").display = shown
        self.query_one("#record-charts-title").display = shown
        if shown:
            self.call_after_refresh(self._draw_charts)
        self.fit_body()

    # ---------- one gputaskman record run ---------- #

    def _start_run(self, duration: float | None) -> bool:
        args = commands.record_args(self.path, self.gpu, self.interval, duration, self.system)
        try:
            # record prints its own start/stop lines; this screen replaces them
            self.proc = self.runner.start(*args, stdout=subprocess.DEVNULL, stderr=self.stderr)
        except OSError as exc:
            self._fail(f"Could not start gputaskman record: {exc}")
            return False

        self.state = RECORDING
        self.end_requested_at = None
        self.run_started = time.monotonic()
        return True

    def _end_run(self) -> None:
        """Ask the running record to finish, for a pause or a stop"""
        now = time.monotonic()
        self.end_requested_at = now
        self.recorded += now - self.run_started

        if sys.platform == "win32":
            # No Ctrl+C for a background process on Windows. record flushes
            # every sample as it goes, so ending it keeps all finished ones.
            self.proc.terminate()
        else:
            # Same as Ctrl+C: record finishes cleanly
            self.proc.send_signal(signal.SIGINT)

    def recorded_time(self) -> float:
        """This session's recording time, pauses left out"""
        if self.state == RECORDING:
            return self.recorded + time.monotonic() - self.run_started
        return self.recorded

    def paused_time(self) -> float:
        """This session's paused time, every pause together"""
        if self.state == PAUSED:
            return self.paused + time.monotonic() - self.paused_at
        return self.paused

    def totals(self) -> RecordingTotals:
        """The recording's totals: earlier sessions plus this one"""
        return RecordingTotals(
            recorded=self.earlier.recorded + self.recorded_time(),
            pauses=self.earlier.pauses + self.pauses,
            paused=self.earlier.paused + self.paused_time(),
        )

    def _save_totals(self) -> None:
        if self.sessions is not None and (self.samples or self.earlier_samples):
            save_recording_totals(self.sessions, self.path, self.totals())
        self.saved_at = time.monotonic()

    # ---------- polling ---------- #

    def _poll(self) -> None:
        if self.finished or self.proc is None:
            return

        lines, self.pos = read_new_lines(self.path, self.pos)
        if lines:
            self.samples += len(lines)
            self.query_one("#record-progress", ProgressBar).advance(len(lines))
            self.history.add(parse_lines(lines))
            self._draw_charts()

        self._show_status()
        if time.monotonic() - self.saved_at > SAVE_EVERY:
            self._save_totals()

        if self.state == PAUSED:
            return

        if self.proc.poll() is None:
            if self.end_requested_at and time.monotonic() - self.end_requested_at > STOP_GRACE:
                self.proc.kill()
            return

        # The record run has ended: by a pause, a stop, or its duration running out
        if self.state == PAUSING:
            self._paused()
        else:
            self._done()

    def _show_status(self) -> None:
        """State, then the recording's totals (earlier sessions included),
        which carry on from where they were rather than restarting"""
        state = {
            RECORDING: "Recording",
            PAUSING: "Pausing (finishing the current sample)",
            PAUSED: f"Paused (this pause: {elapsed_text(time.monotonic() - self.paused_at)})",
            STOPPING: "Stopping (finishing the current sample)",
        }.get(self.state, "")
        t = self.totals()
        pauses = "pause" if t.pauses == 1 else "pauses"
        lines = Text(state, style="bold yellow" if self.state in (PAUSING, PAUSED) else "bold")
        lines.append(
            f"\nsamples: {self.earlier_samples + self.samples}"
            f"   recorded: {elapsed_text(t.recorded)}"
            f"   paused: {elapsed_text(t.paused)} ({t.pauses} {pauses})"
        )
        if self.earlier_samples:
            lines.append(
                f"\n{self.samples} sample(s) this session, {self.earlier_samples} from before",
                style="dim",
            )
        self.query_one("#record-status", Static).update(lines)

    # ---------- pause / resume ---------- #

    @on(Button.Pressed, "#pause")
    def action_toggle_pause(self) -> None:
        if self.state == RECORDING and self.proc is not None:
            self.state = PAUSING
            self.pauses += 1
            self._end_run()
            self._set_pause_button("Pausing...", disabled=True)
            self._show_status()
        elif self.state == PAUSED:
            self._resume()

    def _paused(self) -> None:
        self.state = PAUSED
        self.paused_at = time.monotonic()
        self.sub_title = "Recording paused"
        self._set_pause_button("Resume", variant="success")
        self._show_status()
        self._save_totals()

    def _end_pause(self) -> None:
        """Add the pause that is ending to the paused total"""
        if self.state == PAUSED:
            self.paused += time.monotonic() - self.paused_at

    def _resume(self) -> None:
        left = remaining_duration(self.duration, self.recorded)
        if left is not None and left < min(self.interval, 1.0):
            # Nothing left of a timed recording: it is complete
            self._done()
            return

        self._end_pause()
        if self._start_run(left):
            self.sub_title = "Recording"
            self._set_pause_button("Pause", variant="warning")
            self._show_status()

    def _set_pause_button(self, label: str, variant: str | None = None, disabled: bool = False) -> None:
        button = self.query_one("#pause", Button)
        button.label = label
        if variant:
            button.variant = variant
        button.disabled = disabled

    # ---------- stop ---------- #

    @on(Button.Pressed, "#stop")
    def action_stop(self) -> None:
        if self.finished:
            self.dismiss()  # the button reads "Back to menu" by now
            return
        if self.proc is None or self.state == STOPPING:
            return

        self.query_one("#stop", Button).disabled = True
        self.query_one("#pause", Button).disabled = True

        if self.state == PAUSED:
            self._done()  # nothing running: finish now
        elif self.state == PAUSING:
            self.state = STOPPING  # already ending: finish once it has
        else:
            self.state = STOPPING
            self._end_run()

    def _done(self) -> None:
        asked_to_end = self.end_requested_at is not None
        self._end_pause()  # stopped while paused: that pause counts too
        self.state = FINISHED
        new, self.pos = count_new_samples(self.path, self.pos)
        self.samples += new
        self._save_totals()

        if self.proc.returncode != 0 and not asked_to_end:
            self.stderr.seek(0)
            message = self.stderr.read().decode("utf-8", "replace").strip()
            self._fail(message or f"gputaskman record exited with {self.proc.returncode}")
            return

        if self.samples == 0:
            self._fail("Recording ended before any sample was written.")
            return

        runner, path = self.runner, self.path

        def summary(width: int) -> Result:
            return runner.capture(*commands.summary_args(path), columns=width)

        t = self.totals()
        intro = f"Recorded {self.samples} sample(s) to {path}"
        if self.earlier_samples:
            intro += f"\n{self.earlier_samples + self.samples} sample(s) in the file in all"
        intro += f"\nRecorded for {elapsed_text(t.recorded)} in all"
        if t.pauses:
            intro += (f", paused {t.pauses} time(s) for {elapsed_text(t.paused)} "
                      "(nothing was sampled while paused)")
        intro += "\nTo add to it later: Resume Recording (e) on the menu."

        if runner.supports("summary"):
            self.app.switch_screen(OutputScreen("Recording summary", summary, intro=intro))
        else:
            self.app.switch_screen(OutputScreen(
                "Recording saved",
                lambda _w: Result(0, f"{intro}\n\nThis gputaskman has no summary command yet; "
                                     "update it to summarize recordings.", ""),
            ))

    def _fail(self, message: str) -> None:
        self.state = FINISHED
        self.query_one("#record-status", Static).update(Text(message, style="bold red"))
        self.query_one("#pause", Button).display = False
        button = self.query_one("#stop", Button)
        button.label = "Back to menu"
        button.variant = "default"
        button.disabled = False

    def on_unmount(self) -> None:
        # Leaving the app mid-recording: don't leave record running unseen,
        # and keep the totals so far for a later Resume Recording
        if not self.finished:
            if self.state == RECORDING:
                self.recorded += time.monotonic() - self.run_started
            self._end_pause()
            self.state = FINISHED
            self._save_totals()
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
        self.stderr.close()
