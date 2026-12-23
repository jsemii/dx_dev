#!/usr/bin/env python3
from copy import deepcopy
from pathlib import Path
import argparse
import json
import sys

import numpy as np
import torch
from torch import nn
from torch.utils.data import DataLoader, TensorDataset, WeightedRandomSampler


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from train_fall_public import FallCNN  # noqa: E402


PUBLIC_TRAIN = (
    PROJECT_ROOT
    / "data/processed/public/espfi/train_amp__fall_nonfall_10hz_2s.npz"
)
PUBLIC_TEST = (
    PROJECT_ROOT
    / "data/processed/public/espfi/test_amp__fall_nonfall_10hz_2s.npz"
)
LOCAL_ROOT = PROJECT_ROOT / "data/processed/site-01/local_fall"
LOCAL_FALLS = LOCAL_ROOT / "local_finetune_falls.npz"
LOCAL_PERSON1 = LOCAL_ROOT / "person1_local_test.npz"
VALIDATION_FALL_STREAM = LOCAL_ROOT / "person6_validation_fall_stream.npz"
TRAIN_MIXED_NORMAL = LOCAL_ROOT / "person8_train_mixed_normal.npz"
TEST_FALL_STREAM = LOCAL_ROOT / "person9_final_test_fall_streams.npz"
TEST_MIXED_NORMAL = LOCAL_ROOT / "person9_final_test_mixed_normal.npz"
MODEL_B_FALLS = LOCAL_ROOT / "person9_model_b_falls.npz"
MODEL_B_DIAGNOSTIC = (
    LOCAL_ROOT / "person7_model_b_diagnostic_fall_stream.npz"
)
MODEL_C_VALIDATION = (
    LOCAL_ROOT / "person1_model_c_validation_fall_stream.npz"
)
MODEL_C_DIAGNOSTIC = (
    LOCAL_ROOT / "person1_model_c_diagnostic_fall_stream.npz"
)
MODEL_C_ADAPTATION_FALLS = (
    LOCAL_ROOT / "person1_model_c_adaptation_falls.npz"
)
MODEL_C_ADAPTATION_FALL_STREAMS = (
    LOCAL_ROOT / "person1_model_c_adaptation_fall_streams.npz"
)
MODEL_C_ADAPTATION_NORMAL = (
    LOCAL_ROOT / "person1_model_c_adaptation_normal.npz"
)
MODEL_C_VALIDATION_SOURCE = "20260916T011957.368355Z-c9b3e463.csv"
PUBLIC_MODEL = PROJECT_ROOT / "models/fall/espfi_public_fall_cnn.pt"
OUTPUT_ROOT = PROJECT_ROOT / "models/fall"

SEED = 42
EPOCHS = 8
BATCH_SIZE = 128
LEARNING_RATE = 1e-4
MODEL_C_EPOCHS = 20
MODEL_C_LEARNING_RATE = 3e-4
MODEL_C_HARD_NEGATIVE_QUANTILE = 0.60
MODEL_C_HARD_NEGATIVE_REPEATS = 12

WINDOW_SECONDS = 2.0
EVENT_LOOKBACK_WINDOWS = 3
EVENT_TOP_PROBABILITIES = 2
POST_EVENT_LOOKAHEAD_WINDOWS = 2
POST_EVENT_QUIET_BONUS = 0.05
EVENT_COOLDOWN_SECONDS = 5.0
EVENT_MATCH_BEFORE_SECONDS = 2.0
EVENT_MATCH_AFTER_SECONDS = 3.0
TARGET_VALIDATION_RECALL = 1.0

# 같은 사람의 같은 파일 구간을 훈련과 평가에 동시에 넣지 않는다.
TRAIN_NON_FALL_ACTIVITIES = {
    "empty",
    "stand_still",
    "sit_still",
    "mat_empty",
    "mat_walk",
    "sit_stand",
    "bend_pickup",
    "mat_bend_pickup",
    "mat_lie_down_slow",
}
VALIDATION_NON_FALL_ACTIVITIES = {
    "walk",
    "mat_sit_stand",
}


def choose_device() -> torch.device:
    if torch.backends.mps.is_available():
        return torch.device("mps")
    if torch.cuda.is_available():
        return torch.device("cuda")
    return torch.device("cpu")


def augment(
    windows: np.ndarray,
    repeats: int,
    *,
    noise_std: float,
    seed: int,
    mask_probability: float,
) -> np.ndarray:
    """크기·잡음·부분 신호 손실을 작게 적용한다.

    시간 위치 변화는 prepare_local_fall.py가 원본 연속 신호에서 직접
    여러 창을 잘라 생성한다. 여기서는 순환 이동을 사용하지 않는다.
    """
    rng = np.random.default_rng(seed)
    outputs = [windows.astype(np.float32)]

    for _ in range(repeats - 1):
        global_scale = rng.uniform(
            0.90,
            1.10,
            size=(len(windows), 1, 1),
        ).astype(np.float32)
        subcarrier_scale = rng.uniform(
            0.97,
            1.03,
            size=(len(windows), 1, windows.shape[2]),
        ).astype(np.float32)
        noise = rng.normal(
            0.0,
            noise_std,
            size=windows.shape,
        ).astype(np.float32)
        augmented = windows * global_scale * subcarrier_scale + noise

        for sample in augmented:
            # 52개 중 연속된 2~5개 부반송파가 약해지는 상황을 모사한다.
            if rng.random() < mask_probability:
                width = int(rng.integers(2, 6))
                start = int(rng.integers(0, sample.shape[1] - width + 1))
                sample[:, start : start + width] = 0.0

            # 순간적으로 1~2개의 10 Hz 프레임을 놓치는 상황을 모사한다.
            if rng.random() < mask_probability:
                height = int(rng.integers(1, 3))
                start = int(rng.integers(0, sample.shape[0] - height + 1))
                sample[start : start + height, :] = 0.0

        outputs.append(np.clip(augmented, -10.0, 10.0))

    return np.concatenate(outputs).astype(np.float32)


def make_loader(
    windows: np.ndarray,
    labels: np.ndarray,
    *,
    balanced: bool,
    positive_sampling_fraction: float = 0.50,
) -> DataLoader:
    dataset = TensorDataset(
        torch.from_numpy(windows).float(),
        torch.from_numpy(labels).long(),
    )

    if balanced:
        counts = np.bincount(labels, minlength=2)
        class_sampling_mass = np.asarray(
            [1.0 - positive_sampling_fraction, positive_sampling_fraction],
            dtype=np.float64,
        )
        sample_weights = class_sampling_mass[labels] / counts[labels]
        generator = torch.Generator().manual_seed(SEED)
        sampler = WeightedRandomSampler(
            torch.from_numpy(sample_weights).double(),
            num_samples=len(labels),
            replacement=True,
            generator=generator,
        )
        return DataLoader(
            dataset,
            batch_size=BATCH_SIZE,
            sampler=sampler,
            num_workers=0,
        )

    return DataLoader(
        dataset,
        batch_size=BATCH_SIZE,
        shuffle=False,
        num_workers=0,
    )


@torch.no_grad()
def predict_probabilities(
    model: nn.Module,
    windows: np.ndarray,
    device: torch.device,
) -> np.ndarray:
    loader = make_loader(
        windows,
        np.zeros(len(windows), dtype=np.int64),
        balanced=False,
    )
    model.eval()
    probabilities = []
    for batch_windows, _ in loader:
        logits = model(batch_windows.to(device))
        probabilities.append(
            torch.softmax(logits, dim=1)[:, 1].cpu().numpy()
        )
    return np.concatenate(probabilities)


def calculate_metrics(
    labels: np.ndarray,
    probabilities: np.ndarray,
    threshold: float,
) -> dict[str, float | int]:
    predictions = (probabilities >= threshold).astype(np.int64)
    tp = int(((predictions == 1) & (labels == 1)).sum())
    tn = int(((predictions == 0) & (labels == 0)).sum())
    fp = int(((predictions == 1) & (labels == 0)).sum())
    fn = int(((predictions == 0) & (labels == 1)).sum())
    accuracy = (tp + tn) / len(labels)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = (
        2 * precision * recall / (precision + recall)
        if precision + recall
        else 0.0
    )
    false_positive_rate = fp / (fp + tn) if fp + tn else 0.0
    return {
        "threshold": float(threshold),
        "accuracy": accuracy,
        "fall_precision": precision,
        "fall_recall": recall,
        "fall_f1": f1,
        "false_positive_rate": false_positive_rate,
        "tn": tn,
        "fp": fp,
        "fn": fn,
        "tp": tp,
    }


def select_threshold(
    labels: np.ndarray,
    probabilities: np.ndarray,
) -> tuple[float, dict[str, float | int]]:
    candidates = np.arange(0.05, 0.951, 0.01)
    scored = [
        calculate_metrics(labels, probabilities, float(value))
        for value in candidates
    ]
    best = max(
        scored,
        key=lambda item: (
            item["fall_f1"],
            item["fall_recall"],
            -item["false_positive_rate"],
        ),
    )
    return float(best["threshold"]), best


def subset_by_activity(
    data: np.lib.npyio.NpzFile,
    allowed: set[str],
) -> tuple[np.ndarray, np.ndarray]:
    activities = data["activities"].astype(str)
    mask = np.isin(activities, np.asarray(sorted(allowed)))
    return (
        data["windows"][mask].astype(np.float32),
        data["labels"][mask].astype(np.int64),
    )


def stream_subset(
    data: np.lib.npyio.NpzFile,
    allowed_activities: set[str],
) -> dict[str, np.ndarray]:
    activities = data["activities"].astype(str)
    mask = np.isin(activities, np.asarray(sorted(allowed_activities)))
    return {
        "windows": data["windows"][mask].astype(np.float32),
        "activities": activities[mask],
        "source_files": data["source_files"][mask].astype(str),
        "window_start_seconds": data["window_start_seconds"][mask].astype(
            np.float32
        ),
        "event_seconds": data["event_seconds"][mask].astype(np.float32),
    }


def stream_from_npz(data: np.lib.npyio.NpzFile) -> dict[str, np.ndarray]:
    return {
        "windows": data["windows"].astype(np.float32),
        "activities": data["activities"].astype(str),
        "source_files": data["source_files"].astype(str),
        "window_start_seconds": data["window_start_seconds"].astype(
            np.float32
        ),
        "event_seconds": data["event_seconds"].astype(np.float32),
    }


def combine_streams(*streams: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    keys = (
        "windows",
        "activities",
        "source_files",
        "window_start_seconds",
        "event_seconds",
    )
    return {
        key: np.concatenate([stream[key] for stream in streams])
        for key in keys
    }


def motion_scores(windows: np.ndarray) -> np.ndarray:
    return np.median(np.abs(np.diff(windows, axis=1)), axis=(1, 2))


def aggregate_event_scores(
    probabilities: np.ndarray,
    windows: np.ndarray,
    source_files: np.ndarray,
    starts: np.ndarray,
) -> np.ndarray:
    """연속 창 확률과 낙상 후 움직임 감소를 하나의 후보 점수로 묶는다."""
    scores = np.zeros(len(probabilities), dtype=np.float32)
    motion = motion_scores(windows)

    for source in np.unique(source_files):
        indices = np.flatnonzero(source_files == source)
        indices = indices[np.argsort(starts[indices])]
        session_motion_median = float(np.median(motion[indices]))

        for position, index in enumerate(indices):
            left = max(0, position - EVENT_LOOKBACK_WINDOWS + 1)
            recent_indices = indices[left : position + 1]
            recent = np.sort(probabilities[recent_indices])
            count = min(EVENT_TOP_PROBABILITIES, len(recent))
            score = float(np.mean(recent[-count:]))

            # 움직임 감소는 필수 조건이 아니라 최대 0.05의 보조 점수다.
            post_indices = indices[
                position + 1 : position + 1 + POST_EVENT_LOOKAHEAD_WINDOWS
            ]
            if len(post_indices) and float(np.median(motion[post_indices])) <= (
                session_motion_median
            ):
                score += POST_EVENT_QUIET_BONUS

            scores[index] = min(score, 1.0)

    return scores


def detect_events(
    probabilities: np.ndarray,
    stream: dict[str, np.ndarray],
    threshold: float,
) -> list[dict[str, float | str]]:
    source_files = stream["source_files"]
    starts = stream["window_start_seconds"]
    scores = aggregate_event_scores(
        probabilities,
        stream["windows"],
        source_files,
        starts,
    )
    detections: list[dict[str, float | str]] = []

    for source in np.unique(source_files):
        indices = np.flatnonzero(source_files == source)
        indices = indices[np.argsort(starts[indices])]
        candidates = [index for index in indices if scores[index] >= threshold]
        if not candidates:
            continue

        clusters: list[list[int]] = [[candidates[0]]]
        for index in candidates[1:]:
            previous = clusters[-1][-1]
            if starts[index] - starts[previous] <= EVENT_COOLDOWN_SECONDS:
                clusters[-1].append(index)
            else:
                clusters.append([index])

        for cluster in clusters:
            best_index = max(cluster, key=lambda index: scores[index])
            detections.append(
                {
                    "source_file": str(source),
                    "second": float(starts[best_index] + WINDOW_SECONDS / 2.0),
                    "score": float(scores[best_index]),
                }
            )

    return detections


def evaluate_event_detector(
    probabilities: np.ndarray,
    stream: dict[str, np.ndarray],
    threshold: float,
) -> dict[str, object]:
    detections = detect_events(probabilities, stream, threshold)
    source_files = stream["source_files"]
    starts = stream["window_start_seconds"]
    event_seconds = stream["event_seconds"]

    actual_events: list[tuple[str, float]] = []
    total_duration_seconds = 0.0
    for source in np.unique(source_files):
        indices = np.flatnonzero(source_files == source)
        total_duration_seconds += float(starts[indices].max() - starts[indices].min())
        total_duration_seconds += WINDOW_SECONDS
        finite = event_seconds[indices][np.isfinite(event_seconds[indices])]
        if len(finite):
            actual_events.append((str(source), float(finite[0])))

    matched_detection_indices: set[int] = set()
    tp = 0
    for source, event_second in actual_events:
        matching = [
            index
            for index, detection in enumerate(detections)
            if index not in matched_detection_indices
            and detection["source_file"] == source
            and event_second - EVENT_MATCH_BEFORE_SECONDS
            <= float(detection["second"])
            <= event_second + EVENT_MATCH_AFTER_SECONDS
        ]
        if matching:
            best = max(
                matching,
                key=lambda index: float(detections[index]["score"]),
            )
            matched_detection_indices.add(best)
            tp += 1

    fn = len(actual_events) - tp
    fp = len(detections) - len(matched_detection_indices)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = (
        2.0 * precision * recall / (precision + recall)
        if precision + recall
        else 0.0
    )
    hours = total_duration_seconds / 3600.0
    false_events_per_hour = fp / hours if hours else 0.0
    return {
        "threshold": float(threshold),
        "actual_fall_events": len(actual_events),
        "detected_fall_events": tp,
        "missed_fall_events": fn,
        "false_events": fp,
        "fall_precision": precision,
        "fall_recall": recall,
        "fall_f1": f1,
        "false_events_per_hour": false_events_per_hour,
        "evaluated_duration_seconds": total_duration_seconds,
        "detections": detections,
    }


def select_event_threshold(
    probabilities: np.ndarray,
    stream: dict[str, np.ndarray],
) -> tuple[float, dict[str, object]]:
    scored = [
        evaluate_event_detector(probabilities, stream, float(threshold))
        for threshold in np.arange(0.05, 0.951, 0.01)
    ]
    recall_candidates = [
        item
        for item in scored
        if float(item["fall_recall"]) >= TARGET_VALIDATION_RECALL
    ]

    if recall_candidates:
        # 낙상을 모두 잡는 후보 중 오탐이 가장 적고 임계값이 높은 것을 택한다.
        best = min(
            recall_candidates,
            key=lambda item: (
                int(item["false_events"]),
                -float(item["fall_f1"]),
                -float(item["threshold"]),
            ),
        )
    else:
        best = max(
            scored,
            key=lambda item: (
                float(item["fall_recall"]),
                float(item["fall_f1"]),
                -int(item["false_events"]),
            ),
        )
    return float(best["threshold"]), best


def print_event_metrics(title: str, metrics: dict[str, object]) -> None:
    print(f"\n{title}")
    print(f"  threshold={float(metrics['threshold']):.2f}")
    print(
        "  fall_events="
        f"{int(metrics['detected_fall_events'])}/"
        f"{int(metrics['actual_fall_events'])}"
    )
    print(f"  fall_recall={float(metrics['fall_recall']):.4f}")
    print(f"  fall_precision={float(metrics['fall_precision']):.4f}")
    print(f"  fall_f1={float(metrics['fall_f1']):.4f}")
    print(f"  false_events={int(metrics['false_events'])}")
    print(
        "  false_events_per_hour="
        f"{float(metrics['false_events_per_hour']):.2f}"
    )


def print_metrics(title: str, metrics: dict[str, float | int]) -> None:
    print(f"\n{title}")
    print(f"  threshold={metrics['threshold']:.2f}")
    print(f"  accuracy={metrics['accuracy']:.4f}")
    print(f"  fall_precision={metrics['fall_precision']:.4f}")
    print(f"  fall_recall={metrics['fall_recall']:.4f}")
    print(f"  fall_f1={metrics['fall_f1']:.4f}")
    print(f"  false_positive_rate={metrics['false_positive_rate']:.4f}")
    print(
        "  confusion [[TN, FP], [FN, TP]]="
        f"[[{metrics['tn']}, {metrics['fp']}], "
        f"[{metrics['fn']}, {metrics['tp']}]]"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--variant",
        choices=("a", "b", "c"),
        default="c",
        help="a holds out person9; b learns person9; c personalizes person1",
    )
    args = parser.parse_args()
    variant = args.variant

    np.random.seed(SEED)
    torch.manual_seed(SEED)
    device = choose_device()

    public_train = np.load(PUBLIC_TRAIN)
    public_test = np.load(PUBLIC_TEST)
    local_falls = np.load(LOCAL_FALLS)
    person1 = np.load(LOCAL_PERSON1)
    validation_fall = np.load(VALIDATION_FALL_STREAM)
    train_mixed_normal = np.load(TRAIN_MIXED_NORMAL)
    test_fall = np.load(TEST_FALL_STREAM)
    test_mixed_normal = np.load(TEST_MIXED_NORMAL)
    model_b_falls = np.load(MODEL_B_FALLS)
    model_b_diagnostic = np.load(MODEL_B_DIAGNOSTIC)
    model_c_validation = np.load(MODEL_C_VALIDATION)
    model_c_diagnostic = np.load(MODEL_C_DIAGNOSTIC)
    model_c_adaptation_falls = np.load(MODEL_C_ADAPTATION_FALLS)
    model_c_adaptation_fall_streams = np.load(
        MODEL_C_ADAPTATION_FALL_STREAMS
    )
    model_c_adaptation_normal = np.load(MODEL_C_ADAPTATION_NORMAL)

    public_train_windows = public_train["windows"].astype(np.float32)
    public_train_labels = public_train["labels"].astype(np.int64)

    # 사람6의 07은 검증용, 사람2~5의 02·04·05·06은 미세조정용이다.
    participants = local_falls["participant_ids"].astype(str)
    local_train_falls = local_falls["windows"][
        participants != "person6"
    ].astype(np.float32)
    if variant == "c":
        source_files = local_falls["source_files"].astype(str)
        local_train_falls = local_falls["windows"][
            (participants != "person6")
            & (source_files != MODEL_C_VALIDATION_SOURCE)
        ].astype(np.float32)
    if variant in {"b", "c"}:
        local_train_falls = np.concatenate(
            [
                local_train_falls,
                model_b_falls["windows"].astype(np.float32),
                *(
                    [model_c_adaptation_falls["windows"].astype(np.float32)]
                    if variant == "c"
                    else []
                ),
            ]
        )
    if variant == "c":
        # 모델 C는 사람1 맞춤형이다. 사람1의 모든 기존 정상 행동과
        # 사람9의 복합 정상 행동을 학습하고, 학습에 전혀 쓰지 않은
        # 사람8의 90초 복합 정상 세션으로 오탐을 검증한다.
        person1_labels = person1["labels"].astype(np.int64)
        person1_train_nonfalls = person1["windows"][
            person1_labels == 0
        ].astype(np.float32)
        local_train_nonfalls = np.concatenate(
            [
                person1_train_nonfalls,
                test_mixed_normal["windows"].astype(np.float32),
                model_c_adaptation_normal["windows"].astype(np.float32),
            ]
        )
        validation_nonfall_stream = stream_from_npz(train_mixed_normal)
    else:
        person1_train_nonfalls, _ = subset_by_activity(
            person1,
            TRAIN_NON_FALL_ACTIVITIES,
        )
        local_train_nonfalls = np.concatenate(
            [
                person1_train_nonfalls,
                train_mixed_normal["windows"].astype(np.float32),
                *(
                    [test_mixed_normal["windows"].astype(np.float32)]
                    if variant == "b"
                    else []
                ),
            ]
        )
        validation_nonfall_stream = stream_subset(
            person1,
            VALIDATION_NON_FALL_ACTIVITIES,
        )
    test_nonfall_stream = stream_from_npz(test_mixed_normal)
    validation_stream = combine_streams(
        validation_nonfall_stream,
        stream_from_npz(
            model_c_validation if variant == "c" else validation_fall
        ),
    )
    if variant == "a":
        test_stream = combine_streams(
            test_nonfall_stream,
            stream_from_npz(test_fall),
        )
        evaluation_name = "Person9 final"
    elif variant == "b":
        test_stream = stream_from_npz(model_b_diagnostic)
        evaluation_name = "Person7 low-confidence diagnostic"
    else:
        test_stream = stream_from_npz(model_c_diagnostic)
        evaluation_name = "Person1 low-confidence diagnostic"

    adaptation_normal_stream = (
        stream_from_npz(model_c_adaptation_normal)
        if variant == "c"
        else None
    )
    adaptation_fall_stream = (
        stream_from_npz(model_c_adaptation_fall_streams)
        if variant == "c"
        else None
    )
    threshold_selection_stream = (
        combine_streams(
            validation_stream,
            adaptation_normal_stream,
            adaptation_fall_stream,
        )
        if adaptation_normal_stream is not None
        and adaptation_fall_stream is not None
        else validation_stream
    )

    augmented_falls = augment(
        local_train_falls,
        repeats=20,
        noise_std=0.05,
        seed=SEED,
        mask_probability=0.50,
    )
    augmented_nonfalls = augment(
        local_train_nonfalls,
        repeats=3,
        noise_std=0.03,
        seed=SEED + 1,
        mask_probability=0.25,
    )

    training_windows = np.concatenate(
        [
            public_train_windows,
            augmented_falls,
            augmented_nonfalls,
        ]
    )
    training_labels = np.concatenate(
        [
            public_train_labels,
            np.ones(len(augmented_falls), dtype=np.int64),
            np.zeros(len(augmented_nonfalls), dtype=np.int64),
        ]
    )

    checkpoint = torch.load(
        PUBLIC_MODEL,
        map_location="cpu",
        weights_only=False,
    )
    model = FallCNN()
    model.load_state_dict(checkpoint["model_state_dict"])
    model = model.to(device)

    hard_negative_count = 0
    if variant == "c":
        # 공개 모델이 사람1 정상 행동을 낙상으로 착각하는 상위 20% 구간을
        # 찾아 반복 학습한다. 최종시험용 새 데이터에는 접근하지 않는다.
        model_c_hard_negative_source = np.concatenate(
            [
                person1_train_nonfalls,
                model_c_adaptation_normal["windows"].astype(np.float32),
            ]
        )
        person1_normal_probabilities = predict_probabilities(
            model,
            model_c_hard_negative_source,
            device,
        )
        hard_threshold = float(
            np.quantile(
                person1_normal_probabilities,
                MODEL_C_HARD_NEGATIVE_QUANTILE,
            )
        )
        hard_negative_windows = model_c_hard_negative_source[
            person1_normal_probabilities >= hard_threshold
        ]
        augmented_hard_negatives = augment(
            hard_negative_windows,
            repeats=MODEL_C_HARD_NEGATIVE_REPEATS,
            noise_std=0.02,
            seed=SEED + 2,
            mask_probability=0.15,
        )
        hard_negative_count = len(augmented_hard_negatives)
        training_windows = np.concatenate(
            [training_windows, augmented_hard_negatives]
        )
        training_labels = np.concatenate(
            [
                training_labels,
                np.zeros(hard_negative_count, dtype=np.int64),
            ]
        )

    print(f"Model variant: {variant.upper()}")
    print(f"Device: {device}")
    print(
        f"Fine-tune set: {len(training_labels)} "
        f"(non_fall={int((training_labels == 0).sum())}, "
        f"fall={int((training_labels == 1).sum())})"
    )
    print(
        "Local fall augmentation: "
        f"{len(local_train_falls)} source windows -> "
        f"{len(augmented_falls)} augmented windows"
    )
    if variant == "c":
        print(
            "Person1 hard-negative mining: "
            f"{len(hard_negative_windows)} source windows -> "
            f"{hard_negative_count} weighted training windows"
        )
    print(
        "Validation stream: "
        f"{len(validation_stream['windows'])} windows, "
        f"{len(np.unique(validation_stream['source_files']))} sessions"
    )
    print(
        f"{evaluation_name} stream: "
        f"{len(test_stream['windows'])} windows, "
        f"{len(np.unique(test_stream['source_files']))} sessions"
    )

    # 미세조정 전 기준 성능도 같은 검증/평가 규칙으로 기록한다.
    before_selection_probabilities = predict_probabilities(
        model,
        threshold_selection_stream["windows"],
        device,
    )
    before_threshold, _ = select_event_threshold(
        before_selection_probabilities,
        threshold_selection_stream,
    )
    before_validation = evaluate_event_detector(
        predict_probabilities(model, validation_stream["windows"], device),
        validation_stream,
        before_threshold,
    )
    before_adaptation_normal = (
        evaluate_event_detector(
            predict_probabilities(
                model,
                adaptation_normal_stream["windows"],
                device,
            ),
            adaptation_normal_stream,
            before_threshold,
        )
        if adaptation_normal_stream is not None
        else None
    )
    before_adaptation_falls = (
        evaluate_event_detector(
            predict_probabilities(
                model,
                adaptation_fall_stream["windows"],
                device,
            ),
            adaptation_fall_stream,
            before_threshold,
        )
        if adaptation_fall_stream is not None
        else None
    )
    before_test_probabilities = predict_probabilities(
        model,
        test_stream["windows"],
        device,
    )
    before_test = evaluate_event_detector(
        before_test_probabilities,
        test_stream,
        before_threshold,
    )

    train_loader = make_loader(
        training_windows,
        training_labels,
        balanced=True,
        positive_sampling_fraction=0.25 if variant == "c" else 0.50,
    )
    loss_function = nn.CrossEntropyLoss()
    epochs = MODEL_C_EPOCHS if variant == "c" else EPOCHS
    learning_rate = (
        MODEL_C_LEARNING_RATE if variant == "c" else LEARNING_RATE
    )
    optimizer = torch.optim.Adam(model.parameters(), lr=learning_rate)

    best_state = deepcopy(model.state_dict())
    best_epoch = 0
    best_threshold = before_threshold
    best_validation = before_validation
    best_adaptation_normal = before_adaptation_normal
    best_adaptation_falls = before_adaptation_falls

    for epoch in range(1, epochs + 1):
        model.train()
        total_loss = 0.0
        seen = 0

        for windows, labels in train_loader:
            windows = windows.to(device)
            labels = labels.to(device)
            optimizer.zero_grad(set_to_none=True)
            logits = model(windows)
            loss = loss_function(logits, labels)
            loss.backward()
            optimizer.step()
            total_loss += float(loss.item()) * len(labels)
            seen += len(labels)

        selection_probabilities = predict_probabilities(
            model,
            threshold_selection_stream["windows"],
            device,
        )
        threshold, _ = select_event_threshold(
            selection_probabilities,
            threshold_selection_stream,
        )
        validation = evaluate_event_detector(
            predict_probabilities(model, validation_stream["windows"], device),
            validation_stream,
            threshold,
        )
        adaptation_normal = (
            evaluate_event_detector(
                predict_probabilities(
                    model,
                    adaptation_normal_stream["windows"],
                    device,
                ),
                adaptation_normal_stream,
                threshold,
            )
            if adaptation_normal_stream is not None
            else None
        )
        adaptation_falls = (
            evaluate_event_detector(
                predict_probabilities(
                    model,
                    adaptation_fall_stream["windows"],
                    device,
                ),
                adaptation_fall_stream,
                threshold,
            )
            if adaptation_fall_stream is not None
            else None
        )
        adaptation_false_events = (
            int(adaptation_normal["false_events"])
            if adaptation_normal is not None
            else 0
        )
        adaptation_fall_recall = (
            float(adaptation_falls["fall_recall"])
            if adaptation_falls is not None
            else 0.0
        )
        print(
            f"Epoch {epoch:02d}/{epochs} "
            f"loss={total_loss / seen:.4f} "
            f"threshold={threshold:.2f} "
            f"val_events={validation['detected_fall_events']}/"
            f"{validation['actual_fall_events']} "
            f"val_false_events={validation['false_events']} "
            f"adapt_falls={int(adaptation_falls['detected_fall_events']) if adaptation_falls is not None else 0}/"
            f"{int(adaptation_falls['actual_fall_events']) if adaptation_falls is not None else 0} "
            f"adapt_normal_false_events={adaptation_false_events}"
        )

        candidate_key = (
            float(validation["fall_recall"]),
            adaptation_fall_recall,
            -int(validation["false_events"]),
            -adaptation_false_events,
            -int(adaptation_falls["false_events"])
            if adaptation_falls is not None
            else 0,
            float(validation["fall_f1"]),
            float(threshold),
        )
        best_adaptation_false_events = (
            int(best_adaptation_normal["false_events"])
            if best_adaptation_normal is not None
            else 0
        )
        best_key = (
            float(best_validation["fall_recall"]),
            float(best_adaptation_falls["fall_recall"])
            if best_adaptation_falls is not None
            else 0.0,
            -int(best_validation["false_events"]),
            -best_adaptation_false_events,
            -int(best_adaptation_falls["false_events"])
            if best_adaptation_falls is not None
            else 0,
            float(best_validation["fall_f1"]),
            float(best_threshold),
        )
        if candidate_key > best_key:
            best_state = deepcopy(model.state_dict())
            best_epoch = epoch
            best_threshold = threshold
            best_validation = validation
            best_adaptation_normal = adaptation_normal
            best_adaptation_falls = adaptation_falls

    model.load_state_dict(best_state)
    test_probabilities = predict_probabilities(
        model,
        test_stream["windows"],
        device,
    )
    final_test = evaluate_event_detector(
        test_probabilities,
        test_stream,
        best_threshold,
    )
    public_test_probabilities = predict_probabilities(
        model,
        public_test["windows"].astype(np.float32),
        device,
    )
    public_test_metrics = calculate_metrics(
        public_test["labels"].astype(np.int64),
        public_test_probabilities,
        0.5,
    )
    internal_gate_passed = (
        int(best_validation["actual_fall_events"]) > 0
        and int(best_validation["detected_fall_events"])
        == int(best_validation["actual_fall_events"])
        and int(best_validation["false_events"]) <= 1
        and (
            best_adaptation_normal is None
            or int(best_adaptation_normal["false_events"]) <= 1
        )
        and best_adaptation_falls is not None
        and int(best_adaptation_falls["detected_fall_events"])
        == int(best_adaptation_falls["actual_fall_events"])
        and int(best_adaptation_falls["false_events"]) <= 1
    )

    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    model_path = OUTPUT_ROOT / f"two_board_fall_model_{variant}.pt"
    metrics_path = OUTPUT_ROOT / f"two_board_fall_model_{variant}_metrics.json"
    torch.save(
        {
            "model_state_dict": best_state,
            "model_variant": variant.upper(),
            "model_name": "FallCNN",
            "input_shape": [20, 52],
            "label_names": ["non_fall", "fall"],
            "sample_rate": 10,
            "window_seconds": 2.0,
            "normalization": str(public_train["normalization"]),
            "decision_threshold": best_threshold,
            "best_epoch": best_epoch,
            "internal_gate_passed": internal_gate_passed,
            "hard_negative_training_windows": hard_negative_count,
            "event_detector": {
                "lookback_windows": EVENT_LOOKBACK_WINDOWS,
                "top_probabilities": EVENT_TOP_PROBABILITIES,
                "post_event_quiet_bonus": POST_EVENT_QUIET_BONUS,
                "cooldown_seconds": EVENT_COOLDOWN_SECONDS,
                "match_before_seconds": EVENT_MATCH_BEFORE_SECONDS,
                "match_after_seconds": EVENT_MATCH_AFTER_SECONDS,
            },
        },
        model_path,
    )

    report = {
        "model_variant": variant.upper(),
        "evaluation_name": evaluation_name,
        "best_epoch": best_epoch,
        "internal_gate_passed": internal_gate_passed,
        "hard_negative_training_windows": hard_negative_count,
        "decision_threshold": best_threshold,
        "before_finetuning_validation_events": before_validation,
        "before_finetuning_adaptation_normal_events": before_adaptation_normal,
        "before_finetuning_adaptation_fall_events": before_adaptation_falls,
        "before_finetuning_evaluation_events": before_test,
        "after_finetuning_validation_events": best_validation,
        "after_finetuning_adaptation_normal_events": best_adaptation_normal,
        "after_finetuning_adaptation_fall_events": best_adaptation_falls,
        "after_finetuning_evaluation_events": final_test,
        "after_finetuning_public_window_test_at_0_5": public_test_metrics,
        "evaluation_events_detected": int(final_test["detected_fall_events"]),
        "limitations": [
            "Validation currently contains one independent fall event.",
            *(
                [
                    "Person9 final test contains two independent fall events.",
                    "Person9 mixed-normal data was recorded at about 6.3 Hz and resampled to 10 Hz.",
                ]
                if variant == "a"
                else (
                    [
                        "Model B uses person9 data for training, so person9 is not an independent final test.",
                        "Person7 diagnostic fall has low confidence and is not a final performance estimate.",
                        "Model B still needs a new participant such as person10 for final testing.",
                    ]
                    if variant == "b"
                    else [
                        "Model C is personalized for person1 in the fixed layout.",
                        "The failed first final-test sessions are now development-only adaptation data.",
                        "Person1 diagnostic fall has low confidence and is not a final performance estimate.",
                        "Model C still needs newly recorded person1 sessions for final testing.",
                    ]
                )
            ),
            "False-events-per-hour is extrapolated from short recordings.",
            "This is a fixed-layout prototype, not clinical safety validation.",
        ],
    }
    metrics_path.write_text(
        json.dumps(report, indent=2) + "\n",
        encoding="utf-8",
    )

    print_event_metrics(
        "Before fine-tuning: validation event streams",
        before_validation,
    )
    if before_adaptation_normal is not None:
        print_event_metrics(
            "Before fine-tuning: adaptation normal stream",
            before_adaptation_normal,
        )
    if before_adaptation_falls is not None:
        print_event_metrics(
            "Before fine-tuning: adaptation fall streams",
            before_adaptation_falls,
        )
    print_event_metrics(
        f"Before fine-tuning: {evaluation_name} event streams",
        before_test,
    )
    print_event_metrics(
        "After fine-tuning: validation event streams",
        best_validation,
    )
    if best_adaptation_normal is not None:
        print_event_metrics(
            "After fine-tuning: adaptation normal stream",
            best_adaptation_normal,
        )
    if best_adaptation_falls is not None:
        print_event_metrics(
            "After fine-tuning: adaptation fall streams",
            best_adaptation_falls,
        )
    print_event_metrics(
        f"After fine-tuning: {evaluation_name} event streams",
        final_test,
    )
    print("\nAfter fine-tuning: public held-out windows at 0.5")
    print(f"  accuracy={public_test_metrics['accuracy']:.4f}")
    print(f"  fall_recall={public_test_metrics['fall_recall']:.4f}")
    print(f"  fall_f1={public_test_metrics['fall_f1']:.4f}")
    print(
        f"\n{evaluation_name} fall events detected: "
        f"{int(final_test['detected_fall_events'])}/"
        f"{int(final_test['actual_fall_events'])}"
    )
    print(f"Internal gate passed: {internal_gate_passed}")
    print(f"Best epoch: {best_epoch}")
    print(f"Saved model: {model_path}")
    print(f"Saved metrics: {metrics_path}")


if __name__ == "__main__":
    main()
