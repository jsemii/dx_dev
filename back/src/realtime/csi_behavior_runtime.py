#!/usr/bin/env python3
"""Run the home_23 behavior model from ESP serial data or a saved CSI CSV."""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, TextIO
from zoneinfo import ZoneInfo

import joblib
import numpy as np
from scipy.ndimage import median_filter


SRC_ROOT = Path(__file__).resolve().parents[1]
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from behavior.preprocess_behavior_csi import (  # noqa: E402
    ACTIVE_SUBCARRIERS,
    EXPECTED_CHANNEL,
    EXPECTED_CSI_LENGTH,
    EXPECTED_MAC,
    FEATURE_NAMES,
    INVALID_GAP_SECONDS,
    SAMPLE_RATE_HZ,
    WINDOW_SAMPLES,
    extract_features,
    iq_to_amplitude,
    robust_normalize,
)
from collect_csi import CSIParseError, parse_csi_line  # noqa: E402
from realtime.behavior_state_machine import BehaviorStateMachine  # noqa: E402


KST = ZoneInfo("Asia/Seoul")
MODEL_TO_BEHAVIOR = {
    "NO_MOVEMENT": "움직임 없음",
    "SIT_STAND": "앉기·일어서기",
    "WALKING": "걷기",
    "UNKNOWN": "알 수 없음",
}


class RuntimePacketError(ValueError):
    """Raised when a CSI packet is not compatible with the trained model."""


class StreamingBehaviorInference:
    def __init__(
        self, artifact: dict[str, Any], *, consecutive_required: int = 3
    ):
        self.artifact = artifact
        self.estimator = artifact["estimator"]
        # RandomForest training uses all cores, but runtime predicts one window
        # at a time. A single worker avoids joblib process/thread overhead every
        # 0.5 seconds without changing model outputs.
        if hasattr(self.estimator, "n_jobs"):
            self.estimator.n_jobs = 1
        self.threshold = float(artifact["confidence_threshold"])
        self.state_machine = BehaviorStateMachine(
            self.threshold, consecutive_required=consecutive_required
        )
        self.samples: deque[tuple[float, np.ndarray, float]] = deque()
        self.first_timestamp: float | None = None
        self.last_inference_timestamp: float | None = None
        self.last_confidence = 0.0
        self.last_prediction: str | None = None
        self._validate_artifact()

    def _validate_artifact(self) -> None:
        config = self.artifact.get("preprocess_config", {})
        if self.artifact.get("feature_names") != list(FEATURE_NAMES):
            raise ValueError("model artifact feature schema is incompatible")
        if config.get("sample_rate_hz") != SAMPLE_RATE_HZ:
            raise ValueError("model artifact sample rate is incompatible")
        if config.get("active_subcarrier_indices") != ACTIVE_SUBCARRIERS.tolist():
            raise ValueError("model artifact subcarrier schema is incompatible")

    def add_packet(
        self, timestamp: float, csi_values: np.ndarray, rssi: float
    ) -> tuple[str, float] | None:
        amplitude = iq_to_amplitude(np.asarray(csi_values, dtype=np.float32)[None, :])[0]
        if self.first_timestamp is None:
            self.first_timestamp = timestamp
        if self.samples and timestamp <= self.samples[-1][0]:
            return None
        self.samples.append((timestamp, amplitude, float(rssi)))
        while self.samples and timestamp - self.samples[0][0] > 3.0:
            self.samples.popleft()

        if timestamp - self.first_timestamp < 2.0:
            return None
        if (
            self.last_inference_timestamp is not None
            and timestamp - self.last_inference_timestamp < 0.5 - 1e-6
        ):
            return None
        self.last_inference_timestamp = timestamp
        window = self._make_window(timestamp)
        if window is None:
            changed = self.state_machine.update("UNKNOWN", 0.0)
            self.last_prediction = "UNKNOWN"
            self.last_confidence = 0.0
            return (changed, 0.0) if changed is not None else None

        normalized, rssi_window = window
        feature = extract_features(normalized, rssi_window)[None, :]
        probabilities = self.estimator.predict_proba(feature)[0]
        best_index = int(np.argmax(probabilities))
        predicted = str(self.estimator.classes_[best_index])
        confidence = float(probabilities[best_index])
        self.last_prediction = predicted
        self.last_confidence = confidence
        changed = self.state_machine.update(predicted, confidence)
        return (changed, confidence) if changed is not None else None

    def _make_window(self, end_timestamp: float) -> tuple[np.ndarray, np.ndarray] | None:
        start_timestamp = end_timestamp - (WINDOW_SAMPLES - 1) / SAMPLE_RATE_HZ
        selected = [sample for sample in self.samples if sample[0] >= start_timestamp - 0.11]
        if len(selected) < 2 or selected[0][0] > start_timestamp + 0.2:
            return None
        timestamps = np.asarray([sample[0] for sample in selected], dtype=np.float64)
        if np.any(np.diff(timestamps) > INVALID_GAP_SECONDS):
            return None
        amplitudes = np.stack([sample[1] for sample in selected]).astype(np.float32)
        rssi = np.asarray([sample[2] for sample in selected], dtype=np.float32)
        target = np.linspace(start_timestamp, end_timestamp, WINDOW_SAMPLES)
        resampled = np.column_stack(
            [np.interp(target, timestamps, amplitudes[:, index]) for index in range(64)]
        ).astype(np.float32)
        resampled = median_filter(resampled, size=(3, 1), mode="nearest")
        normalized = robust_normalize(resampled[:, ACTIVE_SUBCARRIERS])
        rssi_window = np.interp(target, timestamps, rssi).astype(np.float32)
        return normalized, rssi_window


def validate_packet_fields(row: dict[str, Any]) -> np.ndarray:
    if row.get("mac") != EXPECTED_MAC:
        raise RuntimePacketError("unexpected_mac")
    try:
        channel = int(row["channel"])
        csi_length = int(row["len"])
        rssi = float(row["rssi"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimePacketError("invalid_numeric_field") from exc
    if channel != EXPECTED_CHANNEL:
        raise RuntimePacketError("unexpected_channel")
    if csi_length != EXPECTED_CSI_LENGTH:
        raise RuntimePacketError("unexpected_csi_length")
    try:
        data = row["data"]
        values = json.loads(data) if isinstance(data, str) else data
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimePacketError("invalid_csi_json") from exc
    if (
        not isinstance(values, list)
        or len(values) != EXPECTED_CSI_LENGTH
        or any(type(value) is not int for value in values)
    ):
        raise RuntimePacketError("invalid_csi_values")
    row["_validated_rssi"] = rssi
    return np.asarray(values, dtype=np.float32)


def make_event(
    model_class: str,
    confidence: float,
    *,
    site_id: str,
    sensor_id: str,
    location: str,
    model_version: str,
    event_time: datetime | None = None,
) -> dict[str, Any]:
    return {
        "event_id": str(uuid.uuid4()),
        "resident_thinq_id": site_id,
        "sensor_id": sensor_id,
        "location": location,
        "behavior_type": MODEL_TO_BEHAVIOR[model_class],
        "model_class": model_class,
        "event_time": (event_time or datetime.now(KST)).astimezone(KST).isoformat(),
        "confidence": round(float(confidence), 6),
        "model_version": model_version,
    }


def _emit(event: dict[str, Any], output: TextIO, jsonl: TextIO | None) -> None:
    line = json.dumps(event, ensure_ascii=False, sort_keys=True)
    print(line, file=output, flush=True)
    if jsonl is not None:
        print(line, file=jsonl, flush=True)


def replay_csv(
    csv_path: Path,
    artifact: dict[str, Any],
    *,
    speed: float,
    site_id: str,
    sensor_id: str,
    location: str,
    output: TextIO = sys.stdout,
    jsonl: TextIO | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    engine = StreamingBehaviorInference(artifact)
    expected_source_label: str | None = None
    previous_timestamp: float | None = None
    emitted: list[dict[str, Any]] = []
    valid_rows = 0
    with csv_path.open(newline="", encoding="utf-8") as source:
        for row in csv.DictReader(source):
            if row.get("type") != "CSI_DATA":
                continue
            if row.get("site_id") != site_id:
                raise RuntimePacketError("site_id_mismatch")
            label = row.get("label")
            if expected_source_label is None:
                expected_source_label = label
            elif label != expected_source_label:
                raise RuntimePacketError("mixed_session_labels")
            values = validate_packet_fields(row)
            timestamp_dt = datetime.fromisoformat(row["received_at"])
            timestamp = timestamp_dt.timestamp()
            if speed > 0 and previous_timestamp is not None:
                sleeper(max(0.0, timestamp - previous_timestamp) / speed)
            previous_timestamp = timestamp
            valid_rows += 1
            changed = engine.add_packet(timestamp, values, row["_validated_rssi"])
            if changed is not None:
                state, confidence = changed
                event = make_event(
                    state,
                    confidence,
                    site_id=site_id,
                    sensor_id=sensor_id,
                    location=location,
                    model_version=artifact["model_version"],
                    event_time=timestamp_dt,
                )
                emitted.append(event)
                _emit(event, output, jsonl)

    expected_model_class = artifact["source_to_model_class"].get(expected_source_label)
    final_state = engine.state_machine.confirmed_state
    return {
        "csv": str(csv_path),
        "valid_rows": valid_rows,
        "expected_source_label": expected_source_label,
        "expected_model_class": expected_model_class,
        "final_state": final_state,
        "matched": final_state == expected_model_class,
        "events_emitted": len(emitted),
        "events": emitted,
    }


def run_serial(
    port: str,
    artifact: dict[str, Any],
    *,
    baud_rate: int,
    site_id: str,
    sensor_id: str,
    location: str,
    output: TextIO,
    jsonl: TextIO | None,
) -> None:
    import serial

    engine = StreamingBehaviorInference(artifact)
    with serial.Serial(port=port, baudrate=baud_rate, timeout=1.0) as connection:
        while True:
            raw_line = connection.readline()
            if not raw_line:
                continue
            try:
                parsed = parse_csi_line(raw_line.decode("ascii"))
                values = validate_packet_fields(parsed)
            except (UnicodeDecodeError, CSIParseError, RuntimePacketError):
                continue
            now = datetime.now(KST)
            changed = engine.add_packet(
                now.timestamp(), values, parsed["_validated_rssi"]
            )
            if changed is None:
                continue
            state, confidence = changed
            _emit(
                make_event(
                    state,
                    confidence,
                    site_id=site_id,
                    sensor_id=sensor_id,
                    location=location,
                    model_version=artifact["model_version"],
                    event_time=now,
                ),
                output,
                jsonl,
            )


def nonnegative_speed(value: str) -> float:
    speed = float(value)
    if speed < 0 or not np.isfinite(speed):
        raise argparse.ArgumentTypeError("speed must be a finite non-negative number")
    return speed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--port")
    source.add_argument("--replay-csv", type=Path)
    parser.add_argument("--speed", type=nonnegative_speed, default=1.0)
    parser.add_argument("--site-id", default="home_23")
    parser.add_argument("--sensor-id", default="csi-home23-kitchen-01")
    parser.add_argument("--location", default="주방")
    parser.add_argument("--baud-rate", type=int, default=115200)
    parser.add_argument("--jsonl", type=Path)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    artifact = joblib.load(args.model)
    jsonl_context = (
        args.jsonl.open("a", encoding="utf-8") if args.jsonl is not None else None
    )
    try:
        if args.replay_csv is not None:
            result = replay_csv(
                args.replay_csv,
                artifact,
                speed=args.speed,
                site_id=args.site_id,
                sensor_id=args.sensor_id,
                location=args.location,
                jsonl=jsonl_context,
            )
            print(json.dumps({"replay_validation": result}, ensure_ascii=False), file=sys.stderr)
            return 0 if result["matched"] else 1
        run_serial(
            args.port,
            artifact,
            baud_rate=args.baud_rate,
            site_id=args.site_id,
            sensor_id=args.sensor_id,
            location=args.location,
            output=sys.stdout,
            jsonl=jsonl_context,
        )
    except KeyboardInterrupt:
        return 130
    finally:
        if jsonl_context is not None:
            jsonl_context.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
