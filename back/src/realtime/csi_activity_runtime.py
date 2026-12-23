#!/usr/bin/env python3
"""Run binary CSI activity and refrigerator/door logic locally."""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, TextIO
from zoneinfo import ZoneInfo

import joblib
import numpy as np


SRC_ROOT = Path(__file__).resolve().parents[1]
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from collect_csi import (  # noqa: E402
    CSIParseError,
    parse_csi_line,
    parse_door_event_line,
)
from realtime.csi_behavior_runtime import (  # noqa: E402
    RuntimePacketError,
    StreamingBehaviorInference,
    validate_packet_fields,
)
from realtime.door_debouncer import DoorDebouncer, DoorStateChange  # noqa: E402
from realtime.fridge_behavior_state_machine import (  # noqa: E402
    FridgeBehaviorConfig,
    FridgeBehaviorStateMachine,
)


KST = ZoneInfo("Asia/Seoul")
DEFAULT_MODEL_VERSION = "home23_activity_binary_v1"


def _event_time(value: datetime | None = None) -> datetime:
    return (value or datetime.now(timezone.utc)).astimezone(KST)


class LocalEventSink:
    def __init__(self, output: TextIO, jsonl: TextIO | None = None):
        self.output = output
        self.jsonl = jsonl
        self.events: list[dict[str, Any]] = []

    def emit(self, event: dict[str, Any]) -> None:
        self.events.append(event)
        line = json.dumps(event, ensure_ascii=False, sort_keys=True)
        print(line, file=self.output, flush=True)
        if self.jsonl is not None:
            print(line, file=self.jsonl, flush=True)


class ActivityDoorCoordinator:
    def __init__(
        self,
        emit: Callable[[dict[str, Any]], None],
        *,
        config: FridgeBehaviorConfig | None = None,
        debounce_ms: int = 500,
        reverse_guard_ms: int = 1000,
        site_id: str = "home_23",
        sensor_id: str = "csi-home23-kitchen-01",
        location: str = "주방",
        model_version: str = DEFAULT_MODEL_VERSION,
    ):
        self.emit = emit
        self.debouncer = DoorDebouncer(debounce_ms, reverse_guard_ms)
        self.machine = FridgeBehaviorStateMachine(config)
        self.site_id = site_id
        self.sensor_id = sensor_id
        self.location = location
        self.model_version = model_version

    def door_raw(self, raw: int, at: float, event_time: datetime) -> None:
        was_uninitialized = self.debouncer.confirmed_state is None
        change = self.debouncer.input_raw(raw, at, event_time)
        if was_uninitialized and self.debouncer.confirmed_state is not None:
            self.machine.initialize_door(self.debouncer.confirmed_state, at)
        if change is not None:
            self._door_change(change)

    def behavior(
        self, state: str, confidence: float, at: float, event_time: datetime
    ) -> None:
        if (
            self.machine.last_input_time is not None
            and at < self.machine.last_input_time
        ):
            self.machine.handle_behavior(state, at, event_time, confidence)
            return
        derived_events = self.machine.handle_behavior(
            state, at, event_time, confidence
        )
        self.emit(
            {
                "type": "BEHAVIOR_STATE_CHANGED",
                "resident_thinq_id": self.site_id,
                "sensor_id": self.sensor_id,
                "location": self.location,
                "state": state,
                "event_time": event_time.isoformat(),
                "confidence": round(float(confidence), 6),
                "model_version": self.model_version,
            }
        )
        for event in derived_events:
            self.emit(event)

    def guidance_played(self, at: float, event_time: datetime) -> None:
        for event in self.machine.handle_guidance_played(at, event_time):
            self.emit(event)

    def advance(self, at: float, event_time: datetime) -> None:
        change = self.debouncer.advance(at, event_time)
        if change is not None:
            self._door_change(change)
        for event in self.machine.tick(at, event_time):
            self.emit(event)

    def _door_change(self, change: DoorStateChange) -> None:
        event = change.as_event()
        self.emit(event)
        for derived in self.machine.handle_door(
            change.state, change.monotonic_time, change.event_time
        ):
            self.emit(derived)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "door": dict(self.debouncer.diagnostics),
            "state_machine": {
                "state": self.machine.state,
                "door_state": self.machine.door_state,
                "behavior_state": self.machine.behavior_state,
                **self.machine.diagnostics,
            },
        }


def replay_scenario(
    path: Path,
    *,
    sink: LocalEventSink,
    config: FridgeBehaviorConfig | None = None,
    debounce_ms: int = 500,
    reverse_guard_ms: int = 1000,
) -> dict[str, Any]:
    coordinator = ActivityDoorCoordinator(
        sink.emit,
        config=config,
        debounce_ms=debounce_ms,
        reverse_guard_ms=reverse_guard_ms,
    )
    base_time = datetime(2026, 9, 30, 12, 0, 0, tzinfo=KST)
    line_count = 0
    with path.open(encoding="utf-8") as source:
        for raw_line in source:
            if not raw_line.strip():
                continue
            item = json.loads(raw_line)
            at = float(item["at"])
            wall_time = base_time + timedelta(seconds=at)
            coordinator.advance(at, wall_time)
            event_type = item["type"]
            if event_type == "DOOR_RAW":
                coordinator.door_raw(int(item["raw"]), at, wall_time)
            elif event_type == "BEHAVIOR":
                coordinator.behavior(
                    str(item["state"]),
                    float(item.get("confidence", 1.0)),
                    at,
                    wall_time,
                )
            elif event_type == "GUIDANCE_PLAYED":
                coordinator.guidance_played(at, wall_time)
            elif event_type != "TICK":
                raise ValueError(f"unknown replay event type: {event_type}")
            coordinator.advance(at, wall_time)
            line_count += 1
    return {
        "fixture": str(path),
        "input_lines": line_count,
        "event_types": [event["type"] for event in sink.events],
        "diagnostics": coordinator.diagnostics(),
    }


def replay_csi_csv(
    path: Path,
    artifact: dict[str, Any],
    *,
    sink: LocalEventSink,
    speed: float,
    site_id: str,
    sensor_id: str,
    location: str,
    behavior_confirm_windows: int = 3,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    engine = StreamingBehaviorInference(
        artifact, consecutive_required=behavior_confirm_windows
    )
    coordinator = ActivityDoorCoordinator(
        sink.emit,
        site_id=site_id,
        sensor_id=sensor_id,
        location=location,
        model_version=artifact["model_version"],
    )
    first_timestamp: float | None = None
    previous_timestamp: float | None = None
    expected_label: str | None = None
    rows = 0
    with path.open(newline="", encoding="utf-8") as source:
        for row in csv.DictReader(source):
            if row.get("type") != "CSI_DATA":
                continue
            if row.get("site_id") != site_id:
                raise RuntimePacketError("site_id_mismatch")
            if expected_label is None:
                expected_label = row.get("label")
            elif row.get("label") != expected_label:
                raise RuntimePacketError("mixed_session_labels")
            values = validate_packet_fields(row)
            received = datetime.fromisoformat(row["received_at"])
            timestamp = received.timestamp()
            if first_timestamp is None:
                first_timestamp = timestamp
            at = timestamp - first_timestamp
            if speed > 0 and previous_timestamp is not None:
                sleeper(max(0.0, timestamp - previous_timestamp) / speed)
            previous_timestamp = timestamp
            changed = engine.add_packet(at, values, row["_validated_rssi"])
            if changed is not None:
                state, confidence = changed
                coordinator.behavior(state, confidence, at, _event_time(received))
            rows += 1
    expected_class = artifact["source_to_model_class"].get(expected_label)
    final_state = engine.state_machine.confirmed_state
    return {
        "csv": str(path),
        "valid_rows": rows,
        "expected_source_label": expected_label,
        "expected_model_class": expected_class,
        "final_state": final_state,
        "matched": final_state == expected_class,
        "diagnostics": coordinator.diagnostics(),
    }


def run_serial(
    port: str,
    artifact: dict[str, Any],
    *,
    sink: LocalEventSink,
    baud_rate: int,
    site_id: str,
    sensor_id: str,
    location: str,
    debounce_ms: int,
    behavior_confirm_windows: int,
    config: FridgeBehaviorConfig,
) -> None:
    import serial

    engine = StreamingBehaviorInference(
        artifact, consecutive_required=behavior_confirm_windows
    )
    coordinator = ActivityDoorCoordinator(
        sink.emit,
        config=config,
        debounce_ms=debounce_ms,
        site_id=site_id,
        sensor_id=sensor_id,
        location=location,
        model_version=artifact["model_version"],
    )
    with serial.Serial(port=port, baudrate=baud_rate, timeout=0.1) as connection:
        while True:
            monotonic_now = time.monotonic()
            wall_now = _event_time()
            coordinator.advance(monotonic_now, wall_now)
            raw_line = connection.readline()
            if not raw_line:
                continue
            try:
                line = raw_line.decode("ascii").strip()
            except UnicodeDecodeError:
                continue
            if line.startswith("DOOR_EVENT,"):
                try:
                    parsed_door = parse_door_event_line(line)
                except ValueError:
                    continue
                # device_timestamp is boot-relative and intentionally ignored.
                coordinator.door_raw(
                    int(parsed_door["door_raw"]), monotonic_now, wall_now
                )
                continue
            if not line.startswith("CSI_DATA,"):
                continue
            try:
                parsed_csi = parse_csi_line(line)
                values = validate_packet_fields(parsed_csi)
            except (CSIParseError, RuntimePacketError):
                continue
            changed = engine.add_packet(
                monotonic_now, values, parsed_csi["_validated_rssi"]
            )
            if changed is not None:
                state, confidence = changed
                coordinator.behavior(
                    state, confidence, monotonic_now, wall_now
                )


def _environment_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    parsed = int(value)
    if parsed < 0:
        raise ValueError(f"{name} must be non-negative")
    return parsed


def nonnegative_float(value: str) -> float:
    parsed = float(value)
    if parsed < 0 or not np.isfinite(parsed):
        raise argparse.ArgumentTypeError("value must be finite and non-negative")
    return parsed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--port")
    source.add_argument("--replay-csv", type=Path)
    source.add_argument("--replay-scenario", type=Path)
    parser.add_argument("--site-id", default="home_23")
    parser.add_argument("--sensor-id", default="csi-home23-kitchen-01")
    parser.add_argument("--location", default="주방")
    parser.add_argument("--speed", type=nonnegative_float, default=0.0)
    parser.add_argument("--baud-rate", type=int, default=115200)
    parser.add_argument(
        "--door-debounce-ms",
        type=int,
        default=_environment_int("DOOR_DEBOUNCE_MS", 500),
    )
    parser.add_argument(
        "--behavior-confirm-windows",
        type=int,
        default=_environment_int("BEHAVIOR_CONFIRM_WINDOWS", 3),
    )
    parser.add_argument("--door-open-timeout", type=nonnegative_float, default=10.0)
    parser.add_argument("--no-movement-confirm", type=nonnegative_float, default=5.0)
    parser.add_argument("--normal-activity-window", type=nonnegative_float, default=15.0)
    parser.add_argument("--response-timeout", type=nonnegative_float, default=30.0)
    parser.add_argument("--jsonl", type=Path)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if (args.port or args.replay_csv) and args.model is None:
        raise SystemExit("--model is required for serial and CSI CSV modes")
    config = FridgeBehaviorConfig(
        door_open_timeout_seconds=args.door_open_timeout,
        no_movement_confirm_seconds=args.no_movement_confirm,
        normal_activity_window_seconds=args.normal_activity_window,
        response_timeout_seconds=args.response_timeout,
    )
    jsonl = args.jsonl.open("a", encoding="utf-8") if args.jsonl else None
    sink = LocalEventSink(sys.stdout, jsonl)
    try:
        if args.replay_scenario:
            result = replay_scenario(
                args.replay_scenario,
                sink=sink,
                config=config,
                debounce_ms=args.door_debounce_ms,
            )
            print(json.dumps({"replay": result}, ensure_ascii=False), file=sys.stderr)
            return 0
        artifact = joblib.load(args.model)
        if args.replay_csv:
            result = replay_csi_csv(
                args.replay_csv,
                artifact,
                sink=sink,
                speed=args.speed,
                site_id=args.site_id,
                sensor_id=args.sensor_id,
                location=args.location,
                behavior_confirm_windows=args.behavior_confirm_windows,
            )
            print(json.dumps({"replay": result}, ensure_ascii=False), file=sys.stderr)
            return 0 if result["matched"] else 1
        run_serial(
            args.port,
            artifact,
            sink=sink,
            baud_rate=args.baud_rate,
            site_id=args.site_id,
            sensor_id=args.sensor_id,
            location=args.location,
            debounce_ms=args.door_debounce_ms,
            behavior_confirm_windows=args.behavior_confirm_windows,
            config=config,
        )
    except KeyboardInterrupt:
        return 130
    finally:
        if jsonl is not None:
            jsonl.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
