#!/usr/bin/env python3
"""Replay raw door JSONL through the production debounce/episode pipeline."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo


SRC_ROOT = Path(__file__).resolve().parents[1]
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from realtime.local_sensor_gateway import GatewayConfig, LocalSensorGateway  # noqa: E402


KST = ZoneInfo("Asia/Seoul")


class MemoryIngest:
    def __init__(self):
        self.door_events: list[dict] = []
        self.ids: set[str] = set()

    def append_door_event(self, payload):
        status = "duplicate" if payload["event_id"] in self.ids else "inserted"
        self.ids.add(payload["event_id"])
        if status == "inserted":
            self.door_events.append(dict(payload))
        return {"status": status}

    def create_guidance(self, payload):
        raise AssertionError("door replay never creates guidance")

    complete_care = create_guidance
    mark_unanswered = create_guidance


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--door-open-stable-ms", type=int, default=500)
    parser.add_argument("--door-close-stable-ms", type=int, default=1000)
    parser.add_argument("--door-rearm-closed-ms", type=int, default=2000)
    parser.add_argument("--door-episode-cooldown-seconds", type=float, default=15.0)
    args = parser.parse_args()

    ingest = MemoryIngest()
    emitted: list[dict] = []
    gateway = LocalSensorGateway(
        ingest,
        config=GatewayConfig(
            open_stable_ms=args.door_open_stable_ms,
            close_stable_ms=args.door_close_stable_ms,
            rearm_closed_ms=args.door_rearm_closed_ms,
            episode_cooldown_seconds=args.door_episode_cooldown_seconds,
        ),
        emit=emitted.append,
    )
    base = datetime(2026, 9, 30, 8, 0, tzinfo=KST)
    for line in args.fixture.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        at = float(item["at"])
        event_time = base + timedelta(seconds=at)
        if item["type"] == "DOOR_RAW":
            gateway.process_door_raw(int(item["raw"]), at, event_time)
        elif item["type"] == "TICK":
            gateway.advance(at, event_time)
        else:
            raise SystemExit(f"unsupported replay item: {item['type']}")
    summary = {
        "raw_input_count": sum(event["type"] == "RAW_DOOR_INPUT" for event in emitted),
        "confirmed_count": len(ingest.door_events),
        "appliance_event_count": len(ingest.door_events),
        "refrigerator_usage_count": sum(
            event["state"] == "OPEN" for event in ingest.door_events
        ),
        "states": [event["state"] for event in ingest.door_events],
        "one_episode": (
            len(ingest.door_events) == 2
            and ingest.door_events[0]["episode_id"] == ingest.door_events[1]["episode_id"]
        ),
        "db_writes": 0,
        "episode_state": gateway.status()["door_episode_state"],
        "diagnostics": gateway.status()["door_diagnostics"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["states"] == ["OPEN", "CLOSED"] and summary["one_episode"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
