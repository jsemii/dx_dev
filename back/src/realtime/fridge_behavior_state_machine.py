"""Combine debounced refrigerator door state with stable CSI activity state."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


IDLE = "IDLE"
DOOR_OPEN_OBSERVING = "DOOR_OPEN_OBSERVING"
NORMAL_WAITING_ACTIVITY = "NORMAL_WAITING_ACTIVITY"
GUIDANCE_REQUIRED = "GUIDANCE_REQUIRED"
WAITING_RESPONSE = "WAITING_RESPONSE"
COMPLETED = "COMPLETED"
UNANSWERED = "UNANSWERED"


@dataclass(frozen=True)
class FridgeBehaviorConfig:
    door_open_timeout_seconds: float = 10.0
    no_movement_confirm_seconds: float = 5.0
    normal_activity_window_seconds: float = 15.0
    response_timeout_seconds: float = 30.0


class FridgeBehaviorStateMachine:
    def __init__(self, config: FridgeBehaviorConfig | None = None):
        self.config = config or FridgeBehaviorConfig()
        self.state = IDLE
        self.door_state: str | None = None
        self.behavior_state: str | None = None
        self.last_input_time: float | None = None
        self.diagnostics = {
            "ignored_out_of_order": 0,
            "ignored_duplicate_door": 0,
            "ignored_unknown_behavior": 0,
            "ignored_guidance_played": 0,
        }
        self._reset_scenario_fields()

    def _reset_scenario_fields(self) -> None:
        self.door_open_at: float | None = None
        self.door_open_event_time: datetime | None = None
        self.door_close_at: float | None = None
        self.door_close_event_time: datetime | None = None
        self.no_movement_since: float | None = None
        self.guidance_at: float | None = None
        self.guidance_played_at: float | None = None
        self.response_closed = False
        self.response_active = False
        self.response_behavior_time: datetime | None = None

    def _accept_time(self, at: float) -> bool:
        if self.last_input_time is not None and at < self.last_input_time:
            self.diagnostics["ignored_out_of_order"] += 1
            return False
        self.last_input_time = at
        return True

    def initialize_door(self, state: str, at: float) -> None:
        """Record restart state without treating it as a physical door edge."""
        if state not in {"OPEN", "CLOSED"}:
            raise ValueError("door state must be OPEN or CLOSED")
        if not self._accept_time(at):
            return
        self.door_state = state

    def handle_door(
        self, state: str, at: float, event_time: datetime
    ) -> list[dict[str, Any]]:
        if state not in {"OPEN", "CLOSED"}:
            raise ValueError("door state must be OPEN or CLOSED")
        if not self._accept_time(at):
            return []
        if state == self.door_state:
            self.diagnostics["ignored_duplicate_door"] += 1
            return []
        self.door_state = state

        if state == "OPEN" and self.state in {IDLE, COMPLETED, UNANSWERED}:
            self._reset_scenario_fields()
            self.state = DOOR_OPEN_OBSERVING
            self.door_open_at = at
            self.door_open_event_time = event_time
            if self.behavior_state == "NO_MOVEMENT":
                # A stable no-movement state may predate the door edge. Count it
                # only from this new scenario's OPEN, never from the old event.
                self.no_movement_since = at
            return []

        if state == "CLOSED" and self.state == DOOR_OPEN_OBSERVING:
            assert self.door_open_at is not None
            if at > self.door_open_at + self.config.door_open_timeout_seconds:
                self.state = IDLE
                self._reset_scenario_fields()
                return []
            self.door_close_at = at
            self.door_close_event_time = event_time
            self.state = NORMAL_WAITING_ACTIVITY
            return []

        if state == "CLOSED" and self.state == WAITING_RESPONSE:
            if self.guidance_played_at is not None and at > self.guidance_played_at:
                self.response_closed = True
            return self._complete_if_ready(event_time)
        return []

    def handle_behavior(
        self,
        state: str,
        at: float,
        event_time: datetime,
        confidence: float | None = None,
    ) -> list[dict[str, Any]]:
        if state not in {"ACTIVE", "NO_MOVEMENT", "UNKNOWN"}:
            raise ValueError("invalid behavior state")
        if not self._accept_time(at):
            return []
        self.behavior_state = state
        if state == "UNKNOWN":
            self.no_movement_since = None
            self.diagnostics["ignored_unknown_behavior"] += 1
            return []
        if state == "NO_MOVEMENT":
            if self.no_movement_since is None:
                self.no_movement_since = at
            return []
        self.no_movement_since = None

        if self.state == NORMAL_WAITING_ACTIVITY:
            assert self.door_close_at is not None
            if at <= self.door_close_at + self.config.normal_activity_window_seconds:
                event = {
                    "type": "NORMAL_BEHAVIOR_CONFIRMED",
                    "context": "REFRIGERATOR_MEAL_PREPARATION",
                    "door_open_event_time": self.door_open_event_time.isoformat(),
                    "door_close_event_time": self.door_close_event_time.isoformat(),
                    "behavior_event_time": event_time.isoformat(),
                    "behavior_state": "ACTIVE",
                }
                self.state = IDLE
                self._reset_scenario_fields()
                return [event]

        if self.state == WAITING_RESPONSE:
            if self.guidance_played_at is not None and at > self.guidance_played_at:
                self.response_active = True
                self.response_behavior_time = event_time
            return self._complete_if_ready(event_time)
        return []

    def handle_guidance_played(
        self, at: float, event_time: datetime
    ) -> list[dict[str, Any]]:
        if not self._accept_time(at):
            return []
        if self.state != GUIDANCE_REQUIRED:
            self.diagnostics["ignored_guidance_played"] += 1
            return []
        self.state = WAITING_RESPONSE
        self.guidance_played_at = at
        self.response_closed = False
        self.response_active = False
        self.response_behavior_time = None
        return []

    def tick(self, at: float, event_time: datetime) -> list[dict[str, Any]]:
        if not self._accept_time(at):
            return []
        if self.state == DOOR_OPEN_OBSERVING:
            assert self.door_open_at is not None
            open_long_enough = (
                at - self.door_open_at >= self.config.door_open_timeout_seconds
            )
            no_movement_long_enough = (
                self.no_movement_since is not None
                and at - self.no_movement_since
                >= self.config.no_movement_confirm_seconds
            )
            if open_long_enough and no_movement_long_enough:
                self.state = GUIDANCE_REQUIRED
                self.guidance_at = at
                return [
                    {
                        "type": "GUIDANCE_REQUIRED",
                        "care_type": "MEAL",
                        "location": "주방",
                        "reason": "REFRIGERATOR_OPEN_WITH_NO_MOVEMENT",
                        "trigger_event_time": event_time.isoformat(),
                        "door_state": "OPEN",
                        "behavior_state": "NO_MOVEMENT",
                    }
                ]
        elif self.state == NORMAL_WAITING_ACTIVITY:
            assert self.door_close_at is not None
            if at > self.door_close_at + self.config.normal_activity_window_seconds:
                self.state = IDLE
                self._reset_scenario_fields()
        elif self.state == WAITING_RESPONSE:
            assert self.guidance_played_at is not None
            if at >= self.guidance_played_at + self.config.response_timeout_seconds:
                self.state = UNANSWERED
                return [
                    {
                        "type": "CARE_RESPONSE_TIMEOUT",
                        "care_type": "MEAL",
                        "location": "주방",
                        "result": "UNANSWERED",
                        "event_time": event_time.isoformat(),
                    }
                ]
        return []

    def _complete_if_ready(self, event_time: datetime) -> list[dict[str, Any]]:
        if self.state != WAITING_RESPONSE:
            return []
        if not (self.response_closed and self.response_active):
            return []
        self.state = COMPLETED
        return [
            {
                "type": "CARE_RESPONSE_CONFIRMED",
                "care_type": "MEAL",
                "location": "주방",
                "derived_behavior_type": "식사 준비",
                "response_behavior_state": "ACTIVE",
                "door_state": "CLOSED",
                "event_time": event_time.isoformat(),
            }
        ]
