"""Optional, synchronous observations of the current workflow.

The callback is scoped to the caller's context. Library calls need no listener,
and a nested operation (including an injected archive client) uses the same one.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from .models import Exposure, SelectedProduct


@dataclass(frozen=True)
class Activity:
    name: str
    detail: str = ""


@dataclass(frozen=True)
class Branch:
    """The exposure or complete association group being reduced."""

    exposures: tuple[Exposure, ...]
    endpoint: str
    detector: str | None = None


@dataclass(frozen=True)
class Member:
    """Current segment or group input. Clear it for branch-wide work."""

    selected: SelectedProduct | None = None
    index: int = 0
    total: int = 0


@dataclass(frozen=True)
class Reused:
    operation: str


@dataclass(frozen=True)
class BatchProgress:
    total: int
    completed: int = 0
    failed: int = 0
    unattempted: int = 0
    reused: int = 0


Event = Activity | Branch | Member | Reused | BatchProgress
_listener: ContextVar[Callable[[Event], None] | None] = ContextVar("progress", default=None)


def counted(count: int, singular: str, plural: str | None = None) -> str:
    noun = singular if count == 1 else plural or f"{singular}s"
    return f"{count} {noun}"


@contextmanager
def observe(listener: Callable[[Event], None]) -> Iterator[None]:
    """Subscribe for the duration of a workflow, including exceptional exits."""
    token = _listener.set(listener)
    try:
        yield
    finally:
        _listener.reset(token)


def report(event: Event) -> None:
    listener = _listener.get()
    if listener is not None:
        try:
            listener(event)
        except Exception:  # noqa: BLE001 - a failed observer must not affect the workflow.
            _listener.set(None)
