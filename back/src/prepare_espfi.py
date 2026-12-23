#!/usr/bin/env python3
from pathlib import Path

import numpy as np
from scipy.io import loadmat


PROJECT_ROOT = Path(__file__).resolve().parents[1]

SOURCE_ROOT = (
    PROJECT_ROOT.parent
    / "external/ESP-Fi-HAR/Model Code/Data"
)

OUTPUT_ROOT = (
    PROJECT_ROOT
    / "data/processed/public/espfi"
)

SOURCE_RATE = 100
TARGET_RATE = 10
WINDOW_SECONDS = 2.0
STRIDE_SECONDS = 0.5


def load_amplitude(path: Path) -> np.ndarray:
    """ESP-Fi의 MAT 파일에서 950×52 진폭을 읽는다."""
    values = np.asarray(
        loadmat(path)["CSIamp"],
        dtype=np.float32,
    )

    if values.shape == (52, 950):
        values = values.T

    if values.shape != (950, 52):
        raise ValueError(
            f"Unexpected CSIamp shape {values.shape}: {path}"
        )

    return values


def downsample(values: np.ndarray) -> np.ndarray:
    """100Hz 데이터를 10개씩 평균 내서 10Hz로 바꾼다."""
    factor = SOURCE_RATE // TARGET_RATE
    usable = (len(values) // factor) * factor

    return (
        values[:usable]
        .reshape(-1, factor, 52)
        .mean(axis=1)
    )


def robust_normalize(window: np.ndarray) -> np.ndarray:
    """장소와 장비 차이를 줄이고 극단값을 제한한다."""
    center = np.median(
        window,
        axis=0,
        keepdims=True,
    )

    mad = np.median(
        np.abs(window - center),
        axis=0,
        keepdims=True,
    )

    # 움직임이 거의 없는 부반송파에서 값이 폭증하지 않도록 보호
    scale = np.maximum(1.4826 * mad, 1.0)

    normalized = (window - center) / scale

    # 비정상적인 순간 잡음 제한
    normalized = np.clip(
        normalized,
        -10.0,
        10.0,
    )

    return normalized.astype(np.float32)

    mad = np.median(
        np.abs(window - center),
        axis=0,
        keepdims=True,
    )

    scale = np.maximum(1.4826 * mad, 1e-3)

    return ((window - center) / scale).astype(
        np.float32
    )


def make_windows(
    values: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """10Hz 데이터를 2초 구간으로 자른다."""
    window_size = int(
        TARGET_RATE * WINDOW_SECONDS
    )
    stride_size = int(
        TARGET_RATE * STRIDE_SECONDS
    )

    starts = np.arange(
        0,
        len(values) - window_size + 1,
        stride_size,
    )

    windows = np.stack(
        [
            robust_normalize(
                values[start : start + window_size]
            )
            for start in starts
        ]
    )

    start_seconds = (
        starts.astype(np.float32) / TARGET_RATE
    )

    return windows, start_seconds


def convert_split(split: str) -> None:
    all_windows = []
    all_labels = []
    all_activities = []
    all_sources = []
    all_starts = []

    split_root = SOURCE_ROOT / split

    activity_dirs = sorted(
        path
        for path in split_root.iterdir()
        if path.is_dir()
    )

    for activity_dir in activity_dirs:
        activity = activity_dir.name

        # fall=1, 나머지 행동=0
        label = 1 if activity == "fall" else 0

        for mat_path in sorted(
            activity_dir.glob("*.mat")
        ):
            amplitude = load_amplitude(mat_path)
            amplitude_10hz = downsample(amplitude)

            windows, starts = make_windows(
                amplitude_10hz
            )

            count = len(windows)

            all_windows.append(windows)
            all_labels.extend([label] * count)
            all_activities.extend(
                [activity] * count
            )
            all_sources.extend(
                [
                    str(
                        mat_path.relative_to(
                            SOURCE_ROOT
                        )
                    )
                ]
                * count
            )
            all_starts.extend(starts.tolist())

    windows = np.concatenate(
        all_windows
    ).astype(np.float32)

    labels = np.asarray(
        all_labels,
        dtype=np.int64,
    )

    OUTPUT_ROOT.mkdir(
        parents=True,
        exist_ok=True,
    )

    output_path = (
        OUTPUT_ROOT
        / f"{split}__fall_nonfall_10hz_2s.npz"
    )

    np.savez_compressed(
        output_path,
        windows=windows,
        labels=labels,
        label_names=np.asarray(
            ["non_fall", "fall"]
        ),
        activities=np.asarray(all_activities),
        source_files=np.asarray(all_sources),
        window_start_seconds=np.asarray(
            all_starts,
            dtype=np.float32,
        ),
        source_sample_rate=np.int64(
            SOURCE_RATE
        ),
        sample_rate=np.int64(TARGET_RATE),
        window_seconds=np.float64(
            WINDOW_SECONDS
        ),
        stride_seconds=np.float64(
            STRIDE_SECONDS
        ),
        normalization=np.asarray(
            "per_window_per_subcarrier_median_mad_floor1_clip10"
        ),
    )

    fall_count = int(labels.sum())
    non_fall_count = int(
        (labels == 0).sum()
    )

    print(f"{split}: {windows.shape}")
    print(
        f"  fall={fall_count}, "
        f"non_fall={non_fall_count}"
    )
    print(f"  saved: {output_path}")


def main() -> None:
    if not SOURCE_ROOT.exists():
        raise FileNotFoundError(
            f"ESP-Fi data not found: {SOURCE_ROOT}"
        )

    convert_split("train_amp")
    convert_split("test_amp")


if __name__ == "__main__":
    main()
