"""Debounce refrigerator door edges without inventing an initial event."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any


DOOR_STATE_BY_RAW = {0: "CLOSED", 1: "OPEN"}


@dataclass(frozen=True)
class DoorStateChange:
    state: str
    monotonic_time: float
    event_time: datetime

    def as_event(self) -> dict[str, Any]:
        return {
            "type": "DOOR_STATE_CHANGED",
            "state": self.state,
            "event_time": self.event_time.isoformat(),
        }


class DoorDebouncer:
    def __init__(self, debounce_ms: int = 500, reverse_guard_ms: int = 1000):
        if debounce_ms < 0 or reverse_guard_ms < 0:
            raise ValueError("debounce durations must be non-negative")
        self.debounce_seconds = debounce_ms / 1000.0
        self.reverse_guard_seconds = reverse_guard_ms / 1000.0
        self.confirmed_state: str | None = None
        self.pending_state: str | None = None
        self.pending_since: float | None = None
        self.pending_event_time: datetime | None = None
        self.last_input_time: float | None = None
        self.last_confirmed_time: float | None = None
        self.diagnostics = {
            "raw_inputs": 0,
            "confirmed_transitions": 0,
            "repeated_same_state": 0,
            "bounce_candidates": 0,
            "ignored_out_of_order": 0,
            "cancelled_pending_transitions": 0,
        }

    def input_raw(
        self, raw_state: int, monotonic_time: float, event_time: datetime
    ) -> DoorStateChange | None:
        if raw_state not in DOOR_STATE_BY_RAW:
            raise ValueError("door raw state must be 0 or 1")
        if self.last_input_time is not None and monotonic_time < self.last_input_time:
            self.diagnostics["ignored_out_of_order"] += 1
            return None
        self.last_input_time = monotonic_time
        self.diagnostics["raw_inputs"] += 1
        state = DOOR_STATE_BY_RAW[raw_state]

        if self.confirmed_state is None:
            self.confirmed_state = state
            self.last_confirmed_time = monotonic_time
            self.pending_state = None
            return None
        if state == self.confirmed_state:
            self.diagnostics["repeated_same_state"] += 1
            if self.pending_state is not None:
                self.diagnostics["cancelled_pending_transitions"] += 1
                self.diagnostics["bounce_candidates"] += 1
            self._clear_pending()
            return None
        if state == self.pending_state:
            return self.advance(monotonic_time, event_time)

        self.pending_state = state
        self.pending_since = monotonic_time
        self.pending_event_time = event_time
        if (
            self.last_confirmed_time is not None
            and monotonic_time - self.last_confirmed_time
            < self.reverse_guard_seconds
        ):
            self.diagnostics["bounce_candidates"] += 1
        return self.advance(monotonic_time, event_time)

    def advance(
        self, monotonic_time: float, event_time: datetime
    ) -> DoorStateChange | None:
        if self.pending_state is None or self.pending_since is None:
            return None
        ready_time = self.pending_since + self.debounce_seconds
        if self.last_confirmed_time is not None:
            ready_time = max(
                ready_time, self.last_confirmed_time + self.reverse_guard_seconds
            )
        if monotonic_time < ready_time:
            return None
        event_base = self.pending_event_time or event_time
        confirmed_event_time = event_base + timedelta(
            seconds=max(0.0, ready_time - self.pending_since)
        )
        change = DoorStateChange(
            state=self.pending_state,
            monotonic_time=ready_time,
            event_time=confirmed_event_time,
        )
        self.confirmed_state = self.pending_state
        self.last_confirmed_time = ready_time
        self.diagnostics["confirmed_transitions"] += 1
        self._clear_pending()
        return change

    def _clear_pending(self) -> None:
        self.pending_state = None
        self.pending_since = None
        self.pending_event_time = None
