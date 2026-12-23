import csv
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "back" / "src"))

from behavior.preprocess_behavior_csi import (  # noqa: E402
    EXPECTED_CHANNEL,
    EXPECTED_MAC,
    FEATURE_NAMES,
    SOURCE_TO_MODEL_CLASS,
    preprocess_config,
)
from realtime.behavior_state_machine import BehaviorStateMachine  # noqa: E402
from realtime.csi_behavior_runtime import (  # noqa: E402
    StreamingBehaviorInference,
    replay_csv,
)


class FixedEstimator:
    classes_ = np.asarray(["NO_MOVEMENT", "SIT_STAND", "WALKING"])

    def __init__(self, probabilities=(0.05, 0.05, 0.90)):
        self.probabilities = np.asarray(probabilities, dtype=np.float64)

    def predict_proba(self, features):
        return np.tile(self.probabilities, (len(features), 1))


def artifact(probabilities=(0.05, 0.05, 0.90), threshold=0.6):
    return {
        "model_version": "test-model",
        "estimator": FixedEstimator(probabilities),
        "preprocess_config": preprocess_config(),
        "feature_names": list(FEATURE_NAMES),
        "source_to_model_class": SOURCE_TO_MODEL_CLASS,
        "confidence_threshold": threshold,
    }


class BehaviorStateMachineTests(unittest.TestCase):
    def test_low_confidence_becomes_unknown_after_three_predictions(self):
        machine = BehaviorStateMachine(0.8)
        self.assertIsNone(machine.update("WALKING", 0.7))
        self.assertIsNone(machine.update("WALKING", 0.7))
        self.assertEqual(machine.update("WALKING", 0.7), "UNKNOWN")

    def test_three_predictions_required_and_duplicate_state_not_emitted(self):
        machine = BehaviorStateMachine(0.6)
        self.assertIsNone(machine.update("WALKING", 0.9))
        self.assertIsNone(machine.update("WALKING", 0.9))
        self.assertEqual(machine.update("WALKING", 0.9), "WALKING")
        self.assertIsNone(machine.update("WALKING", 0.9))


class StreamingRuntimeTests(unittest.TestCase):
    @staticmethod
    def packet(second):
        values = np.empty(128, dtype=np.float32)
        carriers = np.arange(64, dtype=np.float32)
        values[0::2] = np.round(10 * np.sin(second + carriers / 11))
        values[1::2] = np.round(10 * np.cos(second + carriers / 11))
        return values

    def test_warmup_and_three_inferences_before_confirmation(self):
        engine = StreamingBehaviorInference(artifact())
        changes = []
        for index in range(36):
            changed = engine.add_packet(index / 10, self.packet(index / 10), -50)
            if changed is not None:
                changes.append(changed)
        self.assertEqual(changes, [("WALKING", 0.9)])

    @staticmethod
    def _write_replay(path: Path):
        fields = [
            "received_at", "site_id", "session_id", "label", "type", "mac",
            "channel", "len", "rssi", "data",
        ]
        with path.open("w", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(output, fieldnames=fields)
            writer.writeheader()
            for index in range(60):
                second = index / 10
                values = []
                for carrier in range(64):
                    values.extend(
                        [
                            int(round(10 * np.sin(second + carrier / 11))),
                            int(round(10 * np.cos(second + carrier / 11))),
                        ]
                    )
                writer.writerow(
                    {
                        "received_at": f"2026-09-30T00:00:{second:06.3f}+00:00",
                        "site_id": "home_23",
                        "session_id": "replay-test",
                        "label": "movement_walk",
                        "type": "CSI_DATA",
                        "mac": EXPECTED_MAC,
                        "channel": EXPECTED_CHANNEL,
                        "len": 128,
                        "rssi": -50,
                        "data": json.dumps(values),
                    }
                )

    def test_csv_replay_validates_final_stable_state_without_sleeping(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "replay.csv"
            self._write_replay(path)
            output = io.StringIO()
            result = replay_csv(
                path,
                artifact(),
                speed=0,
                site_id="home_23",
                sensor_id="sensor-test",
                location="주방",
                output=output,
                sleeper=lambda _: self.fail("speed=0 must not sleep"),
            )
        self.assertTrue(result["matched"])
        self.assertEqual(result["final_state"], "WALKING")
        self.assertEqual(result["events_emitted"], 1)
        self.assertEqual(len(output.getvalue().strip().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
