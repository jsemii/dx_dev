#!/usr/bin/env python3
"""Own the ESP serial port and coordinate debounced door/CSI care events.

Only this process opens the serial device.  Observation commands arrive over a
loopback-only HTTP control endpoint and confirmed events are sent to the
separate authenticated sensor ingest API.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import uuid
from zoneinfo import ZoneInfo

import joblib


SRC_ROOT = Path(__file__).resolve().parents[1]
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from collect_csi import CSIParseError, parse_csi_line, parse_door_event_line  # noqa: E402
from realtime.csi_behavior_runtime import (  # noqa: E402
    RuntimePacketError,
    StreamingBehaviorInference,
    validate_packet_fields,
)
KST = ZoneInfo("Asia/Seoul")
DEFAULT_MODEL = (
    Path(__file__).resolve().parents[2]
    / "models"
    / "behavior"
    / "home23_activity_binary_v1.joblib"
)
MAX_CONTROL_BODY = 4096
SENSOR_MEAL_GUIDANCE_TEXT = "엄마~~ 반찬꺼내먹어~~"


class GatewayError(Exception):
    """Safe gateway/control error."""


class IngestRequestError(GatewayError):
    """The internal ingest API rejected or could not accept an event."""


class GuidancePlaybackError(GatewayError):
    """Voice generation or confirmed Player playback failed safely."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class GatewayConfig:
    home_id: str = "home_23"
    sensor_id: str = "csi-home23-kitchen-01"
    location: str = "주방"
    open_stable_ms: int = 500
    close_stable_ms: int = 1000
    rearm_closed_ms: int = 2000
    episode_cooldown_seconds: float = 15.0
    observe_seconds: float = 5.0
    warmup_seconds: float = 2.0
    no_movement_ratio: float = 0.7
    min_valid_windows: int = 3
    recent_open_seconds: float = 120.0
    response_timeout_seconds: float = 300.0
    door_open_guidance_seconds: float = 7.0
    auto_observe_on_open: bool = False

    def __post_init__(self) -> None:
        if min(self.open_stable_ms, self.close_stable_ms, self.rearm_closed_ms) < 0:
            raise ValueError("door stable timing must be non-negative")
        if self.episode_cooldown_seconds < 0:
            raise ValueError("door cooldown must be non-negative")
        if self.observe_seconds <= 0 or self.warmup_seconds < 0:
            raise ValueError("observation timing is invalid")
        if not 0 <= self.no_movement_ratio <= 1:
            raise ValueError("no_movement_ratio must be between 0 and 1")
        if self.min_valid_windows < 1:
            raise ValueError("min_valid_windows must be positive")
        if self.door_open_guidance_seconds <= 0:
            raise ValueError("door_open_guidance_seconds must be positive")
        if self.response_timeout_seconds <= 0:
            raise ValueError("response_timeout_seconds must be positive")


@dataclass
class ObservationWindow:
    mode: str
    started_at: float
    valid_from: float
    deadline: float
    observe_seconds: float
    warmup_seconds: float
    no_movement_ratio: float
    trigger_event: dict[str, Any] | None
    no_movement: int = 0
    active: int = 0
    unknown: int = 0

    def add(self, state: str, at: float) -> None:
        if at < self.valid_from or at > self.deadline:
            return
        if state == "NO_MOVEMENT":
            self.no_movement += 1
        elif state == "ACTIVE":
            self.active += 1
        else:
            self.unknown += 1

    @property
    def valid_windows(self) -> int:
        return self.no_movement + self.active

    @property
    def ratio(self) -> float:
        return self.no_movement / self.valid_windows if self.valid_windows else 0.0


class DoorEpisodeTracker:
    """Group noisy raw transitions into one physical refrigerator episode."""

    BOOT_WAIT_CLOSED = "BOOT_WAIT_CLOSED"
    READY = "READY"
    OPEN_PENDING = "OPEN_PENDING"
    EPISODE_OPEN = "EPISODE_OPEN"
    CLOSE_PENDING = "CLOSE_PENDING"
    COOLDOWN = "COOLDOWN"
    REARM_WAIT_CLOSED = "REARM_WAIT_CLOSED"

    def __init__(
        self,
        open_stable_ms: int,
        close_stable_ms: int,
        rearm_closed_ms: int,
        episode_cooldown_seconds: float,
    ):
        self.open_stable_seconds = open_stable_ms / 1000.0
        self.close_stable_seconds = close_stable_ms / 1000.0
        self.rearm_closed_seconds = rearm_closed_ms / 1000.0
        self.episode_cooldown_seconds = episode_cooldown_seconds
        self.state = self.BOOT_WAIT_CLOSED
        self.sensor_ready = False
        self.confirmed_state: str | None = None
        self.raw_state: str | None = None
        self.raw_since: float | None = None
        self.raw_event_time: datetime | None = None
        self.last_input_time: float | None = None
        self.episode_id: str | None = None
        self.latest_open: dict[str, Any] | None = None
        self.cooldown_until: float | None = None
        self.diagnostics = {
            "raw_inputs": 0,
            "repeated_raw": 0,
            "ignored_out_of_order": 0,
            "cancelled_open_candidates": 0,
            "cancelled_close_candidates": 0,
            "ignored_during_episode": 0,
            "ignored_during_cooldown": 0,
            "confirmed_transitions": 0,
            "completed_episodes": 0,
            "ready_transitions": 0,
        }

    def input_raw(
        self, raw: int, at: float, event_time: datetime
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if self.last_input_time is not None and at < self.last_input_time:
            self.diagnostics["ignored_out_of_order"] += 1
            return [], []
        self.last_input_time = at
        self.diagnostics["raw_inputs"] += 1
        state = "OPEN" if raw == 1 else "CLOSED" if raw == 0 else None
        if state is None:
            raise ValueError("door raw state must be 0 or 1")
        diagnostics: list[dict[str, Any]] = [
            {
                "type": "RAW_DOOR_INPUT",
                "raw": raw,
                "event_time": event_time.isoformat(),
                "episode_state": self.state,
            }
        ]
        if state == self.raw_state:
            self.diagnostics["repeated_raw"] += 1
            return self.advance(at, event_time, diagnostics=diagnostics)

        previous_raw = self.raw_state
        self.raw_state = state
        self.raw_since = at
        self.raw_event_time = event_time

        if self.state == self.OPEN_PENDING and state == "CLOSED":
            self.state = self.READY
            self.diagnostics["cancelled_open_candidates"] += 1
        elif self.state == self.CLOSE_PENDING and state == "OPEN":
            self.state = self.EPISODE_OPEN
            self.diagnostics["cancelled_close_candidates"] += 1
        elif self.state == self.READY and state == "OPEN":
            self.state = self.OPEN_PENDING
        elif self.state == self.EPISODE_OPEN and state == "CLOSED":
            self.state = self.CLOSE_PENDING
        elif self.state in {self.EPISODE_OPEN, self.CLOSE_PENDING}:
            self.diagnostics["ignored_during_episode"] += 1
        elif self.state in {self.COOLDOWN, self.REARM_WAIT_CLOSED}:
            self.diagnostics["ignored_during_cooldown"] += 1
        elif self.state == self.BOOT_WAIT_CLOSED and previous_raw is None:
            diagnostics.append({
                "type": "SENSOR_WAITING_FOR_STABLE_CLOSED",
                "state": state,
            })
        return self.advance(at, event_time, diagnostics=diagnostics)

    def advance(
        self,
        at: float,
        event_time: datetime,
        *,
        diagnostics: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        output = diagnostics if diagnostics is not None else []
        events: list[dict[str, Any]] = []
        if self.state == self.BOOT_WAIT_CLOSED:
            if self._stable_for(at, "CLOSED", self.rearm_closed_seconds):
                self._become_ready(output, "INITIAL_CLOSED_STABLE")
            return events, output

        if self.state == self.OPEN_PENDING and self._stable_for(
            at, "OPEN", self.open_stable_seconds
        ):
            confirmed_at = self.raw_since + self.open_stable_seconds
            event_time_at_confirmation = self._stable_event_time(self.open_stable_seconds)
            self.episode_id = str(uuid.uuid4())
            event = self._event("OPEN", confirmed_at, event_time_at_confirmation)
            self.latest_open = event
            self.confirmed_state = "OPEN"
            self.state = self.EPISODE_OPEN
            self.diagnostics["confirmed_transitions"] += 1
            events.append(event)
            output.append({"type": "DOOR_EPISODE_STARTED", "episode_id": self.episode_id})
            return events, output

        if self.state == self.CLOSE_PENDING and self._stable_for(
            at, "CLOSED", self.close_stable_seconds
        ):
            confirmed_at = self.raw_since + self.close_stable_seconds
            event_time_at_confirmation = self._stable_event_time(self.close_stable_seconds)
            event = self._event("CLOSED", confirmed_at, event_time_at_confirmation)
            events.append(event)
            self.confirmed_state = "CLOSED"
            self.sensor_ready = False
            self.cooldown_until = confirmed_at + self.episode_cooldown_seconds
            completed_episode = self.episode_id
            self.episode_id = None
            self.state = self.COOLDOWN
            self.diagnostics["confirmed_transitions"] += 1
            self.diagnostics["completed_episodes"] += 1
            output.append({
                "type": "DOOR_EPISODE_COMPLETED",
                "episode_id": completed_episode,
                "cooldown_seconds": self.episode_cooldown_seconds,
            })
            return events, output

        if self.state == self.COOLDOWN and self.cooldown_until is not None and at >= self.cooldown_until:
            self.state = self.REARM_WAIT_CLOSED
            output.append({"type": "DOOR_EPISODE_COOLDOWN_ENDED"})

        if self.state == self.REARM_WAIT_CLOSED and self.raw_state == "CLOSED":
            stable_from = max(self.raw_since or at, self.cooldown_until or at)
            if at - stable_from >= self.rearm_closed_seconds:
                self._become_ready(output, "REARM_CLOSED_STABLE")
        return events, output

    def _stable_for(self, at: float, expected: str, seconds: float) -> bool:
        return (
            self.raw_state == expected
            and self.raw_since is not None
            and at - self.raw_since >= seconds
        )

    def release_cooldown_after_cancelled_guidance(self, at: float) -> bool:
        if self.state != self.COOLDOWN or self.cooldown_until is None:
            return False
        self.cooldown_until = min(self.cooldown_until, at)
        return True

    def _stable_event_time(self, seconds: float) -> datetime:
        assert self.raw_event_time is not None
        return self.raw_event_time + timedelta(seconds=seconds)

    def _event(self, state: str, at: float, event_time: datetime) -> dict[str, Any]:
        assert self.episode_id is not None
        return {
            "event_id": str(uuid.uuid4()),
            "episode_id": self.episode_id,
            "state": state,
            "event_time": event_time.astimezone(KST).isoformat(timespec="milliseconds"),
            "monotonic_time": at,
        }

    def _become_ready(self, diagnostics: list[dict[str, Any]], reason: str) -> None:
        self.state = self.READY
        self.sensor_ready = True
        self.confirmed_state = "CLOSED"
        self.episode_id = None
        self.latest_open = None
        self.cooldown_until = None
        self.diagnostics["ready_transitions"] += 1
        diagnostics.append({"type": "SENSOR_READY", "state": "CLOSED", "reason": reason})


class SensorIngestClient:
    def __init__(self, base_url: str, token: str, timeout: float = 4.0):
        if not base_url.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("SENSOR_INGEST_BASE_URL must be loopback HTTP")
        if len(token) < 32:
            raise ValueError("SENSOR_INGEST_INTERNAL_TOKEN must contain at least 32 characters")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(
            f"{self.base_url}{path}",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Internal-Token": self.token,
            },
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                result = json.loads(response.read())
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as error:
            raise IngestRequestError("sensor_ingest_unavailable") from error
        if not isinstance(result, dict) or result.get("status") not in {
            "inserted", "updated", "duplicate"
        }:
            raise IngestRequestError("sensor_ingest_invalid_response")
        return result

    def append_door_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/internal/sensor/door-events", payload)

    def create_guidance(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/internal/sensor/care/guidance", payload)

    def complete_care(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/internal/sensor/care/completed", payload)

    def mark_unanswered(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._post("/internal/sensor/care/unanswered", payload)


class VoiceCarePlaybackClient:
    """Request allowlisted care speech from Voice and wait for its Player ACK contract."""

    def __init__(self, base_url: str, token: str, timeout: float = 165.0):
        if not base_url.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("VOICE_CARE_GUIDANCE_BASE_URL must be loopback HTTP")
        if len(token) < 32:
            raise ValueError("PLAYBACK_INTERNAL_TOKEN must contain at least 32 characters")
        if timeout <= 0:
            raise ValueError("guidance playback timeout must be positive")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def play_guidance(self, payload: dict[str, Any]) -> dict[str, Any]:
        request = Request(
            f"{self.base_url}/internal/care/guidance",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Internal-Token": self.token,
            },
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                result = json.loads(response.read())
        except HTTPError as error:
            try:
                document = json.loads(error.read())
                code = document.get("error", {}).get("code", "GUIDANCE_PLAYBACK_FAILED")
            except (AttributeError, json.JSONDecodeError, TypeError):
                code = "GUIDANCE_PLAYBACK_FAILED"
            raise GuidancePlaybackError(str(code)) from None
        except (URLError, TimeoutError, json.JSONDecodeError) as error:
            raise GuidancePlaybackError("VOICE_GUIDANCE_UNAVAILABLE") from error
        if (
            not isinstance(result, dict)
            or result.get("status") != "PLAYBACK_CONFIRMED"
            or not isinstance(result.get("started_at"), str)
        ):
            raise GuidancePlaybackError("INVALID_PLAYBACK_CONFIRMATION")
        return result


class LocalSensorGateway:
    def __init__(
        self,
        ingest: Any,
        *,
        config: GatewayConfig | None = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
        guidance_playback: Any | None = None,
        background_runner: Callable[[Callable[[], None]], None] | None = None,
    ):
        self.config = config or GatewayConfig()
        self.ingest = ingest
        self.emit = emit or (lambda event: print(json.dumps(event, ensure_ascii=False), flush=True))
        self.guidance_playback = guidance_playback
        self._background_runner = background_runner or self._start_daemon_thread
        self.door = DoorEpisodeTracker(
            self.config.open_stable_ms,
            self.config.close_stable_ms,
            self.config.rearm_closed_ms,
            self.config.episode_cooldown_seconds,
        )
        self.observation: ObservationWindow | None = None
        self.active_care: dict[str, Any] | None = None
        self.last_inference: dict[str, Any] | None = None
        self.last_error: str | None = None
        self.confirmed_door_events = 0
        self._persisted_door_ids: set[str] = set()
        self._pending_door: list[dict[str, Any]] = []
        self._next_door_retry_at = 0.0
        self._next_completion_retry_at = 0.0
        self._observed_episode_ids: set[str] = set()
        self._guided_episode_ids: set[str] = set()
        self._guidance_ids_by_episode: dict[str, str] = {}
        self._timeout_emitted_episode_ids: set[str] = set()
        self._open_guidance_trigger: dict[str, Any] | None = None
        self._open_guidance_deadline: float | None = None
        self._lock = threading.RLock()

    @staticmethod
    def _start_daemon_thread(action: Callable[[], None]) -> None:
        threading.Thread(target=action, daemon=True, name="care-guidance-playback").start()

    def process_door_raw(self, raw: int, at: float, event_time: datetime) -> None:
        with self._lock:
            events, diagnostics = self.door.input_raw(raw, at, event_time)
            for diagnostic in diagnostics:
                self.emit(diagnostic)
            for event in events:
                self._door_event(event)

    def process_inference(
        self, state: str, confidence: float, at: float, event_time: datetime
    ) -> None:
        with self._lock:
            if state not in {"NO_MOVEMENT", "ACTIVE", "UNKNOWN"}:
                raise ValueError("invalid inference state")
            self.last_inference = {
                "state": state,
                "confidence": round(float(confidence), 6),
                "event_time": event_time.isoformat(),
            }
            if self.observation is not None:
                self.observation.add(state, at)

    def advance(self, at: float, event_time: datetime) -> None:
        with self._lock:
            events, diagnostics = self.door.advance(at, event_time)
            for diagnostic in diagnostics:
                self.emit(diagnostic)
            for event in events:
                self._door_event(event)
            if self._pending_door and at >= self._next_door_retry_at:
                self._flush_pending_door(at)
            if self.observation is not None and at >= self.observation.deadline:
                self._finish_observation(at, event_time)
            self._trigger_open_timeout_if_due(at, event_time)
            care = self.active_care
            if (
                care is not None
                and care["status"] in {"WAITING_RESPONSE", "UNANSWERED"}
                and care.get("closed")
                and at >= self._next_completion_retry_at
            ):
                self._complete_if_ready(at)
            if (
                care is not None
                and care["status"] == "WAITING_RESPONSE"
                and not care.get("closed")
                and at >= care["deadline"]
            ):
                try:
                    self.ingest.mark_unanswered({
                        "home_id": self.config.home_id,
                        "care_event_id": care["care_event_id"],
                    })
                except IngestRequestError:
                    care["status"] = "ERROR"
                    self.last_error = "unanswered_ingest_failed"
                    self.emit({"type": "SENSOR_INGEST_FAILED", "operation": "unanswered"})
                else:
                    care["status"] = "UNANSWERED"
                    self.emit({
                        "type": "CARE_RESPONSE_TIMEOUT",
                        "care_event_id": care["care_event_id"],
                        "event_time": event_time.isoformat(),
                    })

    def start_observation(
        self,
        at: float,
        event_time: datetime,
        *,
        observe_seconds: float | None = None,
        warmup_seconds: float | None = None,
        no_movement_ratio: float | None = None,
        csi_only: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if self.observation is not None:
                raise GatewayError("observation_already_running")
            if self.active_care is not None and self.active_care["status"] in {
                "GUIDANCE_REQUIRED", "WAITING_RESPONSE"
            }:
                raise GatewayError("care_already_running")
            trigger = None
            if not csi_only:
                if not self.door.sensor_ready:
                    raise GatewayError("sensor_not_ready")
                if self.door.confirmed_state != "OPEN":
                    raise GatewayError("refrigerator_not_open")
                trigger = self.door.latest_open
                if trigger is None or at - trigger["monotonic_time"] > self.config.recent_open_seconds:
                    raise GatewayError("recent_open_missing")
                if trigger["event_id"] not in self._persisted_door_ids:
                    raise GatewayError("recent_open_not_persisted")
                if trigger["episode_id"] in self._observed_episode_ids:
                    raise GatewayError("episode_already_observed")
            duration = self.config.observe_seconds if observe_seconds is None else float(observe_seconds)
            warmup = self.config.warmup_seconds if warmup_seconds is None else float(warmup_seconds)
            ratio = self.config.no_movement_ratio if no_movement_ratio is None else float(no_movement_ratio)
            if duration <= 0 or warmup < 0 or not 0 <= ratio <= 1:
                raise ValueError("observation settings are invalid")
            valid_from = at + warmup
            self.observation = ObservationWindow(
                mode="CSI_ONLY" if csi_only else "CARE",
                started_at=at,
                valid_from=valid_from,
                deadline=valid_from + duration,
                observe_seconds=duration,
                warmup_seconds=warmup,
                no_movement_ratio=ratio,
                trigger_event=trigger,
            )
            if trigger is not None:
                self._observed_episode_ids.add(trigger["episode_id"])
            self.last_error = None
            result = {
                "status": "OBSERVING",
                "mode": self.observation.mode,
                "started_at": event_time.isoformat(),
                "warmup_seconds": warmup,
                "observe_seconds": duration,
                "no_movement_ratio": ratio,
            }
            self.emit({"type": "CSI_OBSERVATION_STARTED", **result})
            return result

    def acknowledge_guidance(
        self, care_event_id: str, at: float, event_time: datetime
    ) -> dict[str, Any]:
        with self._lock:
            try:
                normalized = str(uuid.UUID(care_event_id))
            except (ValueError, TypeError) as error:
                raise ValueError("care_event_id must be a UUID") from error
            care = self.active_care
            if care is None or care["care_event_id"] != normalized:
                raise GatewayError("care_event_not_found")
            if care["status"] == "WAITING_RESPONSE":
                return {"status": "WAITING_RESPONSE", "care_event_id": normalized}
            if care["status"] != "GUIDANCE_REQUIRED":
                raise GatewayError("guidance_not_waiting_for_ack")
            care.update({
                "status": "WAITING_RESPONSE",
                "ack_at": at,
                "ack_time": event_time,
                "deadline": at + self.config.response_timeout_seconds,
                "playback_status": "CONFIRMED",
            })
            self.emit({
                "type": "GUIDANCE_ACKNOWLEDGED",
                "care_event_id": normalized,
                "event_time": event_time.isoformat(),
            })
            self._complete_if_ready(at)
            return {"status": care["status"], "care_event_id": normalized}

    def status(self) -> dict[str, Any]:
        with self._lock:
            observation = self.observation
            return {
                "sensor_ready": self.door.sensor_ready,
                "door_state": self.door.confirmed_state,
                "door_episode_state": self.door.state,
                "observation": None if observation is None else {
                    "status": "OBSERVING",
                    "mode": observation.mode,
                    "valid_windows": observation.valid_windows,
                    "no_movement": observation.no_movement,
                    "active": observation.active,
                    "unknown": observation.unknown,
                    "ratio": observation.ratio,
                },
                "care": None if self.active_care is None else {
                    key: value
                    for key, value in self.active_care.items()
                    if key in {
                        "care_event_id", "status", "trigger_event_id", "episode_id",
                        "response_event_id", "playback_request_id", "playback_status",
                        "guidance_reporting_id", "response_reporting_id",
                    }
                },
                "last_inference": self.last_inference,
                "last_error": self.last_error,
                "confirmed_door_events": self.confirmed_door_events,
                "pending_door_events": len(self._pending_door),
                "door_open_guidance": None if self._open_guidance_trigger is None else {
                    "episode_id": self._open_guidance_trigger["episode_id"],
                    "deadline": self._open_guidance_deadline,
                },
                "door_diagnostics": dict(self.door.diagnostics),
            }

    def _door_event(self, event: dict[str, Any]) -> None:
        payload = {
            "home_id": self.config.home_id,
            "event_id": event["event_id"],
            "episode_id": event["episode_id"],
            "state": event["state"],
            "event_time": event["event_time"],
        }
        queued = {**payload, "monotonic_time": event["monotonic_time"]}
        if not self._deliver_door(queued):
            self._pending_door.append(queued)
            self._next_door_retry_at = event["monotonic_time"] + 2.0
            return

    def _deliver_door(self, queued: dict[str, Any]) -> bool:
        payload = {key: value for key, value in queued.items() if key != "monotonic_time"}
        try:
            result = self.ingest.append_door_event(payload)
        except IngestRequestError:
            self.last_error = "door_ingest_failed"
            self.emit({
                "type": "SENSOR_INGEST_FAILED",
                "operation": "door_event",
                "event_id": payload["event_id"],
            })
            return False
        self._persisted_door_ids.add(payload["event_id"])
        self.confirmed_door_events += result["status"] == "inserted"
        self.last_error = None
        self.emit({
            "type": "CONFIRMED_DOOR_EVENT",
            **payload,
            "ingest_status": result["status"],
        })
        if payload["state"] == "OPEN" and self.config.auto_observe_on_open:
            self._arm_open_guidance_timeout(queued)
            self._start_auto_observation(queued)
        if payload["state"] == "CLOSED":
            self._resolve_open_guidance_on_close(queued)
        care = self.active_care
        if (
            payload["state"] == "CLOSED"
            and care is not None
            and care["status"] in {"GUIDANCE_REQUIRED", "WAITING_RESPONSE", "UNANSWERED"}
            and payload["episode_id"] == care["episode_id"]
            and queued["monotonic_time"] >= care["created_at"]
        ):
            care["closed"] = True
            care["response_event_id"] = payload["event_id"]
            care["response_event_time"] = datetime.fromisoformat(payload["event_time"])
            self.emit({
                "type": "CARE_RESPONSE_EVIDENCE_READY",
                "care_event_id": care["care_event_id"],
                "episode_id": care["episode_id"],
                "response_event_type": "APPLIANCE",
                "response_event_id": payload["event_id"],
            })
            self._complete_if_ready(queued["monotonic_time"])
        return True

    def _arm_open_guidance_timeout(self, queued: dict[str, Any]) -> None:
        if (
            self._open_guidance_trigger is not None
            and self._open_guidance_trigger["episode_id"] == queued["episode_id"]
        ):
            return
        self._open_guidance_trigger = dict(queued)
        self._open_guidance_deadline = (
            queued["monotonic_time"] + self.config.door_open_guidance_seconds
        )
        self.emit({
            "type": "DOOR_OPEN_TIMEOUT_ARMED",
            "episode_id": queued["episode_id"],
            "trigger_event_id": queued["event_id"],
            "guidance_seconds": self.config.door_open_guidance_seconds,
        })

    def _resolve_open_guidance_on_close(self, queued: dict[str, Any]) -> None:
        trigger = self._open_guidance_trigger
        deadline = self._open_guidance_deadline
        if trigger is None or deadline is None or trigger["episode_id"] != queued["episode_id"]:
            return
        if queued["monotonic_time"] >= deadline:
            timeout_time = datetime.fromisoformat(trigger["event_time"]) + timedelta(
                seconds=self.config.door_open_guidance_seconds
            )
            self._trigger_open_timeout(deadline, timeout_time)
            return
        if (
            self.observation is not None
            and self.observation.mode == "CARE"
            and self.observation.trigger_event is not None
            and self.observation.trigger_event["episode_id"] == queued["episode_id"]
        ):
            self.observation = None
            self.emit({
                "type": "CSI_OBSERVATION_CANCELLED",
                "episode_id": queued["episode_id"],
                "reason": "door_closed_before_guidance_timeout",
            })
        self._clear_open_guidance_timeout(queued["episode_id"])
        self.emit({
            "type": "DOOR_OPEN_TIMEOUT_CANCELLED",
            "episode_id": queued["episode_id"],
            "reason": "confirmed_closed_before_deadline",
        })
        if self.door.release_cooldown_after_cancelled_guidance(queued["monotonic_time"]):
            self.emit({
                "type": "DOOR_EPISODE_COOLDOWN_RELEASED",
                "episode_id": queued["episode_id"],
                "reason": "guidance_cancelled_before_deadline",
            })

    def _clear_open_guidance_timeout(self, episode_id: str) -> None:
        if (
            self._open_guidance_trigger is not None
            and self._open_guidance_trigger["episode_id"] == episode_id
        ):
            self._open_guidance_trigger = None
            self._open_guidance_deadline = None

    def _trigger_open_timeout_if_due(self, at: float, event_time: datetime) -> None:
        trigger = self._open_guidance_trigger
        deadline = self._open_guidance_deadline
        if trigger is None or deadline is None or at < deadline:
            return
        if (
            self.door.confirmed_state != "OPEN"
            or self.door.episode_id != trigger["episode_id"]
        ):
            return
        self._trigger_open_timeout(deadline, event_time)

    def _trigger_open_timeout(self, at: float, event_time: datetime) -> None:
        trigger = self._open_guidance_trigger
        if trigger is None:
            return
        episode_id = trigger["episode_id"]
        if episode_id in self._guided_episode_ids:
            self._clear_open_guidance_timeout(episode_id)
            return
        if episode_id not in self._timeout_emitted_episode_ids:
            self._timeout_emitted_episode_ids.add(episode_id)
            self.emit({
                "type": "DOOR_OPEN_TIMEOUT",
                "episode_id": episode_id,
                "trigger_event_id": trigger["event_id"],
                "guidance_seconds": self.config.door_open_guidance_seconds,
                "event_time": event_time.isoformat(),
            })
        self._request_guidance(
            trigger,
            at,
            event_time,
            trigger_reason="DOOR_OPEN_TIMEOUT",
            decision="DOOR_OPEN_TIMEOUT",
        )

    def _start_auto_observation(self, queued: dict[str, Any]) -> None:
        episode_id = queued["episode_id"]
        if episode_id in self._observed_episode_ids:
            self.emit({
                "type": "CSI_AUTO_OBSERVATION_SKIPPED",
                "episode_id": episode_id,
                "reason": "episode_already_observed",
            })
            return
        try:
            self.start_observation(
                queued["monotonic_time"],
                datetime.fromisoformat(queued["event_time"]),
            )
        except (GatewayError, ValueError) as error:
            self.last_error = str(error)
            self.emit({
                "type": "CSI_AUTO_OBSERVATION_FAILED",
                "episode_id": episode_id,
                "reason": self.last_error,
            })
            return
        self.emit({
            "type": "CSI_AUTO_OBSERVATION_REQUESTED",
            "episode_id": episode_id,
            "trigger_event_id": queued["event_id"],
        })

    def _flush_pending_door(self, at: float) -> None:
        remaining: list[dict[str, Any]] = []
        for queued in self._pending_door:
            if not self._deliver_door(queued):
                remaining.append(queued)
        self._pending_door = remaining
        self._next_door_retry_at = at + 2.0 if remaining else 0.0

    def _finish_observation(self, at: float, event_time: datetime) -> None:
        observation = self.observation
        assert observation is not None
        self.observation = None
        result = {
            "valid_windows": observation.valid_windows,
            "no_movement_windows": observation.no_movement,
            "active_windows": observation.active,
            "unknown_windows": observation.unknown,
            "no_movement_ratio": round(observation.ratio, 6),
            "required_ratio": observation.no_movement_ratio,
        }
        if observation.valid_windows < self.config.min_valid_windows:
            self.last_error = "insufficient_valid_csi_windows"
            self.emit({"type": "CSI_OBSERVATION_FAILED", "reason": self.last_error, **result})
            return
        if observation.ratio < observation.no_movement_ratio:
            self.last_error = "active_csi_detected"
            self.emit({
                "type": "CSI_OBSERVATION_FAILED",
                "reason": self.last_error,
                "decision": "ACTIVE",
                **result,
            })
            return
        if observation.mode == "CSI_ONLY":
            self.emit({
                "type": "CSI_OBSERVATION_COMPLETED",
                "decision": "NO_MOVEMENT",
                **result,
            })
            return
        assert observation.trigger_event is not None
        self.emit({
            "type": "CSI_OBSERVATION_COMPLETED",
            "decision": "NO_MOVEMENT",
            **result,
        })
        self._request_guidance(
            observation.trigger_event,
            at,
            event_time,
            trigger_reason="CSI_NO_MOVEMENT",
            decision="NO_MOVEMENT",
            **result,
        )

    def _request_guidance(
        self,
        trigger_event: dict[str, Any],
        at: float,
        event_time: datetime,
        *,
        trigger_reason: str,
        **details: Any,
    ) -> bool:
        episode_id = trigger_event["episode_id"]
        if episode_id in self._guided_episode_ids:
            return False
        care_event_id = self._guidance_ids_by_episode.setdefault(
            episode_id,
            str(uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"sensor-care:{self.config.home_id}:{episode_id}",
            )),
        )
        trigger_event_id = trigger_event["event_id"]
        try:
            ingest_result = self.ingest.create_guidance({
                "home_id": self.config.home_id,
                "care_event_id": care_event_id,
                "trigger_event_id": trigger_event_id,
                "guidance_at": event_time.astimezone(KST).isoformat(timespec="milliseconds"),
            })
        except IngestRequestError:
            self.last_error = "guidance_ingest_failed"
            self.emit({"type": "SENSOR_INGEST_FAILED", "operation": "guidance"})
            return False
        self.last_error = None
        self._guided_episode_ids.add(episode_id)
        self._clear_open_guidance_timeout(episode_id)
        if (
            self.observation is not None
            and self.observation.mode == "CARE"
            and self.observation.trigger_event is not None
            and self.observation.trigger_event["episode_id"] == episode_id
        ):
            self.observation = None
        self.active_care = {
            "care_event_id": care_event_id,
            "trigger_event_id": trigger_event_id,
            "episode_id": episode_id,
            "status": "GUIDANCE_REQUIRED",
            "created_at": at,
            "guidance_time": event_time,
            "closed": False,
            "guidance_reporting_id": ingest_result.get("reporting_id"),
            "playback_status": "MANUAL_ACK_REQUIRED" if self.guidance_playback is None else "PENDING",
        }
        self.emit({
            "type": "GUIDANCE_REQUIRED",
            "care_event_id": care_event_id,
            "trigger_event_id": trigger_event_id,
            "episode_id": episode_id,
            "care_type": "MEAL",
            "location": self.config.location,
            "trigger_reason": trigger_reason,
            "reporting_id": ingest_result.get("reporting_id"),
            "event_time": event_time.isoformat(),
            **details,
        })
        if self.guidance_playback is not None:
            self._start_guidance_playback(care_event_id)
        return True

    def _start_guidance_playback(self, care_event_id: str) -> None:
        care = self.active_care
        if care is None or care["care_event_id"] != care_event_id:
            return
        if care.get("playback_request_id"):
            return
        request_id = str(uuid.uuid4())
        care["playback_request_id"] = request_id
        care["playback_status"] = "REQUESTED"
        payload = {
            "home_id": self.config.home_id,
            "care_event_id": care_event_id,
            "request_id": request_id,
            "care_type": "MEAL",
            "text": SENSOR_MEAL_GUIDANCE_TEXT,
        }
        self.emit({
            "type": "GUIDANCE_PLAYBACK_REQUESTED",
            "care_event_id": care_event_id,
            "request_id": request_id,
            "episode_id": care["episode_id"],
            "text": SENSOR_MEAL_GUIDANCE_TEXT,
        })

        def deliver() -> None:
            try:
                result = self.guidance_playback.play_guidance(payload)
                started_at = datetime.fromisoformat(result["started_at"].replace("Z", "+00:00"))
            except GuidancePlaybackError as error:
                with self._lock:
                    current = self.active_care
                    if current is None or current["care_event_id"] != care_event_id:
                        return
                    current["playback_status"] = "FAILED"
                    self.last_error = error.code
                    self.emit({
                        "type": "GUIDANCE_PLAYBACK_FAILED",
                        "care_event_id": care_event_id,
                        "request_id": request_id,
                        "reason": error.code,
                    })
                return
            except (KeyError, TypeError, ValueError):
                with self._lock:
                    current = self.active_care
                    if current is None or current["care_event_id"] != care_event_id:
                        return
                    current["playback_status"] = "FAILED"
                    self.last_error = "INVALID_PLAYBACK_CONFIRMATION"
                    self.emit({
                        "type": "GUIDANCE_PLAYBACK_FAILED",
                        "care_event_id": care_event_id,
                        "request_id": request_id,
                        "reason": self.last_error,
                    })
                return
            self.acknowledge_guidance(care_event_id, time.monotonic(), started_at)

        self._background_runner(deliver)

    def _complete_if_ready(self, at: float) -> None:
        care = self.active_care
        if care is None or care["status"] not in {"WAITING_RESPONSE", "UNANSWERED"}:
            return
        if care.get("playback_status") != "CONFIRMED":
            return
        if not care.get("closed"):
            return
        responded_at: datetime = care["response_event_time"]
        try:
            result = self.ingest.complete_care({
                "home_id": self.config.home_id,
                "care_event_id": care["care_event_id"],
                "response_event_id": care["response_event_id"],
            })
        except IngestRequestError:
            self.last_error = "completion_ingest_failed"
            self._next_completion_retry_at = at + 2.0
            self.emit({"type": "SENSOR_INGEST_FAILED", "operation": "completion"})
            return
        care["status"] = "COMPLETED"
        care["response_reporting_id"] = result.get("reporting_id")
        self.last_error = None
        self.emit({
            "type": "CARE_RESPONSE_CONFIRMED",
            "care_event_id": care["care_event_id"],
            "episode_id": care["episode_id"],
            "response_event_type": "APPLIANCE",
            "response_event_id": care["response_event_id"],
            "reporting_id": result.get("reporting_id"),
            "event_time": responded_at.isoformat(),
            "ingest_status": result["status"],
        })


def create_control_handler(gateway: LocalSensorGateway, token: str):
    if len(token) < 32:
        raise ValueError("SENSOR_GATEWAY_CONTROL_TOKEN must contain at least 32 characters")

    class ControlHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            return hmac.compare_digest(self.headers.get("X-Internal-Token", ""), token)

        def do_GET(self) -> None:
            if not self._authorized():
                self._send(401, {"error": "unauthorized"})
                return
            if self.path != "/status":
                self._send(404, {"error": "not_found"})
                return
            self._send(200, gateway.status())

        def do_POST(self) -> None:
            if not self._authorized():
                self._send(401, {"error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0 or length > MAX_CONTROL_BODY:
                    raise ValueError("invalid body")
                payload = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError("invalid body")
                now_monotonic = time.monotonic()
                now = datetime.now(KST)
                if self.path == "/observe":
                    mode = payload.get("mode", "CARE")
                    if mode not in {"CARE", "CSI_ONLY"}:
                        raise ValueError("mode must be CARE or CSI_ONLY")
                    result = gateway.start_observation(
                        now_monotonic,
                        now,
                        observe_seconds=payload.get("observe_seconds"),
                        warmup_seconds=payload.get("warmup_seconds"),
                        no_movement_ratio=payload.get("no_movement_ratio"),
                        csi_only=mode == "CSI_ONLY",
                    )
                    self._send(202, result)
                    return
                if self.path == "/guidance-ack":
                    result = gateway.acknowledge_guidance(
                        payload.get("care_event_id"), now_monotonic, now
                    )
                    self._send(200, result)
                    return
                self._send(404, {"error": "not_found"})
            except ValueError as error:
                self._send(400, {"error": str(error)})
            except GatewayError as error:
                self._send(409, {"error": str(error)})

    return ControlHandler


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    return default if value is None else float(value)


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    return default if value is None else int(value)


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default="/dev/cu.usbserial-0001")
    parser.add_argument("--baud-rate", type=int, default=115200)
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--home-id", default="home_23")
    parser.add_argument("--sensor-id", default="csi-home23-kitchen-01")
    parser.add_argument("--control-host", default=os.getenv("SENSOR_GATEWAY_HOST", "127.0.0.1"))
    parser.add_argument("--control-port", type=int, default=_env_int("SENSOR_GATEWAY_PORT", 8012))
    parser.add_argument("--observe-seconds", type=float, default=_env_float("CSI_OBSERVE_SECONDS", 5.0))
    parser.add_argument("--warmup-seconds", type=float, default=_env_float("CSI_WARMUP_SECONDS", 2.0))
    parser.add_argument("--no-movement-ratio", type=float, default=_env_float("CSI_NO_MOVEMENT_RATIO", 0.7))
    parser.add_argument("--min-valid-windows", type=int, default=_env_int("CSI_MIN_VALID_WINDOWS", 3))
    parser.add_argument(
        "--door-open-stable-ms",
        type=int,
        default=_env_int("DOOR_OPEN_STABLE_MS", 500),
    )
    parser.add_argument(
        "--door-close-stable-ms",
        type=int,
        default=_env_int("DOOR_CLOSE_STABLE_MS", 1000),
    )
    parser.add_argument(
        "--door-rearm-closed-ms",
        type=int,
        default=_env_int("DOOR_REARM_CLOSED_MS", 2000),
    )
    parser.add_argument(
        "--door-episode-cooldown-seconds",
        type=float,
        default=_env_float("DOOR_EPISODE_COOLDOWN_SECONDS", 15.0),
    )
    parser.add_argument(
        "--response-timeout-seconds",
        type=float,
        default=_env_float("SENSOR_RESPONSE_TIMEOUT_SECONDS", 300.0),
        help="seconds to wait for confirmed CLOSED after Player completion",
    )
    parser.add_argument(
        "--door-open-guidance-seconds",
        type=float,
        default=_env_float("SENSOR_DOOR_OPEN_GUIDANCE_SECONDS", 7.0),
        help="fallback guidance delay measured from confirmed OPEN",
    )
    parser.add_argument(
        "--auto-observe-on-open",
        action=argparse.BooleanOptionalAction,
        default=_env_bool("SENSOR_AUTO_OBSERVE_ON_OPEN", False),
        help="start one CSI care observation after a confirmed OPEN is persisted",
    )
    parser.add_argument("--behavior-confirm-windows", type=int, default=_env_int("BEHAVIOR_CONFIRM_WINDOWS", 3))
    return parser.parse_args()


def run(args: argparse.Namespace) -> None:
    import serial

    internal_token = os.getenv("SENSOR_INGEST_INTERNAL_TOKEN", "")
    control_token = os.getenv("SENSOR_GATEWAY_CONTROL_TOKEN", internal_token)
    ingest = SensorIngestClient(
        os.getenv("SENSOR_INGEST_BASE_URL", "http://127.0.0.1:8011"),
        internal_token,
    )
    config = GatewayConfig(
        home_id=args.home_id,
        sensor_id=args.sensor_id,
        open_stable_ms=args.door_open_stable_ms,
        close_stable_ms=args.door_close_stable_ms,
        rearm_closed_ms=args.door_rearm_closed_ms,
        episode_cooldown_seconds=args.door_episode_cooldown_seconds,
        observe_seconds=args.observe_seconds,
        warmup_seconds=args.warmup_seconds,
        no_movement_ratio=args.no_movement_ratio,
        min_valid_windows=args.min_valid_windows,
        response_timeout_seconds=args.response_timeout_seconds,
        door_open_guidance_seconds=args.door_open_guidance_seconds,
        auto_observe_on_open=args.auto_observe_on_open,
    )
    guidance_playback = None
    if config.auto_observe_on_open:
        guidance_playback = VoiceCarePlaybackClient(
            os.getenv("VOICE_CARE_GUIDANCE_BASE_URL", "http://127.0.0.1:8081"),
            os.getenv("PLAYBACK_INTERNAL_TOKEN", internal_token),
            _env_float("SENSOR_GUIDANCE_TIMEOUT_SECONDS", 165.0),
        )
    gateway = LocalSensorGateway(
        ingest,
        config=config,
        guidance_playback=guidance_playback,
    )
    control = ThreadingHTTPServer(
        (args.control_host, args.control_port), create_control_handler(gateway, control_token)
    )
    control_thread = threading.Thread(target=control.serve_forever, daemon=True)
    control_thread.start()

    artifact = joblib.load(args.model)
    engine = StreamingBehaviorInference(
        artifact, consecutive_required=args.behavior_confirm_windows
    )
    try:
        with serial.Serial(port=args.port, baudrate=args.baud_rate, timeout=0.1) as connection:
            while True:
                monotonic_now = time.monotonic()
                wall_now = datetime.now(KST)
                gateway.advance(monotonic_now, wall_now)
                raw_line = connection.readline()
                if not raw_line:
                    continue
                try:
                    line = raw_line.decode("ascii").strip()
                except UnicodeDecodeError:
                    continue
                if line.startswith("DOOR_EVENT,"):
                    try:
                        parsed = parse_door_event_line(line)
                    except ValueError:
                        continue
                    gateway.process_door_raw(int(parsed["door_raw"]), monotonic_now, wall_now)
                    continue
                if not line.startswith("CSI_DATA,"):
                    continue
                try:
                    parsed = parse_csi_line(line)
                    values = validate_packet_fields(parsed)
                except (CSIParseError, RuntimePacketError):
                    continue
                previous_inference = engine.last_inference_timestamp
                engine.add_packet(monotonic_now, values, parsed["_validated_rssi"])
                if engine.last_inference_timestamp == previous_inference:
                    continue
                state = (
                    engine.last_prediction
                    if engine.last_prediction is not None
                    and engine.last_confidence >= engine.threshold
                    else "UNKNOWN"
                )
                gateway.process_inference(
                    state, engine.last_confidence, monotonic_now, wall_now
                )
    finally:
        control.shutdown()
        control.server_close()
        control_thread.join(timeout=3)


def main() -> int:
    args = parse_args()
    try:
        run(args)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
