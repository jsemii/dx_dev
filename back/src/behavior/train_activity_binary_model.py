#!/usr/bin/env python3
"""Train the validation-selected ACTIVE versus NO_MOVEMENT CSI model."""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import (
    accuracy_score,
    confusion_matrix,
    precision_recall_fscore_support,
)

from behavior.preprocess_behavior_csi import (
    DEFAULT_OUTPUT_ROOT,
    FEATURE_NAMES,
    preprocess_config,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATASET = DEFAULT_OUTPUT_ROOT / "behavior_windows.npz"
DEFAULT_MODEL = PROJECT_ROOT / "models/behavior/home23_activity_binary_v1.joblib"
MODEL_VERSION = "home23_activity_binary_v1"
CLASS_ORDER = ("NO_MOVEMENT", "ACTIVE")
SOURCE_TO_BINARY_CLASS = {
    "no_movement": "NO_MOVEMENT",
    "movement_sit_stand": "ACTIVE",
    "movement_walk": "ACTIVE",
}
THRESHOLDS = np.arange(0.50, 0.91, 0.01)
MODEL_CANDIDATES = (
    {"min_samples_leaf": 1, "max_features": "sqrt"},
    {"min_samples_leaf": 2, "max_features": "sqrt"},
    {"min_samples_leaf": 4, "max_features": "sqrt"},
    {"min_samples_leaf": 2, "max_features": 0.75},
)


def _threshold_predictions(
    probabilities: np.ndarray,
    classes: np.ndarray,
    threshold: float,
) -> tuple[np.ndarray, np.ndarray]:
    best = np.argmax(probabilities, axis=1)
    confidence = probabilities[np.arange(len(probabilities)), best]
    predicted = np.asarray(classes, dtype=object)[best].astype(object)
    predicted[confidence < threshold] = "UNKNOWN"
    return predicted.astype(str), confidence


def _metrics(truth: np.ndarray, predicted: np.ndarray) -> dict[str, Any]:
    precision, recall, f1, support = precision_recall_fscore_support(
        truth,
        predicted,
        labels=list(CLASS_ORDER),
        zero_division=0,
    )
    return {
        "window_accuracy": float(accuracy_score(truth, predicted)),
        "macro_precision": float(np.mean(precision)),
        "macro_recall": float(np.mean(recall)),
        "macro_f1": float(np.mean(f1)),
        "class_metrics": {
            label: {
                "precision": float(precision[index]),
                "recall": float(recall[index]),
                "f1": float(f1[index]),
                "support": int(support[index]),
            }
            for index, label in enumerate(CLASS_ORDER)
        },
        "confusion_matrix": confusion_matrix(
            truth, predicted, labels=list(CLASS_ORDER)
        ).tolist(),
    }


def _choose_threshold(
    truth: np.ndarray,
    probabilities: np.ndarray,
    classes: np.ndarray,
) -> tuple[float, dict[str, Any], list[dict[str, Any]]]:
    candidates: list[dict[str, Any]] = []
    best: tuple[float, float, float] | None = None
    selected_threshold = 0.5
    selected_metrics: dict[str, Any] = {}
    for threshold in THRESHOLDS:
        predicted, _ = _threshold_predictions(probabilities, classes, float(threshold))
        metrics = _metrics(truth, predicted)
        coverage = float(np.mean(predicted != "UNKNOWN"))
        row = {
            "threshold": round(float(threshold), 2),
            "coverage": coverage,
            **{key: metrics[key] for key in ("window_accuracy", "macro_f1")},
        }
        candidates.append(row)
        score = (metrics["macro_f1"], coverage, float(threshold))
        if best is None or score > best:
            best = score
            selected_threshold = round(float(threshold), 2)
            selected_metrics = metrics
    return selected_threshold, selected_metrics, candidates


def _session_results(
    truth: np.ndarray,
    predicted: np.ndarray,
    confidence: np.ndarray,
    session_ids: np.ndarray,
) -> tuple[float, list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    for session_id in sorted(set(session_ids.tolist())):
        mask = session_ids == session_id
        votes = Counter(predicted[mask].tolist())
        top = max(votes.values())
        tied = sorted(label for label, count in votes.items() if count == top)
        if len(tied) == 1:
            majority = tied[0]
        else:
            majority = max(
                tied,
                key=lambda label: float(
                    np.mean(confidence[mask][predicted[mask] == label])
                ),
            )
        expected = str(truth[mask][0])
        rows.append(
            {
                "session_id": session_id,
                "expected": expected,
                "predicted": majority,
                "correct": majority == expected,
                "votes": dict(sorted(votes.items())),
            }
        )
    return float(np.mean([row["correct"] for row in rows])), rows


def _evaluate(
    model: RandomForestClassifier,
    features: np.ndarray,
    labels: np.ndarray,
    sessions: np.ndarray,
    starts: np.ndarray,
    threshold: float,
) -> dict[str, Any]:
    probabilities = model.predict_proba(features)
    predicted, confidence = _threshold_predictions(
        probabilities, model.classes_, threshold
    )
    metrics = _metrics(labels, predicted)
    session_accuracy, session_results = _session_results(
        labels, predicted, confidence, sessions
    )
    metrics.update(
        {
            "coverage": float(np.mean(predicted != "UNKNOWN")),
            "session_accuracy": session_accuracy,
            "session_results": session_results,
            "misclassified_sessions": [
                row for row in session_results if not row["correct"]
            ],
            "misclassified_windows": [
                {
                    "session_id": str(sessions[index]),
                    "window_start_seconds": float(starts[index]),
                    "expected": str(labels[index]),
                    "predicted": str(predicted[index]),
                    "confidence": float(confidence[index]),
                }
                for index in range(len(labels))
                if predicted[index] != labels[index]
            ],
        }
    )
    return metrics


def train_binary_model(dataset_path: Path, model_path: Path) -> dict[str, Any]:
    with np.load(dataset_path, allow_pickle=False) as dataset:
        features = dataset["features"].astype(np.float32)
        source_labels = dataset["source_labels"].astype(str)
        splits = dataset["splits"].astype(str)
        sessions = dataset["session_ids"].astype(str)
        starts = dataset["window_start_seconds"].astype(np.float32)
        feature_names = dataset["feature_names"].astype(str).tolist()
    if feature_names != list(FEATURE_NAMES):
        raise ValueError("binary training must reuse the existing feature schema")
    unknown_labels = sorted(set(source_labels) - set(SOURCE_TO_BINARY_CLASS))
    if unknown_labels:
        raise ValueError(f"unsupported source labels: {unknown_labels}")
    labels = np.asarray(
        [SOURCE_TO_BINARY_CLASS[label] for label in source_labels], dtype=str
    )
    masks = {split: splits == split for split in ("train", "validation", "test")}
    split_sessions = {
        split: set(sessions[mask].tolist()) for split, mask in masks.items()
    }
    if any(
        split_sessions[left] & split_sessions[right]
        for left, right in (
            ("train", "validation"),
            ("train", "test"),
            ("validation", "test"),
        )
    ):
        raise ValueError("session leakage detected")

    validation_candidates: list[dict[str, Any]] = []
    selected: tuple[tuple[float, float, float], RandomForestClassifier, float, dict[str, Any]] | None = None
    for index, parameters in enumerate(MODEL_CANDIDATES):
        model = RandomForestClassifier(
            n_estimators=300,
            class_weight="balanced",
            random_state=230930,
            n_jobs=-1,
            **parameters,
        )
        model.fit(features[masks["train"]], labels[masks["train"]])
        probabilities = model.predict_proba(features[masks["validation"]])
        threshold, threshold_metrics, threshold_search = _choose_threshold(
            labels[masks["validation"]], probabilities, model.classes_
        )
        candidate = {
            "candidate_index": index,
            "parameters": parameters,
            "selected_threshold": threshold,
            "validation": threshold_metrics,
            "threshold_search": threshold_search,
        }
        validation_candidates.append(candidate)
        score = (
            threshold_metrics["macro_f1"],
            threshold_metrics["window_accuracy"],
            -float(index),
        )
        if selected is None or score > selected[0]:
            selected = (score, model, threshold, candidate)

    assert selected is not None
    _, model, threshold, selected_candidate = selected
    validation = _evaluate(
        model,
        features[masks["validation"]],
        labels[masks["validation"]],
        sessions[masks["validation"]],
        starts[masks["validation"]],
        threshold,
    )
    # The test split is evaluated exactly once, after validation selection.
    test = _evaluate(
        model,
        features[masks["test"]],
        labels[masks["test"]],
        sessions[masks["test"]],
        starts[masks["test"]],
        threshold,
    )

    config = preprocess_config()
    model_path.parent.mkdir(parents=True, exist_ok=True)
    artifact = {
        "model_version": MODEL_VERSION,
        "estimator": model,
        "preprocess_config": config,
        "feature_names": list(FEATURE_NAMES),
        "class_order": list(CLASS_ORDER),
        "source_to_model_class": SOURCE_TO_BINARY_CLASS,
        "confidence_threshold": threshold,
        "selected_parameters": selected_candidate["parameters"],
        "training_session_ids": sorted(split_sessions["train"]),
        "validation_session_ids": sorted(split_sessions["validation"]),
        "test_session_ids": sorted(split_sessions["test"]),
    }
    joblib.dump(artifact, model_path, compress=3)

    class_window_counts = {
        split: {
            label: int(np.sum(masks[split] & (labels == label)))
            for label in CLASS_ORDER
        }
        for split in masks
    }
    class_session_counts = {
        split: {
            label: len(
                set(sessions[masks[split] & (labels == label)].tolist())
            )
            for label in CLASS_ORDER
        }
        for split in masks
    }
    metrics = {
        "model_version": MODEL_VERSION,
        "dataset": str(dataset_path),
        "source_to_binary_class": SOURCE_TO_BINARY_CLASS,
        "confidence_threshold": threshold,
        "threshold_selected_on": "validation",
        "selected_candidate_index": selected_candidate["candidate_index"],
        "selected_parameters": selected_candidate["parameters"],
        "validation_candidates": validation_candidates,
        "split_window_counts": {
            split: int(np.sum(mask)) for split, mask in masks.items()
        },
        "split_session_counts": {
            split: len(ids) for split, ids in split_sessions.items()
        },
        "class_window_counts": class_window_counts,
        "class_session_counts": class_session_counts,
        "validation": validation,
        "test": test,
        "targets": {
            "macro_f1_at_least": 0.85,
            "active_recall_at_least": 0.85,
            "no_movement_recall_at_least": 0.90,
        },
    }
    metrics["targets_met"] = bool(
        test["macro_f1"] >= 0.85
        and test["class_metrics"]["ACTIVE"]["recall"] >= 0.85
        and test["class_metrics"]["NO_MOVEMENT"]["recall"] >= 0.90
    )
    model_path.with_suffix(".metrics.json").write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    with model_path.with_suffix(".confusion_matrix.csv").open(
        "w", newline="", encoding="utf-8"
    ) as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(["actual\\predicted", *CLASS_ORDER])
        for label, row in zip(
            CLASS_ORDER, test["confusion_matrix"], strict=True
        ):
            writer.writerow([label, *row])
    return metrics


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    metrics = train_binary_model(args.dataset, args.model)
    print(
        json.dumps(
            {
                "model": str(args.model),
                "confidence_threshold": metrics["confidence_threshold"],
                "selected_parameters": metrics["selected_parameters"],
                "validation_macro_f1": metrics["validation"]["macro_f1"],
                "test_macro_f1": metrics["test"]["macro_f1"],
                "test_session_accuracy": metrics["test"]["session_accuracy"],
                "targets_met": metrics["targets_met"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
