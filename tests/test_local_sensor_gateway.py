import sys
import json
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "back" / "src"))

from realtime.local_sensor_gateway import (  # noqa: E402
    GatewayConfig,
    GatewayError,
    GuidancePlaybackError,
    LocalSensorGateway,
    SENSOR_MEAL_GUIDANCE_TEXT,
    parse_args,
)


KST = ZoneInfo("Asia/Seoul")
BASE = datetime(2026, 9, 30, 8, 0, tzinfo=KST)


def wall(seconds):
    return BASE + timedelta(seconds=seconds)


class FakeIngest:
    def __init__(self):
        self.door = []
        self.guidance = []
        self.completed = []
        self.unanswered = []
        self._event_ids = set()

    def append_door_event(self, payload):
        status = "duplicate" if payload["event_id"] in self._event_ids else "inserted"
        self._event_ids.add(payload["event_id"])
        if status == "inserted":
            self.door.append(dict(payload))
        return {"status": status}

    def create_guidance(self, payload):
        self.guidance.append(dict(payload))
        return {"status": "inserted", "reporting_id": f"guidance-{payload['care_event_id']}"}

    def complete_care(self, payload):
        self.completed.append(dict(payload))
        return {"status": "updated", "reporting_id": f"response-{payload['care_event_id']}"}

    def mark_unanswered(self, payload):
        self.unanswered.append(dict(payload))
        return {"status": "updated"}


class FakePlayback:
    def __init__(self, *, failure=None):
        self.calls = []
        self.failure = failure

    def play_guidance(self, payload):
        self.calls.append(dict(payload))
        if self.failure:
            raise GuidancePlaybackError(self.failure)
        return {
            "status": "PLAYBACK_CONFIRMED",
            "request_id": payload["request_id"],
            "started_at": wall(8).isoformat(),
        }


class LocalSensorGatewayTests(unittest.TestCase):
    def make_gateway(self, *, guidance_playback=None, background_runner=None, **overrides):
        ingest = FakeIngest()
        events = []
        values = dict(
            open_stable_ms=500,
            close_stable_ms=1000,
            rearm_closed_ms=2000,
            episode_cooldown_seconds=15,
            observe_seconds=2,
            warmup_seconds=1,
            no_movement_ratio=0.7,
            min_valid_windows=3,
            response_timeout_seconds=5,
        )
        values.update(overrides)
        config = GatewayConfig(**values)
        return LocalSensorGateway(
            ingest,
            config=config,
            emit=events.append,
            guidance_playback=guidance_playback,
            background_runner=background_runner,
        ), ingest, events

    def initialize_closed_and_open(self, gateway):
        gateway.process_door_raw(0, 0.0, wall(0))
        gateway.advance(2.0, wall(2))
        gateway.process_door_raw(1, 3.0, wall(3))
        gateway.advance(3.5, wall(3.5))

    def test_replay_bounce_emits_one_open_and_one_close_with_one_episode(self):
        gateway, ingest, events = self.make_gateway()
        gateway.process_door_raw(0, 0.0, wall(0))
        gateway.advance(2.0, wall(2))
        # One real OPEN, followed by 39-135 ms reverse noise.
        gateway.process_door_raw(1, 3.0, wall(3))
        gateway.process_door_raw(0, 3.039, wall(3.039))
        gateway.process_door_raw(1, 3.135, wall(3.135))
        gateway.advance(3.635, wall(3.635))
        gateway.process_door_raw(0, 6.0, wall(6))
        gateway.advance(7.0, wall(7))

        self.assertEqual([item["state"] for item in ingest.door], ["OPEN", "CLOSED"])
        self.assertEqual(ingest.door[0]["episode_id"], ingest.door[1]["episode_id"])
        self.assertEqual(gateway.status()["confirmed_door_events"], 2)
        raw = [item for item in events if item["type"] == "RAW_DOOR_INPUT"]
        confirmed = [item for item in events if item["type"] == "CONFIRMED_DOOR_EVENT"]
        self.assertEqual(len(raw), 5)
        self.assertEqual(len(confirmed), 2)

    def test_initial_open_is_never_stored_and_close_only_arms_sensor(self):
        gateway, ingest, _ = self.make_gateway()
        gateway.process_door_raw(1, 0, wall(0))
        self.assertFalse(gateway.status()["sensor_ready"])
        gateway.process_door_raw(0, 1, wall(1))
        gateway.advance(2.9, wall(2.9))
        self.assertFalse(gateway.status()["sensor_ready"])
        gateway.advance(3.0, wall(3))
        self.assertTrue(gateway.status()["sensor_ready"])
        self.assertEqual(ingest.door, [])
        with self.assertRaisesRegex(GatewayError, "refrigerator_not_open"):
            gateway.start_observation(3.1, wall(3.1))

    def test_episode_cooldown_suppresses_edges_and_rearms_after_stable_closed(self):
        gateway, ingest, _ = self.make_gateway()
        self.initialize_closed_and_open(gateway)
        gateway.process_door_raw(0, 5, wall(5))
        gateway.advance(6, wall(6))
        self.assertEqual([item["state"] for item in ingest.door], ["OPEN", "CLOSED"])
        self.assertEqual(gateway.status()["door_episode_state"], "COOLDOWN")

        # Long OPEN/CLOSED noise during the 15-second cooldown is diagnostic only.
        gateway.process_door_raw(1, 8, wall(8))
        gateway.advance(9, wall(9))
        gateway.process_door_raw(0, 10, wall(10))
        gateway.advance(11, wall(11))
        self.assertEqual(len(ingest.door), 2)

        gateway.advance(21, wall(21))
        self.assertFalse(gateway.status()["sensor_ready"])
        gateway.advance(23, wall(23))
        self.assertTrue(gateway.status()["sensor_ready"])
        self.assertEqual(gateway.status()["door_episode_state"], "READY")

        gateway.process_door_raw(1, 24, wall(24))
        gateway.advance(24.5, wall(24.5))
        self.assertEqual(len(ingest.door), 3)
        self.assertNotEqual(ingest.door[0]["episode_id"], ingest.door[2]["episode_id"])

    def test_captured_long_noise_is_one_episode_with_calibrated_cooldown(self):
        gateway, ingest, _ = self.make_gateway(episode_cooldown_seconds=300)
        fixture = PROJECT_ROOT / "tests/fixtures/activity/door_actual_long_noise_20260930.jsonl"
        for raw_line in fixture.read_text(encoding="utf-8").splitlines():
            item = json.loads(raw_line)
            second = float(item["at"])
            if item["type"] == "DOOR_RAW":
                gateway.process_door_raw(int(item["raw"]), second, wall(second))
            else:
                gateway.advance(second, wall(second))
        self.assertEqual([item["state"] for item in ingest.door], ["OPEN", "CLOSED"])
        self.assertEqual(ingest.door[0]["episode_id"], ingest.door[1]["episode_id"])
        self.assertEqual(sum(item["state"] == "OPEN" for item in ingest.door), 1)

    def test_no_movement_ratio_creates_guidance_then_ack_and_response_complete(self):
        gateway, ingest, events = self.make_gateway()
        self.initialize_closed_and_open(gateway)
        result = gateway.start_observation(4, wall(4))
        self.assertEqual(result["status"], "OBSERVING")
        gateway.process_inference("NO_MOVEMENT", 0.91, 5.0, wall(5))
        gateway.process_inference("NO_MOVEMENT", 0.92, 5.4, wall(5.4))
        gateway.process_inference("NO_MOVEMENT", 0.92, 5.8, wall(5.8))
        gateway.process_inference("ACTIVE", 0.8, 6.0, wall(6))
        gateway.advance(7.0, wall(7))

        self.assertEqual(len(ingest.guidance), 1)
        care_id = ingest.guidance[0]["care_event_id"]
        status = gateway.status()
        self.assertEqual(status["care"]["status"], "GUIDANCE_REQUIRED")
        gateway.acknowledge_guidance(care_id, 7.1, wall(7.1))
        self.assertEqual(ingest.completed, [])
        gateway.process_door_raw(0, 8.0, wall(8))
        gateway.advance(9.0, wall(9))

        self.assertEqual(len(ingest.completed), 1)
        self.assertEqual(ingest.completed[0]["care_event_id"], care_id)
        self.assertEqual(gateway.status()["care"]["status"], "COMPLETED")
        self.assertIn("CARE_RESPONSE_CONFIRMED", [event["type"] for event in events])

    def test_active_ratio_does_not_create_fake_guidance(self):
        gateway, ingest, _ = self.make_gateway()
        self.initialize_closed_and_open(gateway)
        gateway.start_observation(4, wall(4))
        gateway.process_inference("ACTIVE", 0.9, 5.0, wall(5))
        gateway.process_inference("NO_MOVEMENT", 0.9, 5.5, wall(5.5))
        gateway.process_inference("ACTIVE", 0.9, 6.0, wall(6))
        gateway.advance(7.0, wall(7))
        self.assertEqual(ingest.guidance, [])
        self.assertIsNone(gateway.status()["care"])

    def test_csi_only_observation_needs_no_door_and_creates_no_care_data(self):
        gateway, ingest, events = self.make_gateway(min_valid_windows=2)
        result = gateway.start_observation(
            0,
            wall(0),
            warmup_seconds=0,
            observe_seconds=1,
            csi_only=True,
        )
        self.assertEqual(result["mode"], "CSI_ONLY")
        gateway.process_inference("NO_MOVEMENT", 0.9, 0.2, wall(0.2))
        gateway.process_inference("NO_MOVEMENT", 0.91, 0.8, wall(0.8))
        gateway.advance(1, wall(1))
        completed = [event for event in events if event["type"] == "CSI_OBSERVATION_COMPLETED"]
        self.assertEqual(completed[-1]["decision"], "NO_MOVEMENT")
        self.assertEqual(ingest.guidance, [])
        self.assertIsNone(gateway.status()["care"])

    def test_intermittent_unknown_is_ignored_when_valid_window_ratio_passes(self):
        gateway, ingest, events = self.make_gateway(min_valid_windows=1)
        self.initialize_closed_and_open(gateway)
        gateway.start_observation(4, wall(4))
        gateway.process_inference("UNKNOWN", 0.0, 5.0, wall(5))
        gateway.process_inference("NO_MOVEMENT", 0.9, 5.5, wall(5.5))
        gateway.advance(7.0, wall(7))
        self.assertEqual(len(ingest.guidance), 1)
        completed = [event for event in events if event["type"] == "CSI_OBSERVATION_COMPLETED"]
        self.assertEqual(completed[-1]["decision"], "NO_MOVEMENT")
        self.assertEqual(completed[-1]["unknown_windows"], 1)

    def test_confirmed_open_auto_starts_once_and_raw_noise_never_starts(self):
        playback = FakePlayback()
        gateway, ingest, events = self.make_gateway(
            auto_observe_on_open=True,
            guidance_playback=playback,
            background_runner=lambda action: action(),
        )
        gateway.process_door_raw(0, 0, wall(0))
        gateway.advance(2, wall(2))
        gateway.process_door_raw(1, 3, wall(3))
        gateway.process_door_raw(0, 3.1, wall(3.1))
        gateway.process_door_raw(1, 3.2, wall(3.2))
        self.assertIsNone(gateway.status()["observation"])
        self.assertEqual(ingest.door, [])

        gateway.advance(3.7, wall(3.7))
        gateway.process_door_raw(1, 3.8, wall(3.8))
        self.assertIsNotNone(gateway.status()["observation"])
        self.assertEqual(len(ingest.door), 1)
        started = [event for event in events if event["type"] == "CSI_OBSERVATION_STARTED"]
        self.assertEqual(len(started), 1)
        with self.assertRaisesRegex(GatewayError, "observation_already_running"):
            gateway.start_observation(4, wall(4))

    def test_auto_no_movement_requests_one_playback_and_ack_waits_for_close(self):
        playback = FakePlayback()
        gateway, ingest, _ = self.make_gateway(
            auto_observe_on_open=True,
            warmup_seconds=0,
            observe_seconds=1,
            min_valid_windows=2,
            guidance_playback=playback,
            background_runner=lambda action: action(),
        )
        self.initialize_closed_and_open(gateway)
        gateway.process_inference("NO_MOVEMENT", 0.95, 3.8, wall(3.8))
        gateway.process_inference("NO_MOVEMENT", 0.96, 4.2, wall(4.2))
        gateway.advance(4.5, wall(4.5))

        self.assertEqual(len(ingest.guidance), 1)
        self.assertEqual(len(playback.calls), 1)
        self.assertEqual(playback.calls[0]["care_type"], "MEAL")
        self.assertEqual(playback.calls[0]["text"], SENSOR_MEAL_GUIDANCE_TEXT)
        self.assertEqual(gateway.status()["care"]["status"], "WAITING_RESPONSE")
        self.assertEqual(ingest.completed, [])

    def test_open_timeout_waits_full_seven_seconds_and_fires_once_without_csi(self):
        playback = FakePlayback()
        gateway, ingest, events = self.make_gateway(
            auto_observe_on_open=True,
            door_open_guidance_seconds=7,
            guidance_playback=playback,
            background_runner=lambda action: action(),
        )
        self.initialize_closed_and_open(gateway)

        gateway.advance(10.4, wall(10.4))
        self.assertEqual(ingest.guidance, [])
        gateway.advance(10.5, wall(10.5))
        gateway.advance(12, wall(12))

        self.assertEqual(len(ingest.guidance), 1)
        self.assertEqual(len(playback.calls), 1)
        self.assertEqual(playback.calls[0]["text"], "엄마~~ 반찬꺼내먹어~~")
        self.assertEqual(
            len([event for event in events if event["type"] == "DOOR_OPEN_TIMEOUT"]), 1
        )
        self.assertEqual(
            len([event for event in events if event["type"] == "GUIDANCE_REQUIRED"]), 1
        )

    def test_confirmed_close_before_timeout_cancels_observation_and_guidance(self):
        playback = FakePlayback()
        gateway, ingest, events = self.make_gateway(
            auto_observe_on_open=True,
            door_open_guidance_seconds=7,
            guidance_playback=playback,
            background_runner=lambda action: action(),
        )
        self.initialize_closed_and_open(gateway)
        gateway.process_door_raw(0, 8.0, wall(8))
        gateway.advance(9.0, wall(9))
        gateway.advance(11.0, wall(11))

        self.assertEqual([item["state"] for item in ingest.door], ["OPEN", "CLOSED"])
        self.assertEqual(ingest.guidance, [])
        self.assertEqual(playback.calls, [])
        self.assertIsNone(gateway.status()["observation"])
        self.assertIn(
            "DOOR_OPEN_TIMEOUT_CANCELLED", [event["type"] for event in events]
        )

    def test_cancelled_guidance_rearms_without_full_episode_cooldown(self):
        gateway, ingest, events = self.make_gateway(
            auto_observe_on_open=True,
            door_open_guidance_seconds=7,
            episode_cooldown_seconds=300,
        )
        self.initialize_closed_and_open(gateway)
        gateway.process_door_raw(0, 8.0, wall(8))
        gateway.advance(9.0, wall(9))
        gateway.advance(9.1, wall(9.1))
        gateway.advance(11.1, wall(11.1))

        self.assertEqual(gateway.status()["door_episode_state"], "READY")
        self.assertEqual(ingest.guidance, [])
        self.assertIn(
            "DOOR_EPISODE_COOLDOWN_RELEASED", [event["type"] for event in events]
        )
        gateway.process_door_raw(1, 12.0, wall(12))
        gateway.advance(12.5, wall(12.5))
        self.assertEqual([item["state"] for item in ingest.door], ["OPEN", "CLOSED", "OPEN"])

    def test_guided_episode_keeps_configured_cooldown(self):
        playback = FakePlayback()
        gateway, _, events = self.make_gateway(
            auto_observe_on_open=True,
            door_open_guidance_seconds=7,
            episode_cooldown_seconds=300,
            guidance_playback=playback,
            background_runner=lambda action: action(),
        )
        self.initialize_closed_and_open(gateway)
        gateway.advance(10.5, wall(10.5))
        gateway.process_door_raw(0, 12.0, wall(12))
        gateway.advance(13.0, wall(13))
        gateway.advance(20.0, wall(20))

        self.assertEqual(gateway.status()["door_episode_state"], "COOLDOWN")
        self.assertNotIn(
            "DOOR_EPISODE_COOLDOWN_RELEASED", [event["type"] for event in events]
        )

    def test_no_movement_and_timeout_at_same_deadline_create_one_guidance(self):
        playback = FakePlayback()
        gateway, ingest, events = self.make_gateway(
            auto_observe_on_open=True,
            warmup_seconds=2,
            observe_seconds=5,
            door_open_guidance_seconds=7,
            min_valid_windows=3,
            guidance_playback=playback,
            background_runner=lambda action: action(),
        )
        self.initialize_closed_and_open(gateway)
        gateway.process_inference("UNKNOWN", 0.0, 5.6, wall(5.6))
        gateway.process_inference("NO_MOVEMENT", 0.95, 6.0, wall(6.0))
        gateway.process_inference("NO_MOVEMENT", 0.95, 7.0, wall(7.0))
        gateway.process_inference("NO_MOVEMENT", 0.95, 8.0, wall(8.0))
        gateway.advance(10.5, wall(10.5))

        self.assertEqual(len(ingest.guidance), 1)
        self.assertEqual(len(playback.calls), 1)
        self.assertEqual(
            len([event for event in events if event["type"] == "GUIDANCE_REQUIRED"]), 1
        )
        self.assertEqual(
            [event for event in events if event["type"] == "GUIDANCE_REQUIRED"][0]["trigger_reason"],
            "CSI_NO_MOVEMENT",
        )

    def test_unknown_or_active_csi_still_uses_open_timeout_fallback(self):
        for inference in ("UNKNOWN", "ACTIVE"):
            with self.subTest(inference=inference):
                playback = FakePlayback()
                gateway, ingest, events = self.make_gateway(
                    auto_observe_on_open=True,
                    door_open_guidance_seconds=7,
                    min_valid_windows=1,
                    guidance_playback=playback,
                    background_runner=lambda action: action(),
                )
                self.initialize_closed_and_open(gateway)
                gateway.process_inference(inference, 0.9, 5.0, wall(5.0))
                gateway.advance(6.5, wall(6.5))
                self.assertEqual(ingest.guidance, [])
                gateway.advance(10.5, wall(10.5))

                self.assertEqual(len(ingest.guidance), 1)
                self.assertEqual(len(playback.calls), 1)
                required = [event for event in events if event["type"] == "GUIDANCE_REQUIRED"]
                self.assertEqual(required[0]["trigger_reason"], "DOOR_OPEN_TIMEOUT")

    def test_close_before_playback_ack_is_saved_and_completes_exactly_once_after_ack(self):
        playback = FakePlayback()
        pending = []
        gateway, ingest, _ = self.make_gateway(
            auto_observe_on_open=True,
            warmup_seconds=0,
            observe_seconds=1,
            min_valid_windows=1,
            guidance_playback=playback,
            background_runner=pending.append,
        )
        self.initialize_closed_and_open(gateway)
        gateway.process_inference("NO_MOVEMENT", 0.95, 4, wall(4))
        gateway.advance(4.5, wall(4.5))
        gateway.process_door_raw(0, 5, wall(5))
        gateway.advance(6, wall(6))
        self.assertEqual(ingest.completed, [])

        pending.pop()()
        self.assertEqual(len(ingest.completed), 1)
        self.assertEqual(ingest.completed[0]["response_event_id"], ingest.door[-1]["event_id"])
        gateway.advance(7, wall(7))
        self.assertEqual(len(ingest.completed), 1)

    def test_playback_failure_never_completes_even_after_close(self):
        playback = FakePlayback(failure="PLAYER_OFFLINE")
        gateway, ingest, events = self.make_gateway(
            auto_observe_on_open=True,
            warmup_seconds=0,
            observe_seconds=1,
            min_valid_windows=1,
            guidance_playback=playback,
            background_runner=lambda action: action(),
        )
        self.initialize_closed_and_open(gateway)
        gateway.process_inference("NO_MOVEMENT", 0.95, 4, wall(4))
        gateway.advance(4.5, wall(4.5))
        gateway.process_door_raw(0, 5, wall(5))
        gateway.advance(6, wall(6))

        self.assertEqual(ingest.completed, [])
        self.assertEqual(gateway.status()["care"]["playback_status"], "FAILED")
        failure = [event for event in events if event["type"] == "GUIDANCE_PLAYBACK_FAILED"][-1]
        self.assertEqual(failure["reason"], "PLAYER_OFFLINE")

    def test_timeout_is_unanswered_and_never_creates_completed_response(self):
        gateway, ingest, _ = self.make_gateway(min_valid_windows=1)
        self.initialize_closed_and_open(gateway)
        gateway.start_observation(4, wall(4), warmup_seconds=0, observe_seconds=1)
        gateway.process_inference("NO_MOVEMENT", 0.95, 4.5, wall(4.5))
        gateway.advance(5.0, wall(5))
        care_id = ingest.guidance[0]["care_event_id"]
        gateway.acknowledge_guidance(care_id, 5.1, wall(5.1))
        gateway.advance(10.1, wall(10.1))
        self.assertEqual(ingest.unanswered, [{"home_id": "home_23", "care_event_id": care_id}])
        self.assertEqual(ingest.completed, [])

    def test_real_close_after_timeout_recovers_unanswered_care(self):
        gateway, ingest, _ = self.make_gateway(min_valid_windows=1)
        self.initialize_closed_and_open(gateway)
        gateway.start_observation(4, wall(4), warmup_seconds=0, observe_seconds=1)
        gateway.process_inference("NO_MOVEMENT", 0.95, 4.5, wall(4.5))
        gateway.advance(5.0, wall(5))
        care_id = ingest.guidance[0]["care_event_id"]
        gateway.acknowledge_guidance(care_id, 5.1, wall(5.1))
        gateway.advance(10.1, wall(10.1))
        self.assertEqual(gateway.status()["care"]["status"], "UNANSWERED")

        gateway.process_door_raw(0, 11, wall(11))
        gateway.advance(12, wall(12))

        self.assertEqual(len(ingest.completed), 1)
        self.assertEqual(ingest.completed[0]["care_event_id"], care_id)
        self.assertEqual(gateway.status()["care"]["status"], "COMPLETED")

    def test_control_client_source_never_imports_or_opens_serial(self):
        source = (PROJECT_ROOT / "back/src/realtime/sensor_gateway_control.py").read_text()
        self.assertNotIn("import serial", source)
        self.assertNotIn("Serial(", source)

    def test_episode_timing_is_configurable_by_environment_and_cli(self):
        with patch.dict(
            "os.environ",
            {
                "DOOR_OPEN_STABLE_MS": "600",
                "DOOR_CLOSE_STABLE_MS": "1100",
                "DOOR_REARM_CLOSED_MS": "2100",
                "DOOR_EPISODE_COOLDOWN_SECONDS": "20",
                "SENSOR_DOOR_OPEN_GUIDANCE_SECONDS": "7.5",
                "SENSOR_RESPONSE_TIMEOUT_SECONDS": "240",
                "SENSOR_AUTO_OBSERVE_ON_OPEN": "true",
            },
        ), patch.object(sys, "argv", ["gateway"]):
            args = parse_args()
        self.assertEqual(
            (
                args.door_open_stable_ms,
                args.door_close_stable_ms,
                args.door_rearm_closed_ms,
                args.door_episode_cooldown_seconds,
                args.door_open_guidance_seconds,
                args.response_timeout_seconds,
                args.auto_observe_on_open,
            ),
            (600, 1100, 2100, 20, 7.5, 240, True),
        )

        with patch.object(
            sys,
            "argv",
            [
                "gateway",
                "--door-open-stable-ms", "700",
                "--door-close-stable-ms", "1200",
                "--door-rearm-closed-ms", "2200",
                "--door-episode-cooldown-seconds", "30",
                "--door-open-guidance-seconds", "8",
                "--response-timeout-seconds", "300",
                "--no-auto-observe-on-open",
            ],
        ):
            args = parse_args()
        self.assertEqual(
            (
                args.door_open_stable_ms,
                args.door_close_stable_ms,
                args.door_rearm_closed_ms,
                args.door_episode_cooldown_seconds,
                args.door_open_guidance_seconds,
                args.response_timeout_seconds,
                args.auto_observe_on_open,
            ),
            (700, 1200, 2200, 30, 8, 300, False),
        )


if __name__ == "__main__":
    unittest.main()
