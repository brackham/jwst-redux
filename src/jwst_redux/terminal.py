"""Transient CLI progress on stderr, kept separate from pipeline diagnostics."""

from __future__ import annotations

import os
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from typing import TextIO

from rich.console import Console, Group
from rich.live_render import LiveRender
from rich.spinner import Spinner
from rich.text import Text

from .modes import observing_mode_for
from .pipeline.runner import redirect_console
from .progress import Activity, BatchProgress, Branch, Event, Member, Reused, observe
from .security import redact
from .workspace_paths import display_target


def _elapsed(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def _line(value: str, style: str = "") -> Text:
    # Archive labels are untrusted plain text, including newlines and escapes.
    label = "".join(c if c.isprintable() else " " for c in redact(value))
    return Text(label, style=style, no_wrap=True, overflow="ellipsis")


def _identity(branch: Branch, member: Member, width: int) -> list[Text]:
    exposure = member.selected.exposure if member.selected else branch.exposures[0]
    mode = observing_mode_for(exposure)
    program = exposure.program_id or ""
    proposal = str(exposure.metadata.get("proposal_type") or "Program").upper()
    hierarchy = (
        f"{proposal} {program.lstrip('0')} · Obs {exposure.observation_id}"
        f" · Visit {exposure.visit_number}"
    )
    target = display_target(branch.exposures)
    optics = "/".join(getattr(exposure, key) or "" for key in mode.optical_fields)
    detector = member.selected.product.detector if member.selected else branch.detector
    if not detector and mode.execution_scope != "group":
        detector = exposure.detector
    configuration = f"{mode.label} · {optics.replace(';', '/')}"
    lines = [_line(hierarchy, "bold")]
    if target:
        if width < 48:
            lines.append(_line(target))
        else:
            lines[0].append(_line(f" · {target}"))
    lines.append(_line(configuration, "cyan"))
    if mode.execution_scope == "group" and not member.selected:
        scope = f"Group · {len(branch.exposures)} exposures"
    else:
        identifier = exposure.exposure_id or ""
        scope = f"Exposure {identifier}"
        if len(scope) + (len(detector) + 3 if detector else 0) > width:
            scope = identifier
    if detector:
        scope = f"{detector} · {scope}"
    if member.selected:
        noun = "Segment" if member.selected.product.segment_number is not None else "Input"
        count = f"{noun} {member.index}/{member.total}"
        if len(scope) + len(count) + 3 > width:
            lines.append(_line(scope))
            scope = count
        else:
            scope += f" · {count}"
    lines.append(_line(scope))
    return lines


def _counts(batch: BatchProgress) -> str:
    counts = f"{batch.completed - batch.failed} succeeded"
    if batch.reused:
        counts += f" ({batch.reused} reused)"
    counts += f" · {batch.failed} failed"
    if batch.unattempted:
        counts += f" · {batch.unattempted} unattempted"
    return counts


class Display:
    """Reduce events to a bounded view. Timers advance independently of the caller."""

    def __init__(self, started: float):
        self.started = self.since = started
        self.spinner = Spinner("dots", style="cyan", speed=0.32)
        self.activity = Activity("Preparing")
        self.batch: BatchProgress | None = None
        self.branch: Branch | None = None
        self.member = Member()
        self.reused: Counter[str] = Counter()

    def update(self, event: Event, now: float) -> None:
        if isinstance(event, BatchProgress):
            self.batch = event
            self.branch = None
            self.reused.clear()
            if event.unattempted:
                self.activity = Activity("Stopped after failure")
            elif event.completed == event.total:
                self.activity = Activity("Batch finished")
            else:
                self.activity = Activity("Preparing branch")
            self.since = now
        elif isinstance(event, Branch):
            self.branch = event
            self.member = Member()
            self.reused.clear()
        elif isinstance(event, Member):
            self.member = event
            self.reused.clear()
            self.activity = Activity("Preparing input" if event.selected else "Checking products")
            self.since = now
        elif isinstance(event, Reused):
            self.reused[event.operation] += 1
            self.activity = Activity("Reused", event.operation)
            self.since = now
        else:
            self.activity = event
            self.since = now

    def render(self, now: float, width: int) -> Group:
        lines = []
        if self.batch:
            batch = self.batch
            count = f"{batch.completed}/{batch.total} branches complete"
            lines.append(_line(count, "bold"))
            lines.append(_line(_counts(batch), "yellow" if batch.failed else "dim"))
        if self.branch:
            lines.extend(_identity(self.branch, self.member, width))
        if self.reused and self.activity.name != "Reused":
            items = [f"{n} × {name}" if n > 1 else name for name, n in self.reused.items()]
            lines.append(_line("Reused · " + " · ".join(items), "green"))
        activity = self.activity
        row = _line("", "bold")
        row.append(self.spinner.render(now))
        row.append(" " + _elapsed(now - self.since) + "  ", style="cyan")
        row.append(_line(activity.name))
        if activity.detail:
            if row.cell_len + len(activity.detail) + 3 > width:
                lines.append(row)
                row = _line("  " + activity.detail, "dim")
            else:
                row.append(_line(" · " + activity.detail, "dim"))
        lines.append(row)
        if self.branch or self.batch:
            footer = f"Overall {_elapsed(now - self.started)}"
            if self.branch:
                footer += f" · Through Stage {self.branch.endpoint[-1]}"
            lines.append(_line(footer, "dim"))
        return Group(*lines)


class _Stream:
    """Keep each diagnostic on its original stream and above the live region."""

    def __init__(self, terminal: TextIO, live: _Live | None):
        self.terminal = terminal
        self.live = live

    def __getattr__(self, name):
        return getattr(self.terminal, name)

    def isatty(self) -> bool:
        # Suppress nested Astropy progress without changing Astroquery's
        # streaming download path (verbose=False can buffer the entire file).
        return False

    def write(self, text: str) -> int:
        if not self.live or not text:
            return self.terminal.write(text)
        with self.live.lock:
            self.live.clear()
            self.live.partial_line = not text.endswith("\n")
            return self.terminal.write(text)


class _Live:
    """Serialize refreshes with the pipeline tee, including pre-bound loggers.

    Use Rich's live region directly. A burst of log lines clears it just once,
    and the refresh loop repaints it without routing stdout through stderr.
    """

    def __init__(self, console: Console, started: float):
        self.console = console
        self.display = Display(started)
        self.region = LiveRender("", vertical_overflow="crop")
        self.lock = threading.RLock()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._refresh, daemon=True)
        self.visible = self.partial_line = False
        self.last_draw = None
        self.phases: set[str] = set()

    def clear(self) -> None:
        if self.visible:
            self.visible = False
            with suppress(Exception):
                self.console.control(self.region.position_cursor())

    def draw(self, now: float) -> None:
        if self.done.is_set():
            return
        try:
            self.region.set_renderable(self.display.render(now, self.console.width))
            with self.console:
                # Some libraries flush an unterminated message before blocking.
                if self.partial_line:
                    self.console.line()
                    self.partial_line = False
                self.clear()
                self.console.print(self.region, end="")
            self.visible = True
            self.last_draw = now
        except Exception:  # noqa: BLE001 - disable animation if rendering fails.
            self.done.set()
            self.clear()
            with suppress(Exception):
                self.console.show_cursor(True)

    def update(self, event: Event) -> None:
        with self.lock:
            now = time.monotonic()
            first_phase = (
                isinstance(event, Activity)
                and not self.display.branch
                and not self.display.batch
                and event.name not in self.phases
            )
            if first_phase:
                self.phases.add(event.name)
            self.display.update(event, now)
            # Show the first request synchronously. Coalesce fast inner loops.
            if first_phase or self.last_draw is None or now - self.last_draw >= 0.2:
                self.draw(now)

    def _refresh(self) -> None:
        while not self.done.wait(0.25):
            with self.lock:
                self.draw(time.monotonic())

    def stop(self) -> None:
        self.done.set()
        if self.thread.is_alive():
            self.thread.join()
        self.clear()
        self.console.show_cursor(True)


def _interactive() -> bool:
    return (
        sys.stdout.isatty()
        and sys.stderr.isatty()
        and not any(os.environ.get(key) for key in ("CI", "GITHUB_ACTIONS", "BUILD_NUMBER"))
        and os.environ.get("TERM", "").lower() not in {"dumb", "unknown"}
    )


@contextmanager
def terminal_progress(disabled: bool, *, started: float | None = None) -> Iterator[None]:
    """Fail open on display errors, never catching exceptions from the command."""
    stack = ExitStack()
    try:
        live = None
        try:
            if not disabled and _interactive():
                console = Console(file=sys.stderr)
                if console.is_interactive and not console.is_jupyter:
                    live = _Live(console, started if started is not None else time.monotonic())
                    stack.callback(live.stop)
                    console.show_cursor(False)
                    live.thread.start()
                    stack.enter_context(observe(live.update))
            if live or sys.stdout.isatty():
                stack.enter_context(
                    redirect_console(_Stream(sys.stdout, live), _Stream(sys.stderr, live))
                )
        except Exception:  # noqa: BLE001 - a broken terminal must not block work.
            with suppress(Exception):
                stack.close()
        yield
    except KeyboardInterrupt:
        with suppress(Exception):
            stack.close()
            print("Interrupted.", file=sys.stderr)
        raise
    finally:
        with suppress(Exception):
            stack.close()
