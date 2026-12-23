#!/usr/bin/env python3
"""Build one traceable, synthetic household behavior diary from three sources.

This is a demonstration timeline, NOT a recording of a single person or home.
CASAS activity intervals provide the day structure. Replayed local ESP CSI
sessions and ESP-Fi HAR walk trials are placed beside compatible activities.
No database tables or daily metrics are created by this script.
"""

from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from io import TextIOWrapper
import json
import os
from pathlib import Path
import re
import tempfile
from zipfile import ZipFile


PROJECT_ROOT = Path(__file__).resolve().parents[2]
HOME_ID = "demo_solo_house009"
TARGET_START = date(2023, 9, 23)
SOURCE_START = date(2010, 11, 6)  # Saturday, like TARGET_START.
DAYS = 15
CSV_FIELDS = ("home_id", "location", "event_time", "behavior", "source_status")

# CASAS labels describe daily activities, not CSI-recognized postures.
CASAS_MAP = {
    "Meal_Preparation": ("식사 준비", "주방(가상 배치)"),
    "Eating": ("식사", "주방(가상 배치)"),
    "Wash_Dishes": ("설거지", "주방(가상 배치)"),
    "Relax": ("휴식", "거실(가상 배치)"),
    "Sleeping": ("수면", "침실(가상 배치)"),
    "Bed_to_Toilet": ("침실-화장실 이동", "이동 경로(가상 배치)"),
    "Leave_Home": ("외출", "현관(가상 배치)"),
    "Enter_Home": ("귀가", "현관(가상 배치)"),
    "Housekeeping": ("집안일", "위치 미상"),
    "Work": ("작업", "위치 미상"),
}

LOCAL_LABELS = {
    "walk": ("nomat_walk_01", "걷기"),
    "stand": ("nomat_stand_still_01", "서있음"),
    "sit": ("nomat_sit_still_01", "앉아있음"),
    "lie": ("mat_lie_down_slow_01", "눕기"),
    "transition": ("nomat_sit_stand_01", "자세 전환"),
}


@dataclass(frozen=True)
class Activity:
    label: str
    start: datetime
    end: datetime
    source_line: int


@dataclass(frozen=True)
class Event:
    home_id: str
    location: str
    event_time: datetime
    behavior: str
    source_status: str

    def as_row(self) -> dict[str, str]:
        return {
            "home_id": self.home_id,
            "location": self.location,
            "event_time": self.event_time.strftime("%Y-%m-%d %H:%M:%S"),
            "behavior": self.behavior,
            "source_status": self.source_status,
        }


def read_casas(zip_path: Path) -> list[Activity]:
    """Pair Aruba activity begin/end tags; ignore unlabelled sensor packets."""
    open_by_label: dict[str, list[tuple[datetime, int]]] = defaultdict(list)
    activities: list[Activity] = []
    with ZipFile(zip_path) as archive:
        with archive.open("aruba.txt") as raw:
            for line_number, line in enumerate(TextIOWrapper(raw, encoding="utf-8"), 1):
                parts = line.split()
                if len(parts) < 6 or parts[-1] not in ("begin", "end"):
                    continue
                label = parts[-2]
                if label not in CASAS_MAP:
                    continue
                observed_at = datetime.fromisoformat(f"{parts[0]}T{parts[1]}")
                if parts[-1] == "begin":
                    open_by_label[label].append((observed_at, line_number))
                elif open_by_label[label]:
                    start, begin_line = open_by_label[label].pop(0)
                    if start < observed_at and observed_at - start <= timedelta(hours=16):
                        activities.append(Activity(label, start, observed_at, begin_line))
    return activities


def local_sessions(metadata_dir: Path) -> dict[str, dict[str, str]]:
    requested = {label for label, _ in LOCAL_LABELS.values()}
    sessions: dict[str, dict[str, str]] = {}
    for path in sorted(metadata_dir.glob("*.json")):
        with path.open(encoding="utf-8") as handle:
            info = json.load(handle)
        label = info.get("label")
        if label in requested and info.get("valid_rows", 0) > 0:
            sessions[label] = info
    missing = requested - sessions.keys()
    if missing:
        raise ValueError(f"Missing collected ESP sessions: {sorted(missing)}")
    return sessions


def espfi_walk_trials(espfi_root: Path) -> list[Path]:
    """ESP-Fi filenames encode class 3=walk; trials have no home timestamp."""
    pattern = re.compile(r"\d+-\d+-3-\d+\.csv$")
    trials = sorted(
        path for path in espfi_root.rglob("*.csv")
        if pattern.fullmatch(path.name) and path.stat().st_size > 0
    )
    if len(trials) < DAYS:
        raise ValueError(f"Need at least {DAYS} ESP-Fi walk trials; found {len(trials)}")
    return trials


def shifted(moment: datetime) -> datetime:
    return moment + timedelta(days=(TARGET_START - SOURCE_START).days)


def source_note(
    kind: str, reference: str, original: str, context: str, time_policy: str
) -> str:
    return (
        f"{kind}:{reference};original={original};"
        f"time={time_policy};location=virtual;context={context}"
    )


def build_events(root: Path) -> list[Event]:
    zip_path = root.parent / "external/CASAS-Aruba/new_labeled_data.zip"
    metadata_dir = root / "data/metadata"
    espfi_root = root.parent / "external/ESP-Fi-HAR/extracted/ESP-Fi_dataset"
    for required in (zip_path, metadata_dir, espfi_root):
        if not required.exists():
            raise FileNotFoundError(required)

    source_end = SOURCE_START + timedelta(days=DAYS)
    source_activities = [
        activity for activity in read_casas(zip_path)
        if SOURCE_START <= activity.start.date() < source_end
    ]
    if not source_activities:
        raise ValueError("No CASAS activity episodes in the chosen 15-day span")
    local = local_sessions(metadata_dir)
    espfi = espfi_walk_trials(espfi_root)
    by_day: dict[date, list[Activity]] = defaultdict(list)
    events: list[Event] = []

    for activity in source_activities:
        by_day[activity.start.date()].append(activity)
        behavior, location = CASAS_MAP[activity.label]
        reference = f"aruba.txt:line{activity.source_line}"
        original = f"{activity.start.isoformat()}..{activity.end.isoformat()}"
        events.append(Event(
            HOME_ID, location, shifted(activity.start), behavior,
            source_note("CASAS-Aruba", reference, original,
                        "activity_label", "date_shifted_clock_preserved"),
        ))

    def add_local(moment: datetime, role: str, context: Activity) -> None:
        label, behavior = LOCAL_LABELS[role]
        session = local[label]
        location = CASAS_MAP[context.label][1]
        if role == "walk" and context.label == "Meal_Preparation":
            location = "주방(가상 배치)"
        original = (
            f"{session['capture_started_at']}..{session['capture_ended_at']}"
        )
        reference = f"{session['session_id']}.csv"
        events.append(Event(
            HOME_ID, location, moment, behavior,
            source_note("collected-ESP", reference, original,
                        f"{label}+CASAS_line{context.source_line}", "context_replay"),
        ))

    for offset in range(DAYS):
        source_day = SOURCE_START + timedelta(days=offset)
        activities = sorted(by_day[source_day], key=lambda item: item.start)
        if not activities:
            raise ValueError(f"CASAS gap on source day {source_day}")

        def first(label: str, earliest: time | None = None) -> Activity | None:
            return next((
                item for item in activities
                if item.label == label and (earliest is None or item.start.time() >= earliest)
            ), None)

        meal = first("Meal_Preparation", time(6)) or first("Meal_Preparation")
        if meal:
            add_local(shifted(meal.start) - timedelta(minutes=2), "walk", meal)
            add_local(shifted(meal.start) + timedelta(minutes=1), "stand", meal)

        relax = first("Relax", time(18)) or first("Relax")
        if relax:
            add_local(shifted(relax.start) + timedelta(minutes=1), "sit", relax)
            if relax.end.date() == source_day:
                add_local(shifted(relax.end), "transition", relax)

        sleep = first("Sleeping", time(19))
        if sleep:
            add_local(shifted(sleep.start) - timedelta(seconds=30), "lie", sleep)

        # A separate public CSI walk clip, placed by CASAS movement context.
        movement = first("Leave_Home") or first("Bed_to_Toilet")
        if movement:
            trial = espfi[offset]  # Distinct trial per demo day, never CSI windows as rows.
            relative = trial.relative_to(root.parent / "external/ESP-Fi-HAR")
            events.append(Event(
                HOME_ID, CASAS_MAP[movement.label][1],
                shifted(movement.start) - timedelta(seconds=45), "걷기",
                source_note("ESP-Fi-HAR", str(relative), "no_absolute_timestamp",
                            f"walk_trial+CASAS_line{movement.source_line}", "context_replay"),
            ))

    target_end = TARGET_START + timedelta(days=DAYS)
    events = [
        event for event in events
        if TARGET_START <= event.event_time.date() < target_end
    ]
    events.sort(key=lambda event: (event.event_time, event.behavior, event.source_status))
    if len({(e.event_time, e.behavior, e.source_status) for e in events}) != len(events):
        raise ValueError("Duplicate source-backed behavior events")
    if {e.event_time.date() for e in events} != {
        TARGET_START + timedelta(days=offset) for offset in range(DAYS)
    }:
        raise ValueError("Missing target-day coverage")
    return events


def write_csv(output: Path, events: list[Event], overwrite: bool) -> str:
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="", dir=output.parent,
        prefix=".behavior_sample_", suffix=".csv", delete=False,
    ) as handle:
        temporary = Path(handle.name)
        try:
            writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(event.as_row() for event in events)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    if output.exists():
        if output.read_bytes() == temporary.read_bytes():
            temporary.unlink()
            return "unchanged"
        if not overwrite:
            temporary.unlink()
            raise FileExistsError(f"Existing sample differs; use --overwrite: {output}")
    os.replace(temporary, output)
    return "written"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Inspect counts without writing")
    args = parser.parse_args()
    root = args.project_root.resolve()
    output = args.output or root / (
        "data/processed/public/behavior_sample/behavior_data_sample_15days.csv"
    )
    events = build_events(root)
    by_source: dict[str, int] = defaultdict(int)
    for event in events:
        by_source[event.source_status.split(":", 1)[0]] += 1
    print(f"Demo household: {HOME_ID}")
    print(f"Dates: {TARGET_START} to {TARGET_START + timedelta(days=DAYS - 1)}")
    print(f"Behavior episodes: {len(events)}; by source: {dict(sorted(by_source.items()))}")
    if args.dry_run:
        print("Dry run: no file or database changes")
    else:
        result = write_csv(output, events, args.overwrite)
        print(f"{result}: {output}")
        print("No database tables or daily metrics were created")


if __name__ == "__main__":
    main()
