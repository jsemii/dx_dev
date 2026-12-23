#!/usr/bin/env python3
from copy import deepcopy
from pathlib import Path
import json

import numpy as np
import torch
from torch import nn
from torch.utils.data import DataLoader, TensorDataset


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_ROOT = PROJECT_ROOT / "data/processed/public/espfi"
TRAIN_PATH = DATA_ROOT / "train_amp__fall_nonfall_10hz_2s.npz"
TEST_PATH = DATA_ROOT / "test_amp__fall_nonfall_10hz_2s.npz"
MODEL_DIR = PROJECT_ROOT / "models/fall"

SEED = 42
EPOCHS = 20
BATCH_SIZE = 128
LEARNING_RATE = 1e-3


class FallCNN(nn.Module):
    def __init__(self) -> None:
        super().__init__()
        self.features = nn.Sequential(
            nn.Conv1d(52, 64, kernel_size=3, padding=1),
            nn.BatchNorm1d(64),
            nn.ReLU(),
            nn.MaxPool1d(2),
            nn.Conv1d(64, 128, kernel_size=3, padding=1),
            nn.BatchNorm1d(128),
            nn.ReLU(),
            nn.AdaptiveAvgPool1d(1),
        )
        self.classifier = nn.Sequential(
            nn.Flatten(),
            nn.Dropout(0.3),
            nn.Linear(128, 2),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # 입력: [배치, 시간 20, 부반송파 52]
        # Conv1d 입력: [배치, 부반송파 52, 시간 20]
        x = x.transpose(1, 2)
        return self.classifier(self.features(x))


def select_device() -> torch.device:
    if torch.backends.mps.is_available():
        return torch.device("mps")
    if torch.cuda.is_available():
        return torch.device("cuda")
    return torch.device("cpu")


def split_train_validation(
    source_files: np.ndarray,
    activities: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """같은 원본 측정 파일의 window가 양쪽에 섞이지 않게 분리."""
    rng = np.random.default_rng(SEED)
    validation_sources: list[str] = []

    for activity in np.unique(activities):
        activity_sources = np.unique(
            source_files[activities == activity]
        )
        activity_sources = rng.permutation(activity_sources)
        validation_count = max(
            1,
            int(round(len(activity_sources) * 0.2)),
        )
        validation_sources.extend(
            activity_sources[:validation_count].tolist()
        )

    validation_mask = np.isin(
        source_files,
        np.asarray(validation_sources),
    )
    train_indices = np.flatnonzero(~validation_mask)
    validation_indices = np.flatnonzero(validation_mask)
    return train_indices, validation_indices


def make_loader(
    windows: np.ndarray,
    labels: np.ndarray,
    indices: np.ndarray | None,
    *,
    shuffle: bool,
) -> DataLoader:
    if indices is not None:
        windows = windows[indices]
        labels = labels[indices]

    dataset = TensorDataset(
        torch.from_numpy(windows).float(),
        torch.from_numpy(labels).long(),
    )
    return DataLoader(
        dataset,
        batch_size=BATCH_SIZE,
        shuffle=shuffle,
        num_workers=0,
    )


@torch.no_grad()
def evaluate(
    model: nn.Module,
    loader: DataLoader,
    device: torch.device,
) -> dict[str, float | int]:
    model.eval()
    tp = tn = fp = fn = 0

    for windows, labels in loader:
        windows = windows.to(device)
        labels = labels.to(device)
        predictions = model(windows).argmax(dim=1)

        tp += int(((predictions == 1) & (labels == 1)).sum().item())
        tn += int(((predictions == 0) & (labels == 0)).sum().item())
        fp += int(((predictions == 1) & (labels == 0)).sum().item())
        fn += int(((predictions == 0) & (labels == 1)).sum().item())

    total = tp + tn + fp + fn
    accuracy = (tp + tn) / total if total else 0.0
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = (
        2 * precision * recall / (precision + recall)
        if precision + recall
        else 0.0
    )

    return {
        "accuracy": accuracy,
        "fall_precision": precision,
        "fall_recall": recall,
        "fall_f1": f1,
        "tn": tn,
        "fp": fp,
        "fn": fn,
        "tp": tp,
    }


def main() -> None:
    np.random.seed(SEED)
    torch.manual_seed(SEED)

    train_data = np.load(TRAIN_PATH)
    test_data = np.load(TEST_PATH)

    train_windows = train_data["windows"].astype(np.float32)
    train_labels = train_data["labels"].astype(np.int64)
    source_files = train_data["source_files"]
    activities = train_data["activities"]

    test_windows = test_data["windows"].astype(np.float32)
    test_labels = test_data["labels"].astype(np.int64)

    train_indices, validation_indices = split_train_validation(
        source_files,
        activities,
    )

    train_loader = make_loader(
        train_windows,
        train_labels,
        train_indices,
        shuffle=True,
    )
    validation_loader = make_loader(
        train_windows,
        train_labels,
        validation_indices,
        shuffle=False,
    )
    test_loader = make_loader(
        test_windows,
        test_labels,
        None,
        shuffle=False,
    )

    device = select_device()
    model = FallCNN().to(device)

    split_labels = train_labels[train_indices]
    class_counts = np.bincount(split_labels, minlength=2)
    class_weights = len(split_labels) / (2.0 * class_counts)
    loss_function = nn.CrossEntropyLoss(
        weight=torch.tensor(
            class_weights,
            dtype=torch.float32,
            device=device,
        )
    )
    optimizer = torch.optim.Adam(
        model.parameters(),
        lr=LEARNING_RATE,
    )

    print(f"Device: {device}")
    print(f"Train windows: {len(train_indices)}")
    print(f"Validation windows: {len(validation_indices)}")
    print(f"Final test windows: {len(test_labels)}")
    print(
        "Class weights: "
        f"non_fall={class_weights[0]:.3f}, "
        f"fall={class_weights[1]:.3f}"
    )

    best_epoch = 0
    best_validation_f1 = -1.0
    best_state = None

    for epoch in range(1, EPOCHS + 1):
        model.train()
        running_loss = 0.0
        seen = 0

        for windows, labels in train_loader:
            windows = windows.to(device)
            labels = labels.to(device)

            optimizer.zero_grad(set_to_none=True)
            logits = model(windows)
            loss = loss_function(logits, labels)
            loss.backward()
            optimizer.step()

            batch_size = labels.size(0)
            running_loss += float(loss.item()) * batch_size
            seen += batch_size

        validation = evaluate(
            model,
            validation_loader,
            device,
        )
        train_loss = running_loss / seen

        print(
            f"Epoch {epoch:02d}/{EPOCHS} "
            f"loss={train_loss:.4f} "
            f"val_acc={validation['accuracy']:.4f} "
            f"val_fall_f1={validation['fall_f1']:.4f} "
            f"val_fall_recall={validation['fall_recall']:.4f}"
        )

        if validation["fall_f1"] > best_validation_f1:
            best_epoch = epoch
            best_validation_f1 = float(validation["fall_f1"])
            best_state = deepcopy(model.state_dict())

    if best_state is None:
        raise RuntimeError("No model state was saved.")

    model.load_state_dict(best_state)
    final_test = evaluate(model, test_loader, device)

    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    model_path = MODEL_DIR / "espfi_public_fall_cnn.pt"
    metrics_path = MODEL_DIR / "espfi_public_fall_cnn_metrics.json"

    torch.save(
        {
            "model_state_dict": best_state,
            "model_name": "FallCNN",
            "input_shape": [20, 52],
            "label_names": ["non_fall", "fall"],
            "sample_rate": 10,
            "window_seconds": 2.0,
            "normalization": str(train_data["normalization"]),
            "best_epoch": best_epoch,
        },
        model_path,
    )

    report = {
        "best_epoch": best_epoch,
        "best_validation_fall_f1": best_validation_f1,
        "test": final_test,
        "confusion_matrix": {
            "rows": ["actual_non_fall", "actual_fall"],
            "columns": ["predicted_non_fall", "predicted_fall"],
            "values": [
                [final_test["tn"], final_test["fp"]],
                [final_test["fn"], final_test["tp"]],
            ],
        },
    }
    metrics_path.write_text(
        json.dumps(report, indent=2) + "\n",
        encoding="utf-8",
    )

    print("\n===== Final held-out test =====")
    print(f"Best epoch: {best_epoch}")
    print(f"Accuracy: {final_test['accuracy']:.4f}")
    print(f"Fall precision: {final_test['fall_precision']:.4f}")
    print(f"Fall recall: {final_test['fall_recall']:.4f}")
    print(f"Fall F1: {final_test['fall_f1']:.4f}")
    print(
        "Confusion matrix [[TN, FP], [FN, TP]]: "
        f"[[{final_test['tn']}, {final_test['fp']}], "
        f"[{final_test['fn']}, {final_test['tp']}]]"
    )
    print(f"Saved model: {model_path}")
    print(f"Saved metrics: {metrics_path}")


if __name__ == "__main__":
    main()
