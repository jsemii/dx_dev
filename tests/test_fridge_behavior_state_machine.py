import io
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "back" / "src"))

from realtime.csi_activity_runtime import (  # noqa: E402
    ActivityDoorCoordinator,
    LocalEventSink,
    replay_scenario,
)
from realtime.door_debouncer import DoorDebouncer  # noqa: E402
from realtime.fridge_behavior_state_machine import (  # noqa: E402
    COMPLETED,
    DOOR_OPEN_OBSERVING,
    GUIDANCE_REQUIRED,
    IDLE,
    UNANSWERED,
    FridgeBehaviorStateMachine,
)


KST = ZoneInfo("Asia/Seoul")
BASE = datetime(2026, 9, 30, 12, 0, 0, tzinfo=KST)


def at(seconds):
    return BASE + timedelta(seconds=seconds)


class DoorDebouncerTests(unittest.TestCase):
    def test_first_raw_only_initializes_and_500ms_confirms_transition(self):
        door = DoorDebouncer(debounce_ms=500, reverse_guard_ms=1000)
        self.assertIsNone(door.input_raw(0, 0.0, at(0)))
        self.assertEqual(door.confirmed_state, "CLOSED")
        self.assertIsNone(door.input_raw(1, 1.0, at(1)))
        self.assertIsNone(door.advance(1.49, at(1.49)))
        change = door.advance(1.5, at(1.5))
        self.assertEqual(change.state, "OPEN")

    def test_duplicate_bounce_and_out_of_order_are_ignored(self):
        door = DoorDebouncer(debounce_ms=500, reverse_guard_ms=1000)
        door.input_raw(0, 0.0, at(0))
        door.input_raw(1, 1.0, at(1))
        door.input_raw(0, 1.2, at(1.2))
        door.input_raw(0, 1.3, at(1.3))
        door.input_raw(1, 0.5, at(0.5))
        self.assertEqual(door.confirmed_state, "CLOSED")
        self.assertIsNone(door.pending_state)
        self.assertGreaterEqual(door.diagnostics["bounce_candidates"], 1)
        self.assertEqual(door.diagnostics["ignored_out_of_order"], 1)


class FridgeStateMachineTests(unittest.TestCase):
    def test_restart_with_open_initial_state_does_not_start_scenario(self):
        sink = LocalEventSink(io.StringIO())
        coordinator = ActivityDoorCoordinator(sink.emit)
        coordinator.door_raw(1, 0, at(0))
        self.assertEqual(sink.events, [])
        self.assertEqual(coordinator.machine.state, IDLE)
        self.assertEqual(coordinator.machine.door_state, "OPEN")

    def test_normal_scenario_never_requests_guidance(self):
        machine = FridgeBehaviorStateMachine()
        machine.handle_door("CLOSED", 0, at(0))
        machine.handle_door("OPEN", 1, at(1))
        self.assertEqual(machine.state, DOOR_OPEN_OBSERVING)
        machine.handle_door("CLOSED", 4, at(4))
        events = machine.handle_behavior("ACTIVE", 5, at(5), 0.9)
        self.assertEqual([event["type"] for event in events], ["NORMAL_BEHAVIOR_CONFIRMED"])
        self.assertEqual(machine.state, IDLE)

    def test_late_close_cannot_become_normal_behavior(self):
        machine = FridgeBehaviorStateMachine()
        machine.handle_door("CLOSED", 0, at(0))
        machine.handle_door("OPEN", 1, at(1))
        machine.handle_door("CLOSED", 12, at(12))
        events = machine.handle_behavior("ACTIVE", 13, at(13), 0.9)
        self.assertEqual(events, [])
        self.assertEqual(machine.state, IDLE)

    def test_guidance_exactly_once_then_completed_after_both_responses(self):
        machine = FridgeBehaviorStateMachine()
        machine.handle_door("CLOSED", 0, at(0))
        machine.handle_door("OPEN", 1, at(1))
        machine.handle_behavior("NO_MOVEMENT", 2, at(2), 0.95)
        events = machine.tick(11, at(11))
        self.assertEqual([event["type"] for event in events], ["GUIDANCE_REQUIRED"])
        self.assertEqual(machine.state, GUIDANCE_REQUIRED)
        self.assertEqual(machine.tick(11.5, at(11.5)), [])
        machine.handle_guidance_played(12, at(12))
        self.assertEqual(machine.handle_behavior("ACTIVE", 13, at(13), 0.9), [])
        events = machine.handle_door("CLOSED", 14, at(14))
        self.assertEqual([event["type"] for event in events], ["CARE_RESPONSE_CONFIRMED"])
        self.assertEqual(machine.state, COMPLETED)

    def test_activity_before_guidance_is_not_reused(self):
        machine = FridgeBehaviorStateMachine()
        machine.handle_door("CLOSED", 0, at(0))
        machine.handle_behavior("ACTIVE", 0.5, at(0.5), 0.9)
        machine.handle_door("OPEN", 1, at(1))
        machine.handle_behavior("NO_MOVEMENT", 2, at(2), 0.9)
        machine.tick(11, at(11))
        machine.handle_guidance_played(12, at(12))
        self.assertEqual(machine.handle_door("CLOSED", 13, at(13)), [])
        self.assertNotEqual(machine.state, COMPLETED)

    def test_timeout_and_late_activity_never_complete(self):
        machine = FridgeBehaviorStateMachine()
        machine.handle_door("CLOSED", 0, at(0))
        machine.handle_door("OPEN", 1, at(1))
        machine.handle_behavior("NO_MOVEMENT", 2, at(2), 0.9)
        machine.tick(11, at(11))
        machine.handle_guidance_played(12, at(12))
        events = machine.tick(42, at(42))
        self.assertEqual([event["type"] for event in events], ["CARE_RESPONSE_TIMEOUT"])
        self.assertEqual(machine.state, UNANSWERED)
        self.assertEqual(machine.handle_behavior("ACTIVE", 43, at(43), 0.99), [])
        self.assertEqual(machine.state, UNANSWERED)

    def test_terminal_state_accepts_next_close_then_open_as_new_scenario(self):
        machine = FridgeBehaviorStateMachine()
        machine.handle_door("CLOSED", 0, at(0))
        machine.handle_door("OPEN", 1, at(1))
        machine.handle_behavior("NO_MOVEMENT", 2, at(2), 0.9)
        machine.tick(11, at(11))
        machine.handle_guidance_played(12, at(12))
        machine.tick(42, at(42))
        machine.handle_door("CLOSED", 43, at(43))
        machine.handle_door("OPEN", 44, at(44))
        self.assertEqual(machine.state, DOOR_OPEN_OBSERVING)
        self.assertEqual(machine.door_open_at, 44)


class ScenarioReplayTests(unittest.TestCase):
    FIXTURES = PROJECT_ROOT / "tests/fixtures/activity"

    def replay(self, name):
        sink = LocalEventSink(io.StringIO())
        result = replay_scenario(self.FIXTURES / name, sink=sink)
        return sink.events, result

    def test_normal_fixture(self):
        events, _ = self.replay("normal_scenario.jsonl")
        types = [event["type"] for event in events]
        self.assertEqual(types.count("NORMAL_BEHAVIOR_CONFIRMED"), 1)
        self.assertEqual(types.count("GUIDANCE_REQUIRED"), 0)

    def test_abnormal_then_completed_fixture(self):
        events, _ = self.replay("abnormal_then_completed_scenario.jsonl")
        types = [event["type"] for event in events]
        self.assertEqual(types.count("GUIDANCE_REQUIRED"), 1)
        self.assertEqual(types.count("CARE_RESPONSE_CONFIRMED"), 1)

    def test_abnormal_unanswered_fixture(self):
        events, _ = self.replay("abnormal_unanswered_scenario.jsonl")
        types = [event["type"] for event in events]
        self.assertEqual(types.count("GUIDANCE_REQUIRED"), 1)
        self.assertEqual(types.count("CARE_RESPONSE_TIMEOUT"), 1)
        self.assertEqual(types.count("CARE_RESPONSE_CONFIRMED"), 0)

    def test_door_bounce_fixture_starts_no_fake_scenario(self):
        events, result = self.replay("door_bounce_scenario.jsonl")
        self.assertNotIn("DOOR_STATE_CHANGED", [event["type"] for event in events])
        self.assertEqual(result["diagnostics"]["state_machine"]["state"], IDLE)
        self.assertEqual(result["diagnostics"]["state_machine"]["door_state"], "CLOSED")
        self.assertGreaterEqual(
            result["diagnostics"]["door"]["bounce_candidates"], 1
        )

    def test_out_of_order_fixture_cannot_complete(self):
        events, result = self.replay("out_of_order_scenario.jsonl")
        types = [event["type"] for event in events]
        self.assertNotIn("NORMAL_BEHAVIOR_CONFIRMED", types)
        self.assertNotIn("CARE_RESPONSE_CONFIRMED", types)
        self.assertGreaterEqual(
            result["diagnostics"]["door"]["ignored_out_of_order"], 1
        )
        self.assertGreaterEqual(
            result["diagnostics"]["state_machine"]["ignored_out_of_order"], 1
        )


if __name__ == "__main__":
    unittest.main()
