#!/usr/bin/env python3
"""Train and evaluate the session-split home_23 behavior classifier."""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import (
    accuracy_score,
    classification_report,
    confusion_matrix,
    f1_score,
    precision_recall_fscore_support,
)

from behavior.preprocess_behavior_csi import (
    DEFAULT_OUTPUT_ROOT,
    FEATURE_NAMES,
    preprocess_config,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATASET = DEFAULT_OUTPUT_ROOT / "behavior_windows.npz"
DEFAULT_MODEL = PROJECT_ROOT / "models/behavior/home23_behavior_v1.joblib"
MODEL_VERSION = "home23_behavior_v1"
CLASS_ORDER = ("NO_MOVEMENT", "SIT_STAND", "WALKING")
THRESHOLD_CANDIDATES = np.arange(0.34, 0.91, 0.01)


def predictions_with_threshold(
    probabilities: np.ndarray,
    estimator_classes: np.ndarray,
    threshold: float,
) -> tuple[np.ndarray, np.ndarray]:
    indices = np.argmax(probabilities, axis=1)
    confidence = probabilities[np.arange(len(probabilities)), indices]
    predictions = np.asarray(estimator_classes, dtype=object)[indices].astype(object)
    predictions[confidence < threshold] = "UNKNOWN"
    return predictions.astype(str), confidence


def select_confidence_threshold(
    truth: np.ndarray,
    probabilities: np.ndarray,
    estimator_classes: np.ndarray,
) -> tuple[float, list[dict[str, float]]]:
    results: list[dict[str, float]] = []
    best: tuple[float, float, float] | None = None
    best_threshold = float(THRESHOLD_CANDIDATES[0])
    for candidate in THRESHOLD_CANDIDATES:
        predicted, _ = predictions_with_threshold(
            probabilities, estimator_classes, float(candidate)
        )
        macro_f1 = float(
            f1_score(truth, predicted, labels=list(CLASS_ORDER), average="macro", zero_division=0)
        )
        coverage = float(np.mean(predicted != "UNKNOWN"))
        results.append(
            {
                "threshold": round(float(candidate), 2),
                "macro_f1": macro_f1,
                "coverage": coverage,
            }
        )
        score = (macro_f1, coverage, float(candidate))
        if best is None or score > best:
            best = score
            best_threshold = float(candidate)
    return round(best_threshold, 2), results


def _session_majority(
    truth: np.ndarray,
    predicted: np.ndarray,
    confidence: np.ndarray,
    session_ids: np.ndarray,
) -> tuple[float, list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    for session_id in sorted(set(session_ids.tolist())):
        mask = session_ids == session_id
        session_truth = str(truth[mask][0])
        votes = Counter(predicted[mask].tolist())
        top_count = max(votes.values())
        candidates = sorted(label for label, count in votes.items() if count == top_count)
        if len(candidates) == 1:
            majority = candidates[0]
        else:
            majority = max(
                candidates,
                key=lambda label: float(np.mean(confidence[mask][predicted[mask] == label])),
            )
        rows.append(
            {
                "session_id": session_id,
                "expected": session_truth,
                "predicted": majority,
                "correct": majority == session_truth,
                "votes": dict(sorted(votes.items())),
            }
        )
    return float(np.mean([row["correct"] for row in rows])), rows


def _evaluate(
    estimator: RandomForestClassifier,
    features: np.ndarray,
    labels: np.ndarray,
    sessions: np.ndarray,
    starts: np.ndarray,
    threshold: float,
) -> dict[str, Any]:
    probabilities = estimator.predict_proba(features)
    predicted, confidence = predictions_with_threshold(
        probabilities, estimator.classes_, threshold
    )
    precision, recall, f1, support = precision_recall_fscore_support(
        labels,
        predicted,
        labels=list(CLASS_ORDER),
        zero_division=0,
    )
    class_metrics = {
        label: {
            "precision": float(precision[index]),
            "recall": float(recall[index]),
            "f1": float(f1[index]),
            "support": int(support[index]),
        }
        for index, label in enumerate(CLASS_ORDER)
    }
    session_accuracy, session_results = _session_majority(
        labels, predicted, confidence, sessions
    )
    mistakes = [
        {
            "session_id": str(sessions[index]),
            "window_start_seconds": float(starts[index]),
            "expected": str(labels[index]),
            "predicted": str(predicted[index]),
            "confidence": float(confidence[index]),
        }
        for index in range(len(labels))
        if predicted[index] != labels[index]
    ]
    return {
        "window_accuracy": float(accuracy_score(labels, predicted)),
        "macro_precision": float(np.mean(precision)),
        "macro_recall": float(np.mean(recall)),
        "macro_f1": float(np.mean(f1)),
        "coverage": float(np.mean(predicted != "UNKNOWN")),
        "class_metrics": class_metrics,
        "confusion_matrix": confusion_matrix(
            labels, predicted, labels=list(CLASS_ORDER)
        ).tolist(),
        "session_accuracy": session_accuracy,
        "session_results": session_results,
        "misclassified_sessions": [
            row for row in session_results if not row["correct"]
        ],
        "misclassified_windows": mistakes,
        "classification_report": classification_report(
            labels,
            predicted,
            labels=list(CLASS_ORDER),
            output_dict=True,
            zero_division=0,
        ),
    }


def train_and_evaluate(dataset_path: Path, model_path: Path) -> dict[str, Any]:
    with np.load(dataset_path, allow_pickle=False) as dataset:
        features = dataset["features"].astype(np.float32)
        labels = dataset["labels"].astype(str)
        splits = dataset["splits"].astype(str)
        sessions = dataset["session_ids"].astype(str)
        starts = dataset["window_start_seconds"].astype(np.float32)
        feature_names = dataset["feature_names"].astype(str).tolist()
    if feature_names != list(FEATURE_NAMES):
        raise ValueError("dataset feature schema does not match training code")
    if not np.all(np.isfinite(features)):
        raise ValueError("training features contain NaN or Inf")

    masks = {split: splits == split for split in ("train", "validation", "test")}
    split_sessions = {
        split: set(sessions[mask].tolist()) for split, mask in masks.items()
    }
    if any(
        split_sessions[left] & split_sessions[right]
        for left, right in (("train", "validation"), ("train", "test"), ("validation", "test"))
    ):
        raise ValueError("session leakage detected between dataset splits")

    estimator = RandomForestClassifier(
        n_estimators=300,
        class_weight="balanced",
        random_state=230930,
        n_jobs=-1,
    )
    estimator.fit(features[masks["train"]], labels[masks["train"]])

    validation_probabilities = estimator.predict_proba(features[masks["validation"]])
    threshold, threshold_search = select_confidence_threshold(
        labels[masks["validation"]], validation_probabilities, estimator.classes_
    )
    validation = _evaluate(
        estimator,
        features[masks["validation"]],
        labels[masks["validation"]],
        sessions[masks["validation"]],
        starts[masks["validation"]],
        threshold,
    )
    test = _evaluate(
        estimator,
        features[masks["test"]],
        labels[masks["test"]],
        sessions[masks["test"]],
        starts[masks["test"]],
        threshold,
    )

    model_path.parent.mkdir(parents=True, exist_ok=True)
    artifact = {
        "model_version": MODEL_VERSION,
        "estimator": estimator,
        "preprocess_config": preprocess_config(),
        "feature_names": list(FEATURE_NAMES),
        "class_order": list(CLASS_ORDER),
        "source_to_model_class": preprocess_config()["source_to_model_class"],
        "confidence_threshold": threshold,
        "training_session_ids": sorted(split_sessions["train"]),
        "validation_session_ids": sorted(split_sessions["validation"]),
        "test_session_ids": sorted(split_sessions["test"]),
    }
    joblib.dump(artifact, model_path, compress=3)

    metrics = {
        "model_version": MODEL_VERSION,
        "dataset": str(dataset_path),
        "random_state": 230930,
        "parameters": {
            "n_estimators": 300,
            "class_weight": "balanced",
            "n_jobs": -1,
        },
        "confidence_threshold": threshold,
        "threshold_selected_on": "validation",
        "threshold_search": threshold_search,
        "split_window_counts": {
            split: int(np.sum(mask)) for split, mask in masks.items()
        },
        "split_session_counts": {
            split: len(ids) for split, ids in split_sessions.items()
        },
        "validation": validation,
        "test": test,
        "targets": {
            "macro_f1_at_least": 0.85,
            "no_movement_recall_at_least": 0.90,
            "each_class_recall_at_least": 0.80,
        },
    }
    metrics["targets_met"] = bool(
        test["macro_f1"] >= 0.85
        and test["class_metrics"]["NO_MOVEMENT"]["recall"] >= 0.90
        and all(
            test["class_metrics"][label]["recall"] >= 0.80
            for label in CLASS_ORDER
        )
    )
    metrics_path = model_path.with_suffix(".metrics.json")
    metrics_path.write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    matrix_path = model_path.with_suffix(".confusion_matrix.csv")
    with matrix_path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(["actual\\predicted", *CLASS_ORDER])
        for label, row in zip(CLASS_ORDER, test["confusion_matrix"], strict=True):
            writer.writerow([label, *row])
    return metrics


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    metrics = train_and_evaluate(args.dataset, args.model)
    print(
        json.dumps(
            {
                "model": str(args.model),
                "confidence_threshold": metrics["confidence_threshold"],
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
