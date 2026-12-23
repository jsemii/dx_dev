#!/usr/bin/env python3
"""Build a deterministic, session-split behavior dataset from ESP-CSI CSVs."""

from __future__ import annotations

import argparse
import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd
from scipy.ndimage import median_filter


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RAW_ROOT = PROJECT_ROOT / "data/raw/home_23/2026-09-30"
DEFAULT_METADATA_ROOT = PROJECT_ROOT / "data/metadata"
DEFAULT_OUTPUT_ROOT = PROJECT_ROOT / "data/processed/home_23/behavior"

SITE_ID = "home_23"
EXPECTED_MAC = "02:00:00:00:00:01"
EXPECTED_CHANNEL = 11
EXPECTED_CSI_LENGTH = 128
MIN_VALID_ROWS = 180
MAX_QUALITY_GAP_SECONDS = 1.0
MAX_PARSE_FAILURES = 2
MIN_DURATION_SECONDS = 28.0
MAX_DURATION_SECONDS = 32.0
INVALID_GAP_SECONDS = 0.5
SAMPLE_RATE_HZ = 10
CROP_START_SECONDS = 5.0
CROP_END_SECONDS = 25.0
WINDOW_SECONDS = 2.0
STRIDE_SECONDS = 0.5
WINDOW_SAMPLES = int(WINDOW_SECONDS * SAMPLE_RATE_HZ)
STRIDE_SAMPLES = int(STRIDE_SECONDS * SAMPLE_RATE_HZ)
ACTIVE_SUBCARRIERS = np.asarray(
    list(range(6, 32)) + list(range(33, 59)), dtype=np.int16
)
SPLIT_SEED = 230930
SPLIT_COUNTS = {"train": 10, "validation": 2, "test": 3}

SOURCE_TO_MODEL_CLASS = {
    "no_movement": "NO_MOVEMENT",
    "movement_sit_stand": "SIT_STAND",
    "movement_walk": "WALKING",
}

SIT_STAND_SESSIONS = (
    "20260930T015937.406803Z-210ba224",
    "20260930T020029.384037Z-3a7c5659",
    "20260930T020129.272587Z-97399a1d",
    "20260930T020218.112612Z-b8ecfc3e",
    "20260930T020258.435406Z-757b1c89",
    "20260930T020339.404247Z-f68ee5ca",
    "20260930T020841.895884Z-dccc7271",
    "20260930T020922.561499Z-e98fadee",
    "20260930T021002.605647Z-8ea054e8",
    "20260930T021041.447712Z-f6f1d553",
    "20260930T021122.757333Z-c12d6caf",
    "20260930T021201.732776Z-9176b413",
    "20260930T021446.934004Z-0b54a3da",
    "20260930T021600.236605Z-9003fdf6",
    "20260930T021638.133216Z-1f936fa0",
)
EXCLUDED_SIT_STAND = {
    "20260930T005652.209746Z-7e604669",
    "20260930T010917.610934Z-f1253cff",
}
EXCLUDED_NO_MOVEMENT = {"20260930T023452.013066Z-9fbcf453"}

FEATURE_NAMES = (
    "abs_diff_mean",
    "abs_diff_std",
    "abs_diff_p90",
    "subcarrier_std_mean",
    "subcarrier_std_std",
    "subcarrier_std_p90",
    "subcarrier_mad_mean",
    "subcarrier_mad_std",
    "subcarrier_mad_p90",
    "temporal_diff_energy",
    "band_energy_0_5_1_5_hz",
    "band_energy_1_5_3_0_hz",
    "band_energy_3_0_4_5_hz",
    "rssi_mean",
    "rssi_std",
    "rssi_range",
)


@dataclass(frozen=True)
class SessionSelection:
    session_id: str
    source_label: str
    model_class: str
    source_csv: Path
    metadata_path: Path
    split: str


@dataclass(frozen=True)
class ProcessedSession:
    windows: np.ndarray
    features: np.ndarray
    window_starts: np.ndarray
    quality: dict[str, Any]
    candidate_windows: int
    removed_invalid_gap_windows: int


def preprocess_config() -> dict[str, Any]:
    return {
        "site_id": SITE_ID,
        "expected_mac": EXPECTED_MAC,
        "expected_channel": EXPECTED_CHANNEL,
        "expected_csi_length": EXPECTED_CSI_LENGTH,
        "minimum_valid_rows": MIN_VALID_ROWS,
        "maximum_quality_gap_seconds": MAX_QUALITY_GAP_SECONDS,
        "maximum_parse_failures": MAX_PARSE_FAILURES,
        "duration_seconds_range": [MIN_DURATION_SECONDS, MAX_DURATION_SECONDS],
        "invalid_gap_seconds": INVALID_GAP_SECONDS,
        "sample_rate_hz": SAMPLE_RATE_HZ,
        "active_subcarrier_indices": ACTIVE_SUBCARRIERS.tolist(),
        "median_filter_samples": 3,
        "crop_seconds": [CROP_START_SECONDS, CROP_END_SECONDS],
        "window_seconds": WINDOW_SECONDS,
        "stride_seconds": STRIDE_SECONDS,
        "normalization": {
            "center": "per-window per-subcarrier median",
            "scale": "1.4826 * MAD",
            "scale_floor": 1.0,
            "clip": [-10.0, 10.0],
        },
        "feature_names": list(FEATURE_NAMES),
        "source_to_model_class": SOURCE_TO_MODEL_CLASS,
        "split_seed": SPLIT_SEED,
        "split_counts_per_class": SPLIT_COUNTS,
    }


def _read_metadata(metadata_root: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for path in sorted(metadata_root.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        session_id = data.get("session_id")
        if isinstance(session_id, str):
            data["_metadata_path"] = path
            result[session_id] = data
    return result


def _split_sessions(session_ids: Iterable[str], seed: int) -> dict[str, str]:
    ordered = np.asarray(sorted(session_ids), dtype=object)
    if len(ordered) != 15:
        raise ValueError(f"expected 15 sessions, found {len(ordered)}")
    shuffled = ordered[np.random.default_rng(seed).permutation(len(ordered))]
    assignments: dict[str, str] = {}
    offset = 0
    for split, count in SPLIT_COUNTS.items():
        for session_id in shuffled[offset : offset + count]:
            assignments[str(session_id)] = split
        offset += count
    return assignments


def select_sessions(
    raw_root: Path = DEFAULT_RAW_ROOT,
    metadata_root: Path = DEFAULT_METADATA_ROOT,
) -> list[SessionSelection]:
    metadata = _read_metadata(metadata_root)
    available: dict[str, list[str]] = {label: [] for label in SOURCE_TO_MODEL_CLASS}
    for session_id, item in metadata.items():
        label = item.get("label")
        source_csv = raw_root / f"{session_id}.csv"
        if item.get("site_id") == SITE_ID and label in available and source_csv.is_file():
            available[label].append(session_id)

    sit_all = set(available["movement_sit_stand"])
    if set(SIT_STAND_SESSIONS) | EXCLUDED_SIT_STAND != sit_all:
        missing = sorted((set(SIT_STAND_SESSIONS) | EXCLUDED_SIT_STAND) - sit_all)
        unexpected = sorted(sit_all - set(SIT_STAND_SESSIONS) - EXCLUDED_SIT_STAND)
        raise ValueError(
            f"sit/stand metadata mismatch: missing={missing}, unexpected={unexpected}"
        )
    walk = sorted(available["movement_walk"])
    if len(walk) != 15:
        raise ValueError(f"expected 15 movement_walk sessions, found {len(walk)}")
    no_movement_all = set(available["no_movement"])
    if not EXCLUDED_NO_MOVEMENT <= no_movement_all:
        raise ValueError("the required no_movement exclusion is not present")
    no_movement = sorted(no_movement_all - EXCLUDED_NO_MOVEMENT)
    if len(no_movement) != 15 or len(no_movement_all) != 16:
        raise ValueError(
            "expected 16 no_movement sessions and 15 after the required exclusion"
        )

    selected_by_label = {
        "movement_sit_stand": list(SIT_STAND_SESSIONS),
        "movement_walk": walk,
        "no_movement": no_movement,
    }
    selections: list[SessionSelection] = []
    for class_index, (label, session_ids) in enumerate(sorted(selected_by_label.items())):
        assignments = _split_sessions(session_ids, SPLIT_SEED + class_index)
        for session_id in sorted(session_ids):
            item = metadata[session_id]
            if item.get("site_id") != SITE_ID or item.get("label") != label:
                raise ValueError(f"metadata identity mismatch for {session_id}")
            source_csv = raw_root / f"{session_id}.csv"
            if not source_csv.is_file():
                raise FileNotFoundError(source_csv)
            selections.append(
                SessionSelection(
                    session_id=session_id,
                    source_label=label,
                    model_class=SOURCE_TO_MODEL_CLASS[label],
                    source_csv=source_csv,
                    metadata_path=Path(item["_metadata_path"]),
                    split=assignments[session_id],
                )
            )
    if len(selections) != 45:
        raise ValueError(f"expected 45 selected sessions, found {len(selections)}")
    return selections


def iq_to_amplitude(values: np.ndarray) -> np.ndarray:
    values = np.asarray(values, dtype=np.float32)
    if values.ndim != 2 or values.shape[1] != EXPECTED_CSI_LENGTH:
        raise ValueError(f"expected an N x {EXPECTED_CSI_LENGTH} CSI array")
    return np.hypot(values[:, 0::2], values[:, 1::2]).astype(np.float32)


def robust_normalize(window: np.ndarray) -> np.ndarray:
    center = np.median(window, axis=0, keepdims=True)
    mad = np.median(np.abs(window - center), axis=0, keepdims=True)
    scale = np.maximum(1.4826 * mad, 1.0)
    return np.clip((window - center) / scale, -10.0, 10.0).astype(np.float32)


def extract_features(
    normalized_window: np.ndarray,
    rssi_window: np.ndarray,
    sample_rate_hz: int = SAMPLE_RATE_HZ,
) -> np.ndarray:
    window = np.asarray(normalized_window, dtype=np.float32)
    rssi = np.asarray(rssi_window, dtype=np.float32)
    if window.shape != (WINDOW_SAMPLES, len(ACTIVE_SUBCARRIERS)):
        raise ValueError(
            f"expected window {(WINDOW_SAMPLES, len(ACTIVE_SUBCARRIERS))}, got {window.shape}"
        )
    if rssi.shape != (WINDOW_SAMPLES,):
        raise ValueError(f"expected {WINDOW_SAMPLES} RSSI samples")

    differences = np.diff(window, axis=0)
    absolute_differences = np.abs(differences)
    subcarrier_std = np.std(window, axis=0)
    medians = np.median(window, axis=0, keepdims=True)
    subcarrier_mad = np.median(np.abs(window - medians), axis=0)
    temporal_energy = float(np.mean(np.square(differences)))

    spectrum = np.abs(np.fft.rfft(window, axis=0)) ** 2
    frequencies = np.fft.rfftfreq(window.shape[0], d=1.0 / sample_rate_hz)

    def band_energy(low: float, high: float) -> float:
        mask = (frequencies >= low) & (frequencies < high)
        return float(np.mean(spectrum[mask])) if np.any(mask) else 0.0

    features = np.asarray(
        [
            np.mean(absolute_differences),
            np.std(absolute_differences),
            np.percentile(absolute_differences, 90),
            np.mean(subcarrier_std),
            np.std(subcarrier_std),
            np.percentile(subcarrier_std, 90),
            np.mean(subcarrier_mad),
            np.std(subcarrier_mad),
            np.percentile(subcarrier_mad, 90),
            temporal_energy,
            band_energy(0.5, 1.5),
            band_energy(1.5, 3.0),
            band_energy(3.0, 4.5),
            np.mean(rssi),
            np.std(rssi),
            np.ptp(rssi),
        ],
        dtype=np.float32,
    )
    if not np.all(np.isfinite(features)):
        raise ValueError("feature vector contains NaN or Inf")
    return features


def _load_validated_frame(
    selection: SessionSelection,
) -> tuple[pd.DataFrame, np.ndarray, dict[str, Any]]:
    metadata = json.loads(selection.metadata_path.read_text(encoding="utf-8"))
    frame = pd.read_csv(selection.source_csv)
    required = {"received_at", "site_id", "session_id", "label", "mac", "channel", "len", "rssi", "data"}
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ValueError(f"{selection.session_id}: missing columns {missing}")

    raw_rows = len(frame)
    frame["received_at"] = pd.to_datetime(frame["received_at"], utc=True, errors="coerce")
    invalid_timestamps = int(frame["received_at"].isna().sum())
    frame = frame.dropna(subset=["received_at"]).sort_values("received_at", kind="mergesort")
    duplicate_timestamps = int(frame.duplicated("received_at").sum())
    frame = frame.drop_duplicates("received_at", keep="first").reset_index(drop=True)

    identity_ok = bool(
        (frame["site_id"] == SITE_ID).all()
        and (frame["session_id"] == selection.session_id).all()
        and (frame["label"] == selection.source_label).all()
    )
    mac_ok = bool((frame["mac"] == EXPECTED_MAC).all())
    channel_ok = bool((frame["channel"] == EXPECTED_CHANNEL).all())
    csi_length_ok = bool((frame["len"] == EXPECTED_CSI_LENGTH).all())

    parsed_values: list[list[int]] = []
    csi_parse_failures = 0
    valid_indices: list[int] = []
    for index, value in enumerate(frame["data"]):
        try:
            parsed = json.loads(value)
            if (
                not isinstance(parsed, list)
                or len(parsed) != EXPECTED_CSI_LENGTH
                or any(type(item) is not int for item in parsed)
            ):
                raise ValueError
        except (TypeError, ValueError, json.JSONDecodeError):
            csi_parse_failures += 1
            continue
        parsed_values.append(parsed)
        valid_indices.append(index)
    frame = frame.iloc[valid_indices].reset_index(drop=True)
    csi = np.asarray(parsed_values, dtype=np.float32)
    if len(frame) < 2:
        raise ValueError(f"{selection.session_id}: not enough valid rows")

    elapsed = (
        (frame["received_at"] - frame["received_at"].iloc[0])
        .dt.total_seconds()
        .to_numpy(dtype=np.float64)
    )
    gaps = np.diff(elapsed)
    duration = float(elapsed[-1])
    max_gap = float(np.max(gaps)) if len(gaps) else 0.0
    parse_failures = int(metadata.get("parse_failed_rows", 0)) + csi_parse_failures
    quality_flags = {
        "identity_ok": identity_ok,
        "mac_ok": mac_ok,
        "channel_ok": channel_ok,
        "csi_length_ok": csi_length_ok,
        "duration_ok": MIN_DURATION_SECONDS <= duration <= MAX_DURATION_SECONDS,
        "minimum_rows_ok": len(frame) >= MIN_VALID_ROWS,
        "maximum_gap_ok": max_gap < MAX_QUALITY_GAP_SECONDS,
        "parse_failures_ok": parse_failures <= MAX_PARSE_FAILURES,
        "timestamps_valid": invalid_timestamps == 0,
    }
    quality = {
        "raw_rows": raw_rows,
        "valid_rows": len(frame),
        "duplicate_timestamps_removed": duplicate_timestamps,
        "invalid_timestamps_removed": invalid_timestamps,
        "parse_failed_rows": parse_failures,
        "duration_seconds": duration,
        "maximum_gap_seconds": max_gap,
        "invalid_gap_count": int(np.sum(gaps > INVALID_GAP_SECONDS)),
        "flags": quality_flags,
        "passed": all(quality_flags.values()),
    }
    if not quality["passed"]:
        failed = sorted(name for name, passed in quality_flags.items() if not passed)
        raise ValueError(f"{selection.session_id}: quality checks failed: {failed}")
    return frame, csi, quality


def process_session(selection: SessionSelection) -> ProcessedSession:
    frame, csi, quality = _load_validated_frame(selection)
    elapsed = (
        (frame["received_at"] - frame["received_at"].iloc[0])
        .dt.total_seconds()
        .to_numpy(dtype=np.float64)
    )
    amplitude = iq_to_amplitude(csi)
    rssi = frame["rssi"].to_numpy(dtype=np.float32)
    uniform_end = np.floor(elapsed[-1] * SAMPLE_RATE_HZ) / SAMPLE_RATE_HZ
    uniform_time = np.arange(0.0, uniform_end + 1e-9, 1.0 / SAMPLE_RATE_HZ)
    uniform_amplitude = np.column_stack(
        [np.interp(uniform_time, elapsed, amplitude[:, index]) for index in range(64)]
    ).astype(np.float32)
    uniform_rssi = np.interp(uniform_time, elapsed, rssi).astype(np.float32)
    filtered = median_filter(uniform_amplitude, size=(3, 1), mode="nearest")
    filtered = filtered[:, ACTIVE_SUBCARRIERS]

    invalid_intervals = [
        (float(left), float(right))
        for left, right in zip(elapsed[:-1], elapsed[1:], strict=True)
        if right - left > INVALID_GAP_SECONDS
    ]
    first_index = int(round(CROP_START_SECONDS * SAMPLE_RATE_HZ))
    last_start = int(round((CROP_END_SECONDS - WINDOW_SECONDS) * SAMPLE_RATE_HZ))
    starts = np.arange(first_index, last_start + 1, STRIDE_SAMPLES, dtype=np.int32)

    windows: list[np.ndarray] = []
    features: list[np.ndarray] = []
    kept_starts: list[float] = []
    removed = 0
    for start in starts:
        end = start + WINDOW_SAMPLES
        if end > len(uniform_time):
            removed += 1
            continue
        start_time = float(uniform_time[start])
        window_end_time = start_time + WINDOW_SECONDS
        if any(start_time < gap_end and window_end_time > gap_start for gap_start, gap_end in invalid_intervals):
            removed += 1
            continue
        normalized = robust_normalize(filtered[start:end])
        feature = extract_features(normalized, uniform_rssi[start:end])
        windows.append(normalized)
        features.append(feature)
        kept_starts.append(start_time)

    if not windows:
        raise ValueError(f"{selection.session_id}: no valid windows remain")
    return ProcessedSession(
        windows=np.stack(windows).astype(np.float32),
        features=np.stack(features).astype(np.float32),
        window_starts=np.asarray(kept_starts, dtype=np.float32),
        quality=quality,
        candidate_windows=len(starts),
        removed_invalid_gap_windows=removed,
    )


def _relative(path: Path) -> str:
    try:
        return path.resolve().relative_to(PROJECT_ROOT.parent.resolve()).as_posix()
    except ValueError:
        return str(path.resolve())


def build_dataset(
    raw_root: Path = DEFAULT_RAW_ROOT,
    metadata_root: Path = DEFAULT_METADATA_ROOT,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
) -> dict[str, Any]:
    selections = select_sessions(raw_root, metadata_root)
    output_root.mkdir(parents=True, exist_ok=True)

    all_windows: list[np.ndarray] = []
    all_features: list[np.ndarray] = []
    labels: list[str] = []
    source_labels: list[str] = []
    session_ids: list[str] = []
    source_csvs: list[str] = []
    starts: list[float] = []
    splits: list[str] = []
    quality_flags: list[str] = []
    manifest_sessions: list[dict[str, Any]] = []
    quality_sessions: list[dict[str, Any]] = []

    for selection in selections:
        processed = process_session(selection)
        count = len(processed.windows)
        source_csv = _relative(selection.source_csv)
        all_windows.append(processed.windows)
        all_features.append(processed.features)
        labels.extend([selection.model_class] * count)
        source_labels.extend([selection.source_label] * count)
        session_ids.extend([selection.session_id] * count)
        source_csvs.extend([source_csv] * count)
        starts.extend(processed.window_starts.tolist())
        splits.extend([selection.split] * count)
        flags_json = json.dumps(processed.quality["flags"], sort_keys=True)
        quality_flags.extend([flags_json] * count)
        manifest_sessions.append(
            {
                "session_id": selection.session_id,
                "source_csv": source_csv,
                "metadata": _relative(selection.metadata_path),
                "label": selection.source_label,
                "model_class": selection.model_class,
                "split": selection.split,
                "window_count": count,
                "candidate_window_count": processed.candidate_windows,
                "removed_invalid_gap_windows": processed.removed_invalid_gap_windows,
                "quality_flags": processed.quality["flags"],
            }
        )
        quality_sessions.append(
            {
                "session_id": selection.session_id,
                **processed.quality,
                "candidate_window_count": processed.candidate_windows,
                "kept_window_count": count,
                "removed_invalid_gap_windows": processed.removed_invalid_gap_windows,
            }
        )

    windows_array = np.concatenate(all_windows)
    features_array = np.concatenate(all_features)
    if not np.all(np.isfinite(windows_array)) or not np.all(np.isfinite(features_array)):
        raise ValueError("dataset contains NaN or Inf")

    np.savez_compressed(
        output_root / "behavior_windows.npz",
        windows=windows_array,
        features=features_array,
        labels=np.asarray(labels),
        source_labels=np.asarray(source_labels),
        session_ids=np.asarray(session_ids),
        source_csvs=np.asarray(source_csvs),
        window_start_seconds=np.asarray(starts, dtype=np.float32),
        splits=np.asarray(splits),
        quality_flags=np.asarray(quality_flags),
        feature_names=np.asarray(FEATURE_NAMES),
    )

    class_counts = {
        model_class: {
            "sessions": sum(item["model_class"] == model_class for item in manifest_sessions),
            "windows": sum(item["window_count"] for item in manifest_sessions if item["model_class"] == model_class),
        }
        for model_class in sorted(SOURCE_TO_MODEL_CLASS.values())
    }
    split_counts = {
        split: {
            model_class: sum(
                item["split"] == split and item["model_class"] == model_class
                for item in manifest_sessions
            )
            for model_class in sorted(SOURCE_TO_MODEL_CLASS.values())
        }
        for split in SPLIT_COUNTS
    }
    manifest = {
        "site_id": SITE_ID,
        "split_seed": SPLIT_SEED,
        "excluded_sessions": sorted(EXCLUDED_SIT_STAND | EXCLUDED_NO_MOVEMENT),
        "session_count": len(manifest_sessions),
        "window_count": len(windows_array),
        "class_counts": class_counts,
        "split_session_counts": split_counts,
        "sessions": manifest_sessions,
    }
    quality_report = {
        "session_count": len(quality_sessions),
        "all_sessions_passed": all(item["passed"] for item in quality_sessions),
        "total_candidate_windows": sum(item["candidate_window_count"] for item in quality_sessions),
        "total_kept_windows": sum(item["kept_window_count"] for item in quality_sessions),
        "total_removed_invalid_gap_windows": sum(
            item["removed_invalid_gap_windows"] for item in quality_sessions
        ),
        "sessions": quality_sessions,
    }
    for name, payload in (
        ("dataset_manifest.json", manifest),
        ("preprocess_config.json", preprocess_config()),
        ("quality_report.json", quality_report),
    ):
        (output_root / name).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return manifest


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-root", type=Path, default=DEFAULT_RAW_ROOT)
    parser.add_argument("--metadata-root", type=Path, default=DEFAULT_METADATA_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    manifest = build_dataset(args.raw_root, args.metadata_root, args.output_root)
    print(
        json.dumps(
            {
                "output": str(args.output_root),
                "sessions": manifest["session_count"],
                "windows": manifest["window_count"],
                "class_counts": manifest["class_counts"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
