import json
import sys
import unittest
from pathlib import Path

import joblib
import numpy as np


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "back" / "src"))

from behavior.preprocess_behavior_csi import FEATURE_NAMES, select_sessions  # noqa: E402
from behavior.train_activity_binary_model import (  # noqa: E402
    SOURCE_TO_BINARY_CLASS,
)
from realtime.behavior_state_machine import BehaviorStateMachine  # noqa: E402


class BinaryDatasetTests(unittest.TestCase):
    def test_reuses_original_45_sessions_and_splits_without_leakage(self):
        selected = select_sessions()
        self.assertEqual(len(selected), 45)
        split_ids = {
            split: {item.session_id for item in selected if item.split == split}
            for split in ("train", "validation", "test")
        }
        self.assertEqual(
            {split: len(ids) for split, ids in split_ids.items()},
            {"train": 30, "validation": 6, "test": 9},
        )
        self.assertFalse(split_ids["train"] & split_ids["validation"])
        self.assertFalse(split_ids["train"] & split_ids["test"])
        self.assertFalse(split_ids["validation"] & split_ids["test"])

    def test_binary_label_mapping(self):
        self.assertEqual(
            SOURCE_TO_BINARY_CLASS,
            {
                "no_movement": "NO_MOVEMENT",
                "movement_sit_stand": "ACTIVE",
                "movement_walk": "ACTIVE",
            },
        )

    def test_binary_artifact_preserves_preprocessing_and_class_mapping(self):
        binary_path = (
            PROJECT_ROOT
            / "back/models/behavior/home23_activity_binary_v1.joblib"
        )
        three_class_path = (
            PROJECT_ROOT / "back/models/behavior/home23_behavior_v1.joblib"
        )
        self.assertTrue(binary_path.is_file())
        self.assertTrue(three_class_path.is_file())
        artifact = joblib.load(binary_path)
        self.assertEqual(artifact["model_version"], "home23_activity_binary_v1")
        self.assertEqual(artifact["source_to_model_class"], SOURCE_TO_BINARY_CLASS)
        self.assertEqual(artifact["feature_names"], list(FEATURE_NAMES))
        self.assertEqual(set(artifact["estimator"].classes_), {"ACTIVE", "NO_MOVEMENT"})

    def test_binary_split_matches_saved_three_class_dataset(self):
        dataset_path = (
            PROJECT_ROOT
            / "back/data/processed/home_23/behavior/behavior_windows.npz"
        )
        with np.load(dataset_path, allow_pickle=False) as dataset:
            source_labels = dataset["source_labels"].astype(str)
            sessions = dataset["session_ids"].astype(str)
            splits = dataset["splits"].astype(str)
        binary = np.asarray([SOURCE_TO_BINARY_CLASS[label] for label in source_labels])
        self.assertEqual(set(binary), {"ACTIVE", "NO_MOVEMENT"})
        for split, expected in (("train", 30), ("validation", 6), ("test", 9)):
            self.assertEqual(len(set(sessions[splits == split])), expected)


class BinaryStabilizationTests(unittest.TestCase):
    def test_confidence_and_three_consecutive_predictions(self):
        machine = BehaviorStateMachine(confidence_threshold=0.75)
        self.assertIsNone(machine.update("ACTIVE", 0.90))
        self.assertIsNone(machine.update("ACTIVE", 0.90))
        self.assertEqual(machine.update("ACTIVE", 0.90), "ACTIVE")
        self.assertIsNone(machine.update("NO_MOVEMENT", 0.60))
        self.assertIsNone(machine.update("NO_MOVEMENT", 0.60))
        self.assertEqual(machine.update("NO_MOVEMENT", 0.60), "UNKNOWN")


if __name__ == "__main__":
    unittest.main()
