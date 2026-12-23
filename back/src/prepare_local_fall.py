#!/usr/bin/env python3
from pathlib import Path
import json

import numpy as np
import pandas as pd


PROJECT_ROOT = Path(__file__).resolve().parents[1]
RAW_ROOT = PROJECT_ROOT / "data/raw/site-01/2026-09-16"
OUTPUT_ROOT = PROJECT_ROOT / "data/processed/site-01/local_fall"

SAMPLE_RATE = 10
WINDOW_SECONDS = 2.0
WINDOW_SAMPLES = int(SAMPLE_RATE * WINDOW_SECONDS)
STRIDE_SECONDS = 0.5
STRIDE_SAMPLES = int(SAMPLE_RATE * STRIDE_SECONDS)

# 낙상 순간이 2초 창의 앞·중간·뒤에 다양하게 놓이도록 원본 연속
# 신호에서 서로 다른 시작점을 잘라낸다. np.roll 같은 순환 이동은
# 창의 끝을 처음에 붙이는 가짜 파형을 만들므로 사용하지 않는다.
FALL_WINDOW_OFFSETS_SECONDS = np.asarray(
    [-1.8, -1.5, -1.2, -1.0, -0.8, -0.5, -0.2],
    dtype=np.float32,
)
EVENT_STREAM_START_SECOND = 5.0

MAT_BASELINE = "20260916T005513.376698Z-0047c733.csv"

NON_FALL_SESSIONS = [
    ("20260916T003516.786741Z-ffdf5493.csv", "stand_still", 5.0),
    ("20260916T003840.043668Z-6d0abc60.csv", "empty", 0.0),
    ("20260916T004105.055319Z-872f364f.csv", "sit_still", 5.0),
    ("20260916T004405.479229Z-9032b27a.csv", "walk", 5.0),
    ("20260916T004911.132218Z-2e61a2cb.csv", "sit_stand", 5.0),
    ("20260916T005202.350105Z-3015f719.csv", "bend_pickup", 5.0),
    ("20260916T005513.376698Z-0047c733.csv", "mat_empty", 0.0),
    ("20260916T005739.222030Z-6651d42a.csv", "mat_walk", 5.0),
    ("20260916T010009.217845Z-32a91f0e.csv", "mat_sit_stand", 5.0),
    ("20260916T010439.972012Z-00c61833.csv", "mat_bend_pickup", 5.0),
    ("20260916T010713.259548Z-07a78861.csv", "mat_lie_down_slow", 5.0),
]

# 기존 사람1의 03은 이미 평가 결과를 확인했으므로 새 최종시험에서 제외하고
# 학습 데이터로 전환한다.
LEGACY_PERSON1_FALL_EVENT = {
    "file": "20260916T011957.368355Z-c9b3e463.csv",
    "label": "mat_fall_supervised_03",
    "participant": "person1",
    "direction": "forward",
    "event_second": 9.07,
    "quality": "high",
}

# 사람2~5, 사람1, 사람8의 낙상은 공개 모델 미세조정 후보이다.
# 사람6의 07은 finetune_fall_local.py에서 검증용으로 분리한다.
TRAIN_FALL_EVENTS = [
    {
        "file": "20260916T011831.781819Z-13831a05.csv",
        "label": "mat_fall_supervised_02",
        "participant": "person2",
        "direction": "right_to_left",
        "event_second": 9.57,
        "quality": "high",
    },
    {
        "file": "20260916T015621.983128Z-b489d4ad.csv",
        "label": "mat_fall_supervised_04",
        "participant": "person3",
        "direction": "left_to_right",
        "event_second": 10.98,
        "quality": "high",
    },
    {
        "file": "20260916T015801.227854Z-7e442431.csv",
        "label": "mat_fall_supervised_05",
        "participant": "person4",
        "direction": "right_to_left",
        "event_second": 10.58,
        "quality": "medium",
    },
    {
        "file": "20260916T015943.094446Z-4fd0921d.csv",
        "label": "mat_fall_supervised_06",
        "participant": "person5",
        "direction": "forward_small",
        "event_second": 9.07,
        "quality": "medium",
    },
    {
        "file": "20260916T020159.071873Z-acb376fc.csv",
        "label": "mat_fall_supervised_07",
        "participant": "person6",
        "direction": "right_to_left",
        "event_second": 9.76,
        "quality": "high",
    },
    LEGACY_PERSON1_FALL_EVENT,
    {
        "file": "20260916T041322.840641Z-85c52964.csv",
        "label": "mat_fall_supervised_09",
        "participant": "person1",
        "direction": "left_to_right",
        "event_second": 10.17,
        "event_second_source": "csi_peak_estimate",
        "quality": "high",
    },
    {
        "file": "20260916T041437.992532Z-a81a458e.csv",
        "label": "mat_fall_supervised_10",
        "participant": "person1",
        "direction": "right_to_left",
        "event_second": 10.48,
        "event_second_source": "csi_peak_estimate",
        "quality": "medium_packet_loss_after_event",
    },
    {
        "file": "20260916T041550.575008Z-1cd0ceb0.csv",
        "label": "mat_fall_supervised_11",
        "participant": "person1",
        "direction": "forward",
        "event_second": 10.67,
        "event_second_source": "csi_peak_estimate",
        "quality": "high",
    },
    {
        "file": "20260916T041644.333521Z-87120c6a.csv",
        "label": "mat_fall_supervised_12",
        "participant": "person1",
        "direction": "backward",
        "event_second": 9.98,
        "event_second_source": "csi_peak_estimate",
        "quality": "high",
    },
    {
        "file": "20260916T051952.996770Z-13c868e3.csv",
        "label": "mat_fall_supervised_13",
        "participant": "person8",
        "direction": "left_to_right",
        "event_second": 9.58,
        "event_second_source": "csi_peak_estimate",
        "quality": "high",
    },
    {
        "file": "20260916T052043.629092Z-da6c59f9.csv",
        "label": "mat_fall_supervised_14",
        "participant": "person8",
        "direction": "right_to_left",
        "event_second": 12.24,
        "event_second_source": "csi_peak_estimate",
        "quality": "medium_gap_before_event",
    },
]

# 소현(person9)은 학습·임계값 선택에 사용하지 않는 최종시험 전용이다.
FINAL_TEST_FALL_EVENTS = [
    {
        "file": "20260916T051004.513760Z-bc45c490.csv",
        "label": "mat_fall_supervised_15",
        "participant": "person9",
        "direction": "forward",
        "event_second": 11.68,
        "event_second_source": "csi_peak_estimate",
        "quality": "medium",
    },
    {
        "file": "20260916T051212.915131Z-823fa326.csv",
        "label": "mat_fall_supervised_16",
        "participant": "person9",
        "direction": "left_to_right",
        "event_second": 14.73,
        "event_second_source": "csi_peak_estimate",
        "quality": "high",
    },
]

TRAIN_MIXED_NORMAL_SESSION = {
    "file": "20260916T052202.145888Z-292bfa1e.csv",
    "label": "mat_mixed_normal_08",
    "participant": "person8",
    "quality": "high",
    "role": "train",
}

FINAL_TEST_MIXED_NORMAL_SESSION = {
    "file": "20260916T051528.329739Z-6c0bfe85.csv",
    "label": "mat_mixed_normal_09",
    "participant": "person9",
    "quality": "low_packet_rate_6.3hz_resampled",
    "role": "final_test",
}

# 모델 C의 첫 최종시험은 실패했으므로 더 이상 최종시험이 아니다.
# 원본과 실패 지표는 보존하고, 아래 세션은 C 개선용 개발 데이터로만 쓴다.
MODEL_C_ADAPTATION_FALL_EVENTS = [
    {
        "file": "20260916T063639.964481Z-5ece0b5a.csv",
        "label": "model_c_final_fall_01",
        "participant": "person1",
        "direction": "left_to_right",
        "event_second": 12.0,
        "event_second_source": "csi_motion_peak_after_countdown",
        "quality": "high",
    },
    {
        "file": "20260916T063753.390553Z-7dcc0495.csv",
        "label": "model_c_final_fall_02",
        "participant": "person1",
        "direction": "right_to_left",
        "event_second": 10.5,
        "event_second_source": "csi_motion_peak_after_countdown",
        "quality": "high",
    },
    {
        "file": "20260916T063849.272665Z-c99937d6.csv",
        "label": "model_c_final_fall_03",
        "participant": "person1",
        "direction": "forward",
        "event_second": 12.0,
        "event_second_source": "csi_motion_peak_after_countdown",
        "quality": "high",
    },
    {
        "file": "20260916T063958.647279Z-a40c6b86.csv",
        "label": "model_c_final_fall_04",
        "participant": "person1",
        "direction": "backward",
        "event_second": 13.5,
        "event_second_source": "csi_motion_peak_after_countdown",
        "quality": "high",
    },
]

MODEL_C_ADAPTATION_NORMAL_SESSION = {
    "file": "20260916T063043.544205Z-70cdac8c.csv",
    "label": "model_c_final_normal_01",
    "participant": "person1",
    "quality": "high_9.2hz",
    "role": "model_c_adaptation_after_failed_final",
}

HOLDOUT_FALL_EVENTS = [
    {
        "file": "20260916T011715.278150Z-47b50186.csv",
        "label": "mat_fall_supervised_01",
        "participant": "person1",
        "direction": "left_to_right",
        "event_second": 10.17,
        "quality": "low",
    },
    {
        "file": "20260916T020308.433829Z-e1428577.csv",
        "label": "mat_fall_supervised_08",
        "participant": "person7",
        "direction": "backward",
        "event_second": 12.09,
        "quality": "low",
    },
]


def load_amplitude(path: Path) -> tuple[np.ndarray, np.ndarray]:
    frame = pd.read_csv(path)
    raw = np.stack(
        frame["data"].map(
            lambda value: np.asarray(json.loads(value), dtype=np.float32)
        )
    )
    amplitude = np.hypot(raw[:, 0::2], raw[:, 1::2])

    received = pd.to_datetime(frame["received_at"], utc=True)
    elapsed = (received - received.iloc[0]).dt.total_seconds().to_numpy()
    order = np.argsort(elapsed)
    elapsed = elapsed[order]
    amplitude = amplitude[order]
    elapsed, unique_indices = np.unique(elapsed, return_index=True)
    return elapsed, amplitude[unique_indices]


def resample_10hz(path: Path) -> tuple[np.ndarray, np.ndarray]:
    elapsed, amplitude = load_amplitude(path)
    end_time = np.floor(elapsed[-1] * SAMPLE_RATE) / SAMPLE_RATE
    uniform_time = np.arange(0.0, end_time + 0.001, 1.0 / SAMPLE_RATE)
    uniform_amplitude = np.column_stack(
        [
            np.interp(uniform_time, elapsed, amplitude[:, index])
            for index in range(amplitude.shape[1])
        ]
    ).astype(np.float32)
    return uniform_time, uniform_amplitude


def robust_normalize(window: np.ndarray) -> np.ndarray:
    center = np.median(window, axis=0, keepdims=True)
    mad = np.median(np.abs(window - center), axis=0, keepdims=True)
    scale = np.maximum(1.4826 * mad, 1.0)
    normalized = np.clip((window - center) / scale, -10.0, 10.0)
    return normalized.astype(np.float32)


def make_continuous_windows(
    path: Path,
    active_subcarriers: np.ndarray,
    start_second: float,
) -> tuple[np.ndarray, np.ndarray]:
    uniform_time, amplitude = resample_10hz(path)
    amplitude = amplitude[:, active_subcarriers]
    first_index = int(np.ceil(start_second * SAMPLE_RATE))
    starts = np.arange(
        first_index,
        len(amplitude) - WINDOW_SAMPLES + 1,
        STRIDE_SAMPLES,
    )
    windows = np.stack(
        [
            robust_normalize(amplitude[start : start + WINDOW_SAMPLES])
            for start in starts
        ]
    )
    return windows, uniform_time[starts].astype(np.float32)


def make_fall_windows(
    event: dict[str, object],
    active_subcarriers: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    uniform_time, amplitude = resample_10hz(RAW_ROOT / str(event["file"]))
    amplitude = amplitude[:, active_subcarriers]

    # 낙상 순간이 창 안의 여러 위치에 놓이도록 원본에서 직접 자른다.
    start_seconds = (
        float(event["event_second"]) + FALL_WINDOW_OFFSETS_SECONDS
    )
    starts = np.rint(start_seconds * SAMPLE_RATE).astype(int)

    windows = []
    valid_start_seconds = []
    for start in starts:
        end = start + WINDOW_SAMPLES
        if start < 0 or end > len(amplitude):
            raise ValueError(f"Fall window outside session: {event}")
        windows.append(robust_normalize(amplitude[start:end]))
        valid_start_seconds.append(float(uniform_time[start]))

    return (
        np.stack(windows).astype(np.float32),
        np.asarray(valid_start_seconds, dtype=np.float32),
    )


def make_event_stream(
    event: dict[str, object],
    active_subcarriers: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """평가용 낙상 세션 전체를 연속된 2초 창으로 만든다."""
    windows, starts = make_continuous_windows(
        RAW_ROOT / str(event["file"]),
        active_subcarriers,
        EVENT_STREAM_START_SECOND,
    )
    event_seconds = np.full(
        len(windows),
        float(event["event_second"]),
        dtype=np.float32,
    )
    return windows, starts, event_seconds


def save_fall_events(
    output_name: str,
    events: list[dict[str, object]],
    active_subcarriers: np.ndarray,
) -> Path:
    all_windows = []
    all_starts = []
    participants = []
    directions = []
    qualities = []
    source_files = []

    for event in events:
        windows, starts = make_fall_windows(event, active_subcarriers)
        count = len(windows)
        all_windows.append(windows)
        all_starts.extend(starts.tolist())
        participants.extend([event["participant"]] * count)
        directions.extend([event["direction"]] * count)
        qualities.extend([event["quality"]] * count)
        source_files.extend([event["file"]] * count)

    output_path = OUTPUT_ROOT / output_name
    np.savez_compressed(
        output_path,
        windows=np.concatenate(all_windows).astype(np.float32),
        labels=np.ones(sum(len(item) for item in all_windows), dtype=np.int64),
        participant_ids=np.asarray(participants),
        directions=np.asarray(directions),
        qualities=np.asarray(qualities),
        source_files=np.asarray(source_files),
        window_start_seconds=np.asarray(all_starts, dtype=np.float32),
        sample_rate=np.int64(SAMPLE_RATE),
        window_seconds=np.float64(WINDOW_SECONDS),
        normalization=np.asarray(
            "per_window_per_subcarrier_median_mad_floor1_clip10"
        ),
    )
    return output_path


def save_event_stream(
    output_name: str,
    event: dict[str, object],
    active_subcarriers: np.ndarray,
) -> Path:
    windows, starts, event_seconds = make_event_stream(
        event,
        active_subcarriers,
    )
    output_path = OUTPUT_ROOT / output_name
    np.savez_compressed(
        output_path,
        windows=windows,
        labels=np.zeros(len(windows), dtype=np.int64),
        participant_ids=np.asarray([event["participant"]] * len(windows)),
        activities=np.asarray(["fall_stream"] * len(windows)),
        source_files=np.asarray([event["file"]] * len(windows)),
        window_start_seconds=starts,
        event_seconds=event_seconds,
        directions=np.asarray([event["direction"]] * len(windows)),
        qualities=np.asarray([event["quality"]] * len(windows)),
        sample_rate=np.int64(SAMPLE_RATE),
        window_seconds=np.float64(WINDOW_SECONDS),
        stride_seconds=np.float64(STRIDE_SECONDS),
        normalization=np.asarray(
            "per_window_per_subcarrier_median_mad_floor1_clip10"
        ),
    )
    return output_path


def save_event_streams(
    output_name: str,
    events: list[dict[str, object]],
    active_subcarriers: np.ndarray,
) -> Path:
    all_windows = []
    all_starts = []
    all_event_seconds = []
    all_participants = []
    all_sources = []
    all_directions = []
    all_qualities = []

    for event in events:
        windows, starts, event_seconds = make_event_stream(
            event,
            active_subcarriers,
        )
        count = len(windows)
        all_windows.append(windows)
        all_starts.append(starts)
        all_event_seconds.append(event_seconds)
        all_participants.extend([event["participant"]] * count)
        all_sources.extend([event["file"]] * count)
        all_directions.extend([event["direction"]] * count)
        all_qualities.extend([event["quality"]] * count)

    output_path = OUTPUT_ROOT / output_name
    windows = np.concatenate(all_windows).astype(np.float32)
    np.savez_compressed(
        output_path,
        windows=windows,
        labels=np.zeros(len(windows), dtype=np.int64),
        participant_ids=np.asarray(all_participants),
        activities=np.asarray(["fall_stream"] * len(windows)),
        source_files=np.asarray(all_sources),
        window_start_seconds=np.concatenate(all_starts).astype(np.float32),
        event_seconds=np.concatenate(all_event_seconds).astype(np.float32),
        directions=np.asarray(all_directions),
        qualities=np.asarray(all_qualities),
        sample_rate=np.int64(SAMPLE_RATE),
        window_seconds=np.float64(WINDOW_SECONDS),
        stride_seconds=np.float64(STRIDE_SECONDS),
        normalization=np.asarray(
            "per_window_per_subcarrier_median_mad_floor1_clip10"
        ),
    )
    return output_path


def save_mixed_normal_stream(
    output_name: str,
    session: dict[str, object],
    active_subcarriers: np.ndarray,
) -> Path:
    windows, starts = make_continuous_windows(
        RAW_ROOT / str(session["file"]),
        active_subcarriers,
        0.0,
    )
    output_path = OUTPUT_ROOT / output_name
    np.savez_compressed(
        output_path,
        windows=windows.astype(np.float32),
        labels=np.zeros(len(windows), dtype=np.int64),
        participant_ids=np.asarray([session["participant"]] * len(windows)),
        activities=np.asarray([session["label"]] * len(windows)),
        source_files=np.asarray([session["file"]] * len(windows)),
        window_start_seconds=starts.astype(np.float32),
        event_seconds=np.full(len(windows), np.nan, dtype=np.float32),
        qualities=np.asarray([session["quality"]] * len(windows)),
        sample_rate=np.int64(SAMPLE_RATE),
        window_seconds=np.float64(WINDOW_SECONDS),
        stride_seconds=np.float64(STRIDE_SECONDS),
        normalization=np.asarray(
            "per_window_per_subcarrier_median_mad_floor1_clip10"
        ),
    )
    return output_path


def main() -> None:
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

    _, baseline_amplitude = load_amplitude(RAW_ROOT / MAT_BASELINE)
    active_subcarriers = np.median(baseline_amplitude, axis=0) > 1.0
    if int(active_subcarriers.sum()) != 52:
        raise ValueError(
            f"Expected 52 active subcarriers, got {active_subcarriers.sum()}"
        )

    non_fall_windows = []
    non_fall_activities = []
    non_fall_sources = []
    non_fall_starts = []

    for file_name, activity, start_second in NON_FALL_SESSIONS:
        windows, starts = make_continuous_windows(
            RAW_ROOT / file_name,
            active_subcarriers,
            start_second,
        )
        non_fall_windows.append(windows)
        non_fall_activities.extend([activity] * len(windows))
        non_fall_sources.extend([file_name] * len(windows))
        non_fall_starts.extend(starts.tolist())

    normal_windows = np.concatenate(non_fall_windows).astype(np.float32)
    test_windows = normal_windows
    test_labels = np.zeros(len(normal_windows), dtype=np.int64)

    test_path = OUTPUT_ROOT / "person1_local_test.npz"
    np.savez_compressed(
        test_path,
        windows=test_windows,
        labels=test_labels,
        participant_ids=np.asarray(["person1"] * len(test_windows)),
        activities=np.asarray(non_fall_activities),
        source_files=np.asarray(non_fall_sources),
        window_start_seconds=np.asarray(non_fall_starts, dtype=np.float32),
        event_seconds=np.full(len(test_windows), np.nan, dtype=np.float32),
        sample_rate=np.int64(SAMPLE_RATE),
        window_seconds=np.float64(WINDOW_SECONDS),
        stride_seconds=np.float64(STRIDE_SECONDS),
        normalization=np.asarray(
            "per_window_per_subcarrier_median_mad_floor1_clip10"
        ),
    )

    train_path = save_fall_events(
        "local_finetune_falls.npz",
        TRAIN_FALL_EVENTS,
        active_subcarriers,
    )
    holdout_path = save_fall_events(
        "low_confidence_holdout_falls.npz",
        HOLDOUT_FALL_EVENTS,
        active_subcarriers,
    )
    validation_stream_path = save_event_stream(
        "person6_validation_fall_stream.npz",
        next(
            event
            for event in TRAIN_FALL_EVENTS
            if event["participant"] == "person6"
        ),
        active_subcarriers,
    )
    test_stream_path = save_event_streams(
        "person9_final_test_fall_streams.npz",
        FINAL_TEST_FALL_EVENTS,
        active_subcarriers,
    )
    model_b_falls_path = save_fall_events(
        "person9_model_b_falls.npz",
        FINAL_TEST_FALL_EVENTS,
        active_subcarriers,
    )
    model_b_diagnostic_path = save_event_stream(
        "person7_model_b_diagnostic_fall_stream.npz",
        HOLDOUT_FALL_EVENTS[-1],
        active_subcarriers,
    )
    model_c_validation_path = save_event_stream(
        "person1_model_c_validation_fall_stream.npz",
        LEGACY_PERSON1_FALL_EVENT,
        active_subcarriers,
    )
    model_c_diagnostic_path = save_event_stream(
        "person1_model_c_diagnostic_fall_stream.npz",
        HOLDOUT_FALL_EVENTS[0],
        active_subcarriers,
    )
    train_mixed_normal_path = save_mixed_normal_stream(
        "person8_train_mixed_normal.npz",
        TRAIN_MIXED_NORMAL_SESSION,
        active_subcarriers,
    )
    test_mixed_normal_path = save_mixed_normal_stream(
        "person9_final_test_mixed_normal.npz",
        FINAL_TEST_MIXED_NORMAL_SESSION,
        active_subcarriers,
    )
    model_c_adaptation_falls_path = save_fall_events(
        "person1_model_c_adaptation_falls.npz",
        MODEL_C_ADAPTATION_FALL_EVENTS,
        active_subcarriers,
    )
    model_c_adaptation_fall_streams_path = save_event_streams(
        "person1_model_c_adaptation_fall_streams.npz",
        MODEL_C_ADAPTATION_FALL_EVENTS,
        active_subcarriers,
    )
    all_local_fall_streams_path = save_event_streams(
        "all_local_fall_streams.npz",
        [
            *TRAIN_FALL_EVENTS,
            *FINAL_TEST_FALL_EVENTS,
            *MODEL_C_ADAPTATION_FALL_EVENTS,
        ],
        active_subcarriers,
    )
    model_c_adaptation_normal_path = save_mixed_normal_stream(
        "person1_model_c_adaptation_normal.npz",
        MODEL_C_ADAPTATION_NORMAL_SESSION,
        active_subcarriers,
    )

    annotation_path = OUTPUT_ROOT / "fall_event_annotations.json"
    annotation_path.write_text(
        json.dumps(
            {
                "train": [
                    event
                    for event in TRAIN_FALL_EVENTS
                    if event["participant"] != "person6"
                ],
                "validation": [
                    event
                    for event in TRAIN_FALL_EVENTS
                    if event["participant"] == "person6"
                ],
                "final_test": FINAL_TEST_FALL_EVENTS,
                "holdout": HOLDOUT_FALL_EVENTS,
                "mixed_normal": {
                    "train": TRAIN_MIXED_NORMAL_SESSION,
                    "final_test": FINAL_TEST_MIXED_NORMAL_SESSION,
                },
                "model_c_adaptation_after_failed_final": {
                    "falls": MODEL_C_ADAPTATION_FALL_EVENTS,
                    "normal": MODEL_C_ADAPTATION_NORMAL_SESSION,
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    print(f"Active subcarriers: {int(active_subcarriers.sum())}")
    print(
        "Fall time-position offsets: "
        f"{FALL_WINDOW_OFFSETS_SECONDS.tolist()}"
    )
    print(
        "Fine-tune fall windows: "
        f"{len(TRAIN_FALL_EVENTS) * len(FALL_WINDOW_OFFSETS_SECONDS)}"
    )
    print(
        f"Person1 test windows: {len(test_windows)} "
        f"(non_fall={int((test_labels == 0).sum())}, "
        "fall=0; fall event is stored as a separate stream)"
    )
    print(
        "Low-confidence holdout windows: "
        f"{len(HOLDOUT_FALL_EVENTS) * len(FALL_WINDOW_OFFSETS_SECONDS)}"
    )
    print(f"Saved: {train_path}")
    print(f"Saved: {test_path}")
    print(f"Saved: {holdout_path}")
    print(f"Saved: {validation_stream_path}")
    print(f"Saved: {test_stream_path}")
    print(f"Saved: {model_b_falls_path}")
    print(f"Saved: {model_b_diagnostic_path}")
    print(f"Saved: {model_c_validation_path}")
    print(f"Saved: {model_c_diagnostic_path}")
    print(f"Saved: {train_mixed_normal_path}")
    print(f"Saved: {test_mixed_normal_path}")
    print(f"Saved: {model_c_adaptation_falls_path}")
    print(f"Saved: {model_c_adaptation_fall_streams_path}")
    print(f"Saved: {all_local_fall_streams_path}")
    print(f"Saved: {model_c_adaptation_normal_path}")
    print(f"Saved: {annotation_path}")


if __name__ == "__main__":
    main()
