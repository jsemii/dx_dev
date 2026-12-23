"""Mock end-to-end sensor gateway to care dashboard regression."""

from datetime import date, datetime, timedelta
from pathlib import Path
import sys
import unittest
from zoneinfo import ZoneInfo

from back.api.appliance_api import build_dashboard_response


PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "back" / "src"))

from realtime.local_sensor_gateway import GatewayConfig, LocalSensorGateway  # noqa: E402


KST = ZoneInfo("Asia/Seoul")
BASE = datetime(2026, 9, 30, 8, 0, tzinfo=KST)


class DashboardIngest:
    def __init__(self):
        self.snapshot = {
            "appliance": [{
                "appliance_id": "home_23_refrigerator",
                "appliance_type": "REFRIGERATOR",
                "events": [],
            }],
            "behavior": [],
            "reporting": [],
        }
        self.care = {}

    def append_door_event(self, payload):
        events = self.snapshot["appliance"][0]["events"]
        if any(event["event_id"] == payload["event_id"] for event in events):
            return {"status": "duplicate"}
        events.append({
            "event_id": payload["event_id"],
            "event_time": datetime.fromisoformat(payload["event_time"]).replace(tzinfo=None).isoformat(),
            "event_type": "문 열림" if payload["state"] == "OPEN" else "문 닫힘",
            "episode_id": payload["episode_id"],
            "event_value": None,
            "event_unit": None,
        })
        return {"status": "inserted"}

    def create_guidance(self, payload):
        care_id = payload["care_event_id"]
        if care_id in self.care:
            return {"status": "duplicate"}
        self.care[care_id] = {
            "care_status": "GUIDING",
            "trigger_event_id": payload["trigger_event_id"],
            "response_event_type": None,
            "response_event_id": None,
        }
        self.snapshot["reporting"].append({
            "reporting_id": f"guidance-{payload['care_event_id']}",
            "data_date": "2026-09-30",
            "event_time": payload["guidance_at"],
            "record_type": "event",
            "subject_type": "care",
            "subject": "식사",
            "metric_code": "care_guidance_sent_event",
            "value": 1,
            "unit": "event",
            "data_status": "derived_care_event",
            "evidence": (
                f"source=public.care_event;care_event_id={payload['care_event_id']};step=1;"
                f"trigger_event_type=APPLIANCE;trigger_event_id={payload['trigger_event_id']}"
            ),
        })
        return {"status": "inserted", "reporting_id": f"guidance-{care_id}"}

    def complete_care(self, payload):
        care = self.care[payload["care_event_id"]]
        if care["care_status"] == "COMPLETED":
            return {"status": "duplicate"}
        response = next(
            event
            for event in self.snapshot["appliance"][0]["events"]
            if event["event_id"] == payload["response_event_id"]
        )
        care.update({
            "care_status": "COMPLETED",
            "response_event_type": "APPLIANCE",
            "response_event_id": response["event_id"],
        })
        event_time = response["event_time"]
        self.snapshot["reporting"].append({
            "reporting_id": f"response-{payload['care_event_id']}",
            "data_date": "2026-09-30",
            "event_time": event_time,
            "record_type": "event",
            "subject_type": "care",
            "subject": "식사",
            "metric_code": "care_response_confirmed_event",
            "value": 1,
            "unit": "event",
            "data_status": "derived_care_event",
            "evidence": (
                f"source=public.care_event;care_event_id={payload['care_event_id']};step=2;"
                f"response_event_type=APPLIANCE;response_event_id={payload['response_event_id']}"
            ),
        })
        return {"status": "updated", "reporting_id": f"response-{payload['care_event_id']}"}

    def mark_unanswered(self, payload):
        return {"status": "updated"}


class PipelineTests(unittest.TestCase):
    def test_auto_door_observation_playback_ack_and_close_reach_dashboard(self):
        ingest = DashboardIngest()

        class Playback:
            calls = []

            def play_guidance(self, payload):
                self.calls.append(dict(payload))
                return {
                    "status": "PLAYBACK_CONFIRMED",
                    "request_id": payload["request_id"],
                    "started_at": wall(5.1).isoformat(),
                }

        playback = Playback()
        gateway = LocalSensorGateway(
            ingest,
            config=GatewayConfig(
                open_stable_ms=500,
                close_stable_ms=1000,
                rearm_closed_ms=2000,
                episode_cooldown_seconds=15,
                warmup_seconds=0,
                observe_seconds=1,
                no_movement_ratio=0.7,
                min_valid_windows=2,
                auto_observe_on_open=True,
            ),
            emit=lambda event: None,
            guidance_playback=playback,
            background_runner=lambda action: action(),
        )
        wall = lambda seconds: BASE + timedelta(seconds=seconds)
        gateway.process_door_raw(0, 0, wall(0))
        gateway.advance(2, wall(2))
        gateway.process_door_raw(1, 3, wall(3))
        gateway.advance(3.5, wall(3.5))
        gateway.process_inference("NO_MOVEMENT", 0.95, 3.7, wall(3.7))
        gateway.process_inference("NO_MOVEMENT", 0.93, 4.2, wall(4.2))
        gateway.advance(4.5, wall(4.5))
        care_id = gateway.status()["care"]["care_event_id"]
        gateway.process_door_raw(0, 6, wall(6))
        gateway.advance(7, wall(7))

        dashboard = build_dashboard_response(
            "home_23",
            date(2026, 9, 30),
            ingest.snapshot,
            now=wall(10),
        )
        self.assertEqual(dashboard["products"]["refrigerator"]["value"], 1)
        self.assertEqual(
            [event["action"] for event in dashboard["products"]["refrigerator"]["events"]],
            ["문 열림", "문 닫힘"],
        )
        self.assertEqual(dashboard["care_overview"]["completed_count"], 1)
        self.assertEqual(dashboard["recent_care"][0]["title"], "주방에서 식사를 안내했어요.")
        self.assertEqual(dashboard["recent_care"][0]["detail"], "식사 준비 행동이 확인됐어요.")
        self.assertEqual(dashboard["recent_care"][0]["response_source_type"], "APPLIANCE")
        self.assertEqual(ingest.snapshot["behavior"], [])
        self.assertEqual(ingest.care[care_id]["care_status"], "COMPLETED")
        self.assertEqual(len(playback.calls), 1)
        self.assertEqual(playback.calls[0]["text"], "엄마~~ 반찬꺼내먹어~~")
        self.assertEqual(len(ingest.snapshot["reporting"]), 2)


if __name__ == "__main__":
    unittest.main()
