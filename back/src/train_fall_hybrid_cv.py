#!/usr/bin/env python3
"""Train model C with 80% local replay and source-grouped cross-validation."""

from copy import deepcopy
from pathlib import Path
import json
import sys

import numpy as np
import torch
from torch import nn
from torch.utils.data import DataLoader, TensorDataset


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from finetune_fall_local import (  # noqa: E402
    FallCNN,
    LOCAL_FALLS,
    LOCAL_PERSON1,
    MODEL_B_FALLS,
    MODEL_C_ADAPTATION_FALLS,
    MODEL_C_ADAPTATION_NORMAL,
    PUBLIC_MODEL,
    PUBLIC_TRAIN,
    TEST_MIXED_NORMAL,
    TRAIN_MIXED_NORMAL,
    augment,
    choose_device,
    combine_streams,
    evaluate_event_detector,
    predict_probabilities,
    select_event_threshold,
    stream_from_npz,
)


LOCAL_ROOT = PROJECT_ROOT / "data/processed/site-01/local_fall"
ALL_FALL_STREAMS = LOCAL_ROOT / "all_local_fall_streams.npz"
OUTPUT_MODEL = PROJECT_ROOT / "models/fall/two_board_fall_model_c_hybrid_cv.pt"
OUTPUT_METRICS = (
    PROJECT_ROOT / "models/fall/two_board_fall_model_c_hybrid_cv_metrics.json"
)

SEED = 42
FOLDS = 5
EPOCHS = 8
BATCH_SIZE = 128
LEARNING_RATE = 3e-4
LOCAL_POOL_FRACTION = 0.80
PUBLIC_POOL_FRACTION = 0.20
FALL_AUGMENT_REPEATS = 15
NORMAL_AUGMENT_REPEATS = 2


def filter_stream(
    stream: dict[str, np.ndarray],
    sources: set[str],
) -> dict[str, np.ndarray]:
    mask = np.isin(stream["source_files"], np.asarray(sorted(sources)))
    return {key: value[mask] for key, value in stream.items()}


def combine_window_sets(
    *datasets: np.lib.npyio.NpzFile,
) -> tuple[np.ndarray, np.ndarray]:
    return (
        np.concatenate(
            [dataset["windows"].astype(np.float32) for dataset in datasets]
        ),
        np.concatenate(
            [dataset["source_files"].astype(str) for dataset in datasets]
        ),
    )


def make_source_folds(
    stream: dict[str, np.ndarray],
    fold_count: int,
    seed: int,
) -> list[set[str]]:
    """Keep complete CSV sessions together and roughly balance fold duration."""
    rng = np.random.default_rng(seed)
    sources = np.unique(stream["source_files"])
    shuffled = rng.permutation(sources)
    counts = {
        source: int((stream["source_files"] == source).sum())
        for source in shuffled
    }
    ordered = sorted(shuffled.tolist(), key=lambda item: counts[item], reverse=True)
    folds: list[set[str]] = [set() for _ in range(fold_count)]
    loads = [0] * fold_count
    for source in ordered:
        target = min(range(fold_count), key=lambda index: loads[index])
        folds[target].add(source)
        loads[target] += counts[source]
    return folds


def build_loader(
    windows: np.ndarray,
    labels: np.ndarray,
    seed: int,
) -> DataLoader:
    dataset = TensorDataset(
        torch.from_numpy(windows).float(),
        torch.from_numpy(labels).long(),
    )
    generator = torch.Generator().manual_seed(seed)
    return DataLoader(
        dataset,
        batch_size=BATCH_SIZE,
        shuffle=True,
        generator=generator,
        num_workers=0,
    )


def sample_public_replay(
    windows: np.ndarray,
    labels: np.ndarray,
    target_count: int,
    seed: int,
) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    class_counts = np.bincount(labels, minlength=2)
    class_ratios = class_counts / class_counts.sum()
    requested = np.floor(class_ratios * target_count).astype(int)
    requested[0] += target_count - int(requested.sum())
    indices = []
    for label in (0, 1):
        candidates = np.flatnonzero(labels == label)
        indices.append(
            rng.choice(
                candidates,
                size=int(requested[label]),
                replace=int(requested[label]) > len(candidates),
            )
        )
    selected = rng.permutation(np.concatenate(indices))
    return windows[selected], labels[selected]


def build_training_pool(
    positive_windows: np.ndarray,
    negative_windows: np.ndarray,
    public_windows: np.ndarray,
    public_labels: np.ndarray,
    seed: int,
) -> tuple[np.ndarray, np.ndarray, dict[str, int | float]]:
    augmented_positive = augment(
        positive_windows,
        repeats=FALL_AUGMENT_REPEATS,
        noise_std=0.05,
        seed=seed,
        mask_probability=0.50,
    )
    augmented_negative = augment(
        negative_windows,
        repeats=NORMAL_AUGMENT_REPEATS,
        noise_std=0.03,
        seed=seed + 1,
        mask_probability=0.25,
    )
    local_windows = np.concatenate([augmented_positive, augmented_negative])
    local_labels = np.concatenate(
        [
            np.ones(len(augmented_positive), dtype=np.int64),
            np.zeros(len(augmented_negative), dtype=np.int64),
        ]
    )
    public_count = int(
        round(
            len(local_windows)
            * PUBLIC_POOL_FRACTION
            / LOCAL_POOL_FRACTION
        )
    )
    replay_windows, replay_labels = sample_public_replay(
        public_windows,
        public_labels,
        public_count,
        seed + 2,
    )
    training_windows = np.concatenate([local_windows, replay_windows])
    training_labels = np.concatenate([local_labels, replay_labels])
    stats: dict[str, int | float] = {
        "local_windows": len(local_windows),
        "public_windows": len(replay_windows),
        "total_windows": len(training_windows),
        "actual_local_fraction": len(local_windows) / len(training_windows),
        "fall_windows": int((training_labels == 1).sum()),
        "non_fall_windows": int((training_labels == 0).sum()),
    }
    return training_windows, training_labels, stats


def train_fold(
    fold_index: int,
    train_positive: np.ndarray,
    train_negative: np.ndarray,
    public_windows: np.ndarray,
    public_labels: np.ndarray,
    validation_stream: dict[str, np.ndarray],
    device: torch.device,
) -> tuple[nn.Module, float, dict[str, object], int, dict[str, int | float]]:
    seed = SEED + fold_index * 100
    np.random.seed(seed)
    torch.manual_seed(seed)
    training_windows, training_labels, pool_stats = build_training_pool(
        train_positive,
        train_negative,
        public_windows,
        public_labels,
        seed,
    )
    loader = build_loader(training_windows, training_labels, seed)

    checkpoint = torch.load(PUBLIC_MODEL, map_location="cpu", weights_only=False)
    model = FallCNN()
    model.load_state_dict(checkpoint["model_state_dict"])
    model = model.to(device)
    optimizer = torch.optim.Adam(model.parameters(), lr=LEARNING_RATE)
    loss_function = nn.CrossEntropyLoss()

    best_state = deepcopy(model.state_dict())
    validation_probabilities = predict_probabilities(
        model, validation_stream["windows"], device
    )
    best_threshold, best_metrics = select_event_threshold(
        validation_probabilities, validation_stream
    )
    best_epoch = 0

    for epoch in range(1, EPOCHS + 1):
        model.train()
        for windows, labels in loader:
            optimizer.zero_grad(set_to_none=True)
            logits = model(windows.to(device))
            loss = loss_function(logits, labels.to(device))
            loss.backward()
            optimizer.step()

        probabilities = predict_probabilities(
            model, validation_stream["windows"], device
        )
        threshold, metrics = select_event_threshold(
            probabilities, validation_stream
        )
        candidate = (
            float(metrics["fall_recall"]),
            -int(metrics["false_events"]),
            float(metrics["fall_f1"]),
            float(threshold),
        )
        current = (
            float(best_metrics["fall_recall"]),
            -int(best_metrics["false_events"]),
            float(best_metrics["fall_f1"]),
            float(best_threshold),
        )
        if candidate > current:
            best_state = deepcopy(model.state_dict())
            best_threshold = threshold
            best_metrics = metrics
            best_epoch = epoch

    model.load_state_dict(best_state)
    return model, best_threshold, best_metrics, best_epoch, pool_stats


def train_final_model(
    positive_windows: np.ndarray,
    negative_windows: np.ndarray,
    public_windows: np.ndarray,
    public_labels: np.ndarray,
    epochs: int,
    device: torch.device,
) -> tuple[nn.Module, dict[str, int | float]]:
    np.random.seed(SEED)
    torch.manual_seed(SEED)
    windows, labels, stats = build_training_pool(
        positive_windows,
        negative_windows,
        public_windows,
        public_labels,
        SEED,
    )
    loader = build_loader(windows, labels, SEED)
    checkpoint = torch.load(PUBLIC_MODEL, map_location="cpu", weights_only=False)
    model = FallCNN()
    model.load_state_dict(checkpoint["model_state_dict"])
    model = model.to(device)
    optimizer = torch.optim.Adam(model.parameters(), lr=LEARNING_RATE)
    loss_function = nn.CrossEntropyLoss()
    for _ in range(epochs):
        model.train()
        for batch_windows, batch_labels in loader:
            optimizer.zero_grad(set_to_none=True)
            logits = model(batch_windows.to(device))
            loss = loss_function(logits, batch_labels.to(device))
            loss.backward()
            optimizer.step()
    return model, stats


def main() -> None:
    public = np.load(PUBLIC_TRAIN)
    local_falls = np.load(LOCAL_FALLS)
    person9_falls = np.load(MODEL_B_FALLS)
    adaptation_falls = np.load(MODEL_C_ADAPTATION_FALLS)
    person1_normal = np.load(LOCAL_PERSON1)
    person8_normal = np.load(TRAIN_MIXED_NORMAL)
    person9_normal = np.load(TEST_MIXED_NORMAL)
    adaptation_normal = np.load(MODEL_C_ADAPTATION_NORMAL)
    fall_stream = stream_from_npz(np.load(ALL_FALL_STREAMS))

    positive_windows, positive_sources = combine_window_sets(
        local_falls,
        person9_falls,
        adaptation_falls,
    )
    normal_stream = combine_streams(
        stream_from_npz(person1_normal),
        stream_from_npz(person8_normal),
        stream_from_npz(person9_normal),
        stream_from_npz(adaptation_normal),
    )
    negative_windows = normal_stream["windows"].astype(np.float32)
    negative_sources = normal_stream["source_files"].astype(str)

    positive_folds = make_source_folds(fall_stream, FOLDS, SEED)
    negative_folds = make_source_folds(normal_stream, FOLDS, SEED + 1)
    all_positive_sources = set(np.unique(positive_sources).tolist())
    all_negative_sources = set(np.unique(negative_sources).tolist())
    device = choose_device()

    print(f"Device: {device}")
    print(f"Local fall sessions: {len(all_positive_sources)}")
    print(f"Local normal sessions: {len(all_negative_sources)}")
    print(f"Grouped folds: {FOLDS}")

    fold_reports = []
    oof_probabilities = []
    oof_streams = []
    best_epochs = []
    public_windows = public["windows"].astype(np.float32)
    public_labels = public["labels"].astype(np.int64)

    for fold_index in range(FOLDS):
        validation_positive_sources = positive_folds[fold_index]
        validation_negative_sources = negative_folds[fold_index]
        train_positive_mask = ~np.isin(
            positive_sources,
            np.asarray(sorted(validation_positive_sources)),
        )
        train_negative_mask = ~np.isin(
            negative_sources,
            np.asarray(sorted(validation_negative_sources)),
        )
        validation_stream = combine_streams(
            filter_stream(fall_stream, validation_positive_sources),
            filter_stream(normal_stream, validation_negative_sources),
        )

        model, threshold, metrics, best_epoch, pool_stats = train_fold(
            fold_index,
            positive_windows[train_positive_mask],
            negative_windows[train_negative_mask],
            public_windows,
            public_labels,
            validation_stream,
            device,
        )
        probabilities = predict_probabilities(
            model, validation_stream["windows"], device
        )
        oof_probabilities.append(probabilities)
        oof_streams.append(validation_stream)
        best_epochs.append(best_epoch)
        report = {
            "fold": fold_index + 1,
            "best_epoch": best_epoch + 1,
            "threshold": threshold,
            "validation_fall_sources": sorted(validation_positive_sources),
            "validation_normal_sources": sorted(validation_negative_sources),
            "detected_fall_events": int(metrics["detected_fall_events"]),
            "actual_fall_events": int(metrics["actual_fall_events"]),
            "false_events": int(metrics["false_events"]),
            "fall_recall": float(metrics["fall_recall"]),
            "fall_precision": float(metrics["fall_precision"]),
            "fall_f1": float(metrics["fall_f1"]),
            "pool": pool_stats,
        }
        fold_reports.append(report)
        print(
            f"Fold {fold_index + 1}/{FOLDS}: "
            f"falls={report['detected_fall_events']}/"
            f"{report['actual_fall_events']} "
            f"false_events={report['false_events']} "
            f"epoch={best_epoch + 1} threshold={threshold:.2f}"
        )

    oof_stream = combine_streams(*oof_streams)
    oof_probabilities_array = np.concatenate(oof_probabilities)
    global_threshold, oof_metrics = select_event_threshold(
        oof_probabilities_array,
        oof_stream,
    )

    # ``best_epoch`` is a zero-based loop index.  Convert it to an actual
    # epoch count before using the fold median for the final fit.
    final_epochs = max(
        1,
        int(round(float(np.median(np.asarray(best_epochs) + 1)))),
    )
    final_model, final_pool_stats = train_final_model(
        positive_windows,
        negative_windows,
        public_windows,
        public_labels,
        final_epochs,
        device,
    )

    OUTPUT_MODEL.parent.mkdir(parents=True, exist_ok=True)
    torch.save(
        {
            "model_state_dict": final_model.state_dict(),
            "model_variant": "C_HYBRID_CV",
            "model_name": "FallCNN",
            "input_shape": [20, 52],
            "label_names": ["non_fall", "fall"],
            "sample_rate": 10,
            "window_seconds": 2.0,
            "decision_threshold": global_threshold,
            "training_epochs": final_epochs,
            "local_pool_fraction": LOCAL_POOL_FRACTION,
            "public_pool_fraction": PUBLIC_POOL_FRACTION,
            "grouped_cv_folds": FOLDS,
        },
        OUTPUT_MODEL,
    )
    report = {
        "model_variant": "C_HYBRID_CV",
        "split_rule": "complete source CSV sessions; no source appears in both train and validation within a fold",
        "augmentation_rule": "training folds only",
        "target_local_pool_fraction": LOCAL_POOL_FRACTION,
        "target_public_pool_fraction": PUBLIC_POOL_FRACTION,
        "folds": fold_reports,
        "oof_global_threshold": global_threshold,
        "oof_event_metrics": oof_metrics,
        "final_training_epochs": final_epochs,
        "final_training_pool": final_pool_stats,
        "model_path": str(OUTPUT_MODEL),
        "limitations": [
            "Metrics are source-grouped cross-validation, not an untouched external test.",
            "Most local data were recorded in one fixed layout.",
            "This is a prototype and not clinical safety validation.",
        ],
    }
    OUTPUT_METRICS.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    print("\n===== Grouped out-of-fold result =====")
    print(
        "Fall events: "
        f"{oof_metrics['detected_fall_events']}/"
        f"{oof_metrics['actual_fall_events']}"
    )
    print(f"Fall recall: {oof_metrics['fall_recall']:.4f}")
    print(f"Fall precision: {oof_metrics['fall_precision']:.4f}")
    print(f"Fall F1: {oof_metrics['fall_f1']:.4f}")
    print(f"False events: {oof_metrics['false_events']}")
    print(
        "False events/hour: "
        f"{oof_metrics['false_events_per_hour']:.2f}"
    )
    print(f"Global threshold: {global_threshold:.2f}")
    print(f"Final epochs: {final_epochs}")
    print(f"Saved model: {OUTPUT_MODEL}")
    print(f"Saved metrics: {OUTPUT_METRICS}")


if __name__ == "__main__":
    main()
