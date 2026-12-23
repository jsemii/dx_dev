#!/usr/bin/env python3
"""Evaluate model C only on newly recorded, untouched person1 sessions.

The script deliberately discovers sessions by their collection labels so the
random session IDs do not have to be copied by hand.  It never fine-tunes the
model and therefore keeps the final test separate from training.
"""

from pathlib import Path
import argparse
import csv
from datetime import datetime
import json
import sys

import numpy as np
import torch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from finetune_fall_local import (  # noqa: E402
    FallCNN,
    combine_streams,
    evaluate_event_detector,
    predict_probabilities,
)


MODEL_PATH = PROJECT_ROOT / "models/fall/two_board_fall_model_c.pt"
METADATA_ROOT = PROJECT_ROOT / "data/metadata"
RAW_SITE_ROOT = PROJECT_ROOT / "data/raw/site-01"
BASELINE_PATH = (
    RAW_SITE_ROOT
    / "2026-09-16/20260916T005513.376698Z-0047c733.csv"
)
OUTPUT_PATH = (
    PROJECT_ROOT / "models/fall/two_board_fall_model_c_final_metrics.json"
)

NORMAL_LABEL = "model_c_retest_normal_01"
FALL_LABELS = [f"model_c_retest_fall_{number:02d}" for number in range(1, 5)]
MIN_VALID_RATE_HZ = 8.0
SAMPLE_RATE = 10
WINDOW_SECONDS = 2.0
WINDOW_SAMPLES = int(SAMPLE_RATE * WINDOW_SECONDS)
STRIDE_SAMPLES = int(SAMPLE_RATE * 0.5)
EVENT_STREAM_START_SECOND = 5.0


def load_amplitude(path: Path) -> tuple[np.ndarray, np.ndarray]:
    timestamps: list[float] = []
    rows: list[np.ndarray] = []
    first_time: datetime | None = None
    with path.open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            received_at = datetime.fromisoformat(
                row["received_at"].replace("Z", "+00:00")
            )
            if first_time is None:
                first_time = received_at
            timestamps.append((received_at - first_time).total_seconds())
            raw = np.asarray(json.loads(row["data"]), dtype=np.float32)
            rows.append(np.hypot(raw[0::2], raw[1::2]))

    elapsed = np.asarray(timestamps, dtype=np.float64)
    amplitude = np.stack(rows).astype(np.float32)
    order = np.argsort(elapsed)
    elapsed = elapsed[order]
    amplitude = amplitude[order]
    elapsed, unique_indices = np.unique(elapsed, return_index=True)
    return elapsed, amplitude[unique_indices]


def make_continuous_windows(
    path: Path,
    active_subcarriers: np.ndarray,
    start_second: float,
) -> tuple[np.ndarray, np.ndarray]:
    elapsed, amplitude = load_amplitude(path)
    end_time = np.floor(elapsed[-1] * SAMPLE_RATE) / SAMPLE_RATE
    uniform_time = np.arange(0.0, end_time + 0.001, 1.0 / SAMPLE_RATE)
    uniform_amplitude = np.column_stack(
        [
            np.interp(uniform_time, elapsed, amplitude[:, index])
            for index in range(amplitude.shape[1])
        ]
    ).astype(np.float32)
    uniform_amplitude = uniform_amplitude[:, active_subcarriers]
    first_index = int(np.ceil(start_second * SAMPLE_RATE))
    starts = np.arange(
        first_index,
        len(uniform_amplitude) - WINDOW_SAMPLES + 1,
        STRIDE_SAMPLES,
    )

    windows = []
    for start in starts:
        window = uniform_amplitude[start : start + WINDOW_SAMPLES]
        center = np.median(window, axis=0, keepdims=True)
        mad = np.median(np.abs(window - center), axis=0, keepdims=True)
        scale = np.maximum(1.4826 * mad, 1.0)
        windows.append(
            np.clip((window - center) / scale, -10.0, 10.0).astype(
                np.float32
            )
        )
    return np.stack(windows), uniform_time[starts].astype(np.float32)


def find_latest_metadata(label: str) -> tuple[Path, dict[str, object]]:
    matches: list[tuple[Path, dict[str, object]]] = []
    for path in METADATA_ROOT.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if payload.get("label") == label:
            matches.append((path, payload))

    if not matches:
        raise FileNotFoundError(
            f"Missing session label: {label}. Record it before final evaluation."
        )
    return max(matches, key=lambda item: item[0].stat().st_mtime)


def find_csv(session_id: str) -> Path:
    matches = list(RAW_SITE_ROOT.glob(f"*/{session_id}.csv"))
    if len(matches) != 1:
        raise FileNotFoundError(
            f"Expected one CSV for session {session_id}, found {len(matches)}."
        )
    return matches[0]


def capture_quality(metadata: dict[str, object]) -> dict[str, object]:
    started = str(metadata["capture_started_at"])
    ended = str(metadata["capture_ended_at"])
    start = datetime.fromisoformat(started.replace("Z", "+00:00"))
    end = datetime.fromisoformat(ended.replace("Z", "+00:00"))
    duration_seconds = (end - start).total_seconds()
    valid_rows = int(metadata.get("valid_rows", 0))
    rate_hz = valid_rows / duration_seconds if duration_seconds > 0 else 0.0
    diagnostics = metadata.get("diagnostics", {})
    parse_counts = (
        diagnostics.get("parse_error_counts", {})
        if isinstance(diagnostics, dict)
        else {}
    )
    parse_failures = int(sum(int(value) for value in parse_counts.values()))
    return {
        "valid_rows": valid_rows,
        "duration_seconds": duration_seconds,
        "valid_rate_hz": rate_hz,
        "parse_failures": parse_failures,
        "quality_passed": rate_hz >= MIN_VALID_RATE_HZ and parse_failures == 0,
    }


def make_stream(
    csv_path: Path,
    active_subcarriers: np.ndarray,
    *,
    event_second: float | None,
) -> dict[str, np.ndarray]:
    windows, starts = make_continuous_windows(
        csv_path,
        active_subcarriers,
        EVENT_STREAM_START_SECOND,
    )
    event_seconds = np.full(
        len(windows),
        np.nan if event_second is None else event_second,
        dtype=np.float32,
    )
    activity = "final_normal" if event_second is None else "final_fall"
    return {
        "windows": windows.astype(np.float32),
        "activities": np.asarray([activity] * len(windows)),
        "source_files": np.asarray([csv_path.name] * len(windows)),
        "window_start_seconds": starts.astype(np.float32),
        "event_seconds": event_seconds,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--event-second",
        type=float,
        default=12.0,
        help=(
            "Estimated impact second after a 10-second countdown "
            "(default: 12.0)."
        ),
    )
    args = parser.parse_args()

    if not MODEL_PATH.exists():
        raise FileNotFoundError(f"Missing model C: {MODEL_PATH}")

    _, baseline_amplitude = load_amplitude(BASELINE_PATH)
    active_subcarriers = np.median(baseline_amplitude, axis=0) > 1.0

    labels = [NORMAL_LABEL, *FALL_LABELS]
    streams: dict[str, dict[str, np.ndarray]] = {}
    session_report: dict[str, dict[str, object]] = {}
    for label in labels:
        metadata_path, metadata = find_latest_metadata(label)
        session_id = str(metadata["session_id"])
        csv_path = find_csv(session_id)
        quality = capture_quality(metadata)
        session_report[label] = {
            "metadata": str(metadata_path),
            "csv": str(csv_path),
            **quality,
        }
        streams[label] = make_stream(
            csv_path,
            active_subcarriers,
            event_second=None if label == NORMAL_LABEL else args.event_second,
        )

    checkpoint = torch.load(MODEL_PATH, map_location="cpu", weights_only=False)
    model = FallCNN()
    model.load_state_dict(checkpoint["model_state_dict"])
    device = torch.device(
        "mps" if torch.backends.mps.is_available() else "cpu"
    )
    model = model.to(device)
    threshold = float(checkpoint["decision_threshold"])

    normal_stream = streams[NORMAL_LABEL]
    fall_stream = combine_streams(*(streams[label] for label in FALL_LABELS))
    combined_stream = combine_streams(normal_stream, fall_stream)

    normal_metrics = evaluate_event_detector(
        predict_probabilities(model, normal_stream["windows"], device),
        normal_stream,
        threshold,
    )
    fall_metrics = evaluate_event_detector(
        predict_probabilities(model, fall_stream["windows"], device),
        fall_stream,
        threshold,
    )
    combined_metrics = evaluate_event_detector(
        predict_probabilities(model, combined_stream["windows"], device),
        combined_stream,
        threshold,
    )

    quality_passed = all(
        bool(item["quality_passed"]) for item in session_report.values()
    )
    final_gate_passed = (
        quality_passed
        and int(fall_metrics["detected_fall_events"]) == len(FALL_LABELS)
        and int(normal_metrics["false_events"]) <= 1
        and int(combined_metrics["false_events"]) <= 2
    )

    report = {
        "model": str(MODEL_PATH),
        "decision_threshold": threshold,
        "event_second": args.event_second,
        "sessions": session_report,
        "normal_session": normal_metrics,
        "fall_sessions": fall_metrics,
        "combined": combined_metrics,
        "final_gate": {
            "passed": final_gate_passed,
            "requirements": {
                "capture_quality_all_sessions": True,
                "fall_events_detected": f"{len(FALL_LABELS)}/{len(FALL_LABELS)}",
                "normal_false_events_max": 1,
                "combined_false_events_max": 2,
            },
        },
        "limitations": [
            "This is a small person1 fixed-layout prototype test.",
            "It is not evidence of clinical-grade or cross-person performance.",
        ],
    }
    OUTPUT_PATH.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(f"Model threshold: {threshold:.2f}")
    print(
        "Falls detected: "
        f"{fall_metrics['detected_fall_events']}/{fall_metrics['actual_fall_events']}"
    )
    print(f"Normal false events: {normal_metrics['false_events']}")
    print(f"Combined false events: {combined_metrics['false_events']}")
    print(f"Capture quality passed: {quality_passed}")
    print(f"FINAL GATE PASSED: {final_gate_passed}")
    print(f"Saved: {OUTPUT_PATH}")
    return 0 if final_gate_passed else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except FileNotFoundError as error:
        print(error)
        raise SystemExit(2) from error
