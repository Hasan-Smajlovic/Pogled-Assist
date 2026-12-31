from __future__ import annotations

import itertools
import time


def freeze_monotonic(monkeypatch, start: float) -> list[float]:
    """Freeze ``time.monotonic`` for the whole process at a test-controlled value.

    Gaze tests compare timestamps taken by several modules (provider, controller,
    windows), so the clock is shared on purpose. Qt timers of unrelated widgets
    also read it until teardown, so the fake must never raise or run out.
    """
    now = [start]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    return now


def slow_monotonic(monkeypatch, delay: float) -> None:
    """Make every ``time.monotonic`` reading ``delay`` seconds later than the last.

    Simulates a much slower machine. The clock still only moves forward and never
    runs out, so threads and Qt timers that share it stay safe.
    """
    monotonic, reads = time.monotonic, itertools.count()
    monkeypatch.setattr(time, "monotonic", lambda: monotonic() + delay * next(reads))
