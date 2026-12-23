import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

import joblib
import numpy as np


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "back" / "src"))

from behavior import preprocess_behavior_csi as behavior  # noqa: E402


class BehaviorManifestTests(unittest.TestCase):
    def test_manifest_selects_exactly_15_sessions_per_class(self):
        selected = behavior.select_sessions()
        counts = {}
        for item in selected:
            counts[item.source_label] = counts.get(item.source_label, 0) + 1
        self.assertEqual(
            counts,
            {
                "movement_sit_stand": 15,
                "movement_walk": 15,
                "no_movement": 15,
            },
        )
        self.assertEqual(len(selected), 45)

    def test_exclusions_and_door_csvs_are_never_selected(self):
        selected = behavior.select_sessions()
        ids = {item.session_id for item in selected}
        self.assertTrue(behavior.EXCLUDED_SIT_STAND.isdisjoint(ids))
        self.assertTrue(behavior.EXCLUDED_NO_MOVEMENT.isdisjoint(ids))
        self.assertTrue(all(not str(item.source_csv).endswith(".door.csv") for item in selected))

    def test_split_is_session_level_balanced_and_leak_free(self):
        selected = behavior.select_sessions()
        split_ids = {
            split: {item.session_id for item in selected if item.split == split}
            for split in behavior.SPLIT_COUNTS
        }
        self.assertFalse(split_ids["train"] & split_ids["validation"])
        self.assertFalse(split_ids["train"] & split_ids["test"])
        self.assertFalse(split_ids["validation"] & split_ids["test"])
        for model_class in behavior.SOURCE_TO_MODEL_CLASS.values():
            self.assertEqual(
                {
                    split: sum(
                        item.model_class == model_class and item.split == split
                        for item in selected
                    )
                    for split in behavior.SPLIT_COUNTS
                },
                behavior.SPLIT_COUNTS,
            )

    def test_actual_dataset_build_is_deterministic(self):
        with tempfile.TemporaryDirectory() as first_dir, tempfile.TemporaryDirectory() as second_dir:
            first_manifest = behavior.build_dataset(output_root=Path(first_dir))
            second_manifest = behavior.build_dataset(output_root=Path(second_dir))
            self.assertEqual(first_manifest, second_manifest)
            with (
                np.load(Path(first_dir) / "behavior_windows.npz", allow_pickle=False) as first,
                np.load(Path(second_dir) / "behavior_windows.npz", allow_pickle=False) as second,
            ):
                self.assertEqual(set(first.files), set(second.files))
                for name in first.files:
                    np.testing.assert_array_equal(first[name], second[name])


class BehaviorPreprocessTests(unittest.TestCase):
    def test_fixed_52_active_subcarriers(self):
        self.assertEqual(
            behavior.ACTIVE_SUBCARRIERS.tolist(),
            list(range(6, 32)) + list(range(33, 59)),
        )
        self.assertEqual(len(behavior.ACTIVE_SUBCARRIERS), 52)

    def test_iq_pairs_become_amplitudes(self):
        row = np.zeros((1, 128), dtype=np.float32)
        row[0, 0:4] = [3, 4, 5, 12]
        amplitude = behavior.iq_to_amplitude(row)
        self.assertEqual(amplitude.shape, (1, 64))
        np.testing.assert_allclose(amplitude[0, :2], [5, 13])

    @staticmethod
    def _write_synthetic_session(root: Path):
        session_id = "synthetic-session"
        csv_path = root / f"{session_id}.csv"
        metadata_path = root / f"{session_id}.json"
        fields = [
            "received_at", "site_id", "session_id", "label", "mac", "channel",
            "len", "rssi", "data",
        ]
        base = np.datetime64("2026-09-30T00:00:00.000000")
        with csv_path.open("w", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(output, fieldnames=fields)
            writer.writeheader()
            for index in range(300):
                second = index / 10
                if 10.0 < second < 10.8:
                    continue
                csi = []
                for carrier in range(64):
                    csi.extend(
                        [
                            int(10 * np.sin(second + carrier / 10)),
                            int(10 * np.cos(second + carrier / 10)),
                        ]
                    )
                timestamp = base + np.timedelta64(index * 100, "ms")
                writer.writerow(
                    {
                        "received_at": str(timestamp) + "+00:00",
                        "site_id": behavior.SITE_ID,
                        "session_id": session_id,
                        "label": "movement_walk",
                        "mac": behavior.EXPECTED_MAC,
                        "channel": behavior.EXPECTED_CHANNEL,
                        "len": 128,
                        "rssi": -50 + index % 3,
                        "data": json.dumps(csi),
                    }
                )
        metadata_path.write_text(
            json.dumps(
                {
                    "site_id": behavior.SITE_ID,
                    "session_id": session_id,
                    "label": "movement_walk",
                    "parse_failed_rows": 0,
                }
            ),
            encoding="utf-8",
        )
        return behavior.SessionSelection(
            session_id=session_id,
            source_label="movement_walk",
            model_class="WALKING",
            source_csv=csv_path,
            metadata_path=metadata_path,
            split="train",
        )

    def test_resample_crop_window_stride_and_gap_removal_are_deterministic(self):
        with tempfile.TemporaryDirectory() as temporary:
            selection = self._write_synthetic_session(Path(temporary))
            first = behavior.process_session(selection)
            second = behavior.process_session(selection)

        self.assertEqual(first.candidate_windows, 37)
        self.assertGreater(first.removed_invalid_gap_windows, 0)
        self.assertTrue(np.all(first.window_starts >= 5.0))
        self.assertTrue(np.all(first.window_starts <= 23.0))
        np.testing.assert_allclose(
            (first.window_starts - behavior.CROP_START_SECONDS) / behavior.STRIDE_SECONDS,
            np.round(
                (first.window_starts - behavior.CROP_START_SECONDS)
                / behavior.STRIDE_SECONDS
            ),
        )
        self.assertFalse(
            any(start < 10.8 and start + 2.0 > 10.0 for start in first.window_starts)
        )
        np.testing.assert_array_equal(first.windows, second.windows)
        np.testing.assert_array_equal(first.features, second.features)
        self.assertTrue(np.all(np.isfinite(first.windows)))
        self.assertTrue(np.all(np.isfinite(first.features)))

    def test_model_artifact_carries_preprocessing_and_class_mapping(self):
        model_path = PROJECT_ROOT / "back/models/behavior/home23_behavior_v1.joblib"
        self.assertTrue(model_path.is_file(), "run train_behavior_model.py first")
        artifact = joblib.load(model_path)
        self.assertEqual(
            artifact["preprocess_config"]["active_subcarrier_indices"],
            behavior.ACTIVE_SUBCARRIERS.tolist(),
        )
        self.assertEqual(artifact["feature_names"], list(behavior.FEATURE_NAMES))
        self.assertEqual(artifact["source_to_model_class"], behavior.SOURCE_TO_MODEL_CLASS)


if __name__ == "__main__":
    unittest.main()
