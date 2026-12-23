#!/usr/bin/env python3
"""Build 15-day daily metrics from the appliance and behavior demo CSVs.

No database writes. These sources form a virtual household timeline, not one
person's observed real-world appliance and motion history. A missing behavior
event must never be interpreted as proof that an activity did not occur.
"""

from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
APPLIANCE_CSV = (
    ROOT.parent
    / "report_data/appliance_data/sample/sample_fridge_tv_purifier_15days.csv"
)
BEHAVIOR_CSV = ROOT / "data/processed/public/behavior_sample/behavior_data_sample_15days.csv"
OUTPUT_CSV = ROOT / "data/processed/public/daily_metrics_sample/daily_metrics_sample_15days.csv"

APPLIANCE_FIELDS = (
    "home_id", "appliance", "action", "event_time", "episode_id", "phase",
    "data_status", "evidence", "source_file", "source_anchor",
    "scenario_note", "volume_ml",
)
BEHAVIOR_FIELDS = ("home_id", "location", "event_time", "behavior", "source_status")
FIELDS = (
    "home_id", "date", "subject_type", "subject", "metric_code", "value",
    "unit", "baseline_value", "delta_value", "baseline_days", "data_status",
    "evidence",
)
PAIRS = {
    "냉장고": ("문 열림", "문 닫힘"),
    "TV": ("켜짐", "꺼짐"),
    "정수기": ("출수 시작", "출수 종료"),
}
METRICS = (
    ("가전", "냉장고", "door_open_count", "회", "synthetic_scenario"),
    ("가전", "정수기", "dispensed_volume_l", "L", "synthetic_scenario"),
    ("가전", "TV", "tv_on_minutes", "분", "source_based_inference"),
    ("행동", "걷기", "walking_observation_count", "회", "replayed_virtual_timeline"),
    ("행동", "아침 식사", "breakfast_start_minute", "자정 후 분", "date_shifted_virtual_timeline"),
)
BASELINE_WINDOW_DAYS = 14
MIN_BASELINE_DAYS = 7
PRECISION = Decimal("0.001")


def read_csv(path: Path, expected: tuple[str, ...]) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != expected:
            raise ValueError(f"Unexpected CSV columns: {path}")
        rows = list(reader)
    if not rows:
        raise ValueError(f"Empty CSV: {path}")
    for number, row in enumerate(rows, 2):
        if None in row or any(row[field] is None for field in expected):
            raise ValueError(f"Malformed CSV row: {path}:{number}")
        if not row["home_id"] or not row["event_time"]:
            raise ValueError(f"Missing home/time: {path}:{number}")
        datetime.fromisoformat(row["event_time"])
    return rows


def appliance_episodes(rows: list[dict[str, str]]) -> dict[str, list[dict[str, str]]]:
    episodes: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        if row["appliance"] not in PAIRS or not row["episode_id"]:
            raise ValueError(f"Unknown appliance or missing episode_id: {row}")
        episodes[row["episode_id"]].append(row)
    for episode_id, pair in episodes.items():
        pair.sort(key=lambda row: row["event_time"])
        if (len(pair) != 2 or pair[0]["appliance"] != pair[1]["appliance"]
                or pair[0]["home_id"] != pair[1]["home_id"]
                or tuple(row["action"] for row in pair) != PAIRS[pair[0]["appliance"]]
                or pair[0]["event_time"] >= pair[1]["event_time"]
                or pair[0]["event_time"][:10] != pair[1]["event_time"][:10]):
            raise ValueError(f"Invalid or cross-midnight appliance episode: {episode_id}")
        if pair[0]["appliance"] == "정수기":
            if pair[0]["volume_ml"] or not pair[1]["volume_ml"]:
                raise ValueError(f"Invalid purifier volume placement: {episode_id}")
            try:
                volume = Decimal(pair[1]["volume_ml"])
            except ArithmeticError as exc:
                raise ValueError(f"Invalid purifier volume: {episode_id}") from exc
            if not volume.is_finite() or volume <= 0:
                raise ValueError(f"Invalid purifier volume: {episode_id}")
    return episodes


def number(value: Decimal | None) -> str:
    if value is None:
        return ""
    rounded = value.quantize(PRECISION, rounding=ROUND_HALF_UP)
    return format(rounded, "f").rstrip("0").rstrip(".") if "." in format(rounded, "f") else format(rounded, "f")


def daily_values(
    dates: list[date],
    episodes: dict[str, list[dict[str, str]]],
    behavior_rows: list[dict[str, str]],
) -> dict[tuple[date, str], tuple[Decimal | None, str]]:
    by_appliance: dict[tuple[date, str], list[tuple[str, list[dict[str, str]]]]] = defaultdict(list)
    for episode_id, pair in episodes.items():
        day = datetime.fromisoformat(pair[0]["event_time"]).date()
        by_appliance[day, pair[0]["appliance"]].append((episode_id, pair))

    by_behavior: dict[tuple[date, str], list[dict[str, str]]] = defaultdict(list)
    for row in behavior_rows:
        day = datetime.fromisoformat(row["event_time"]).date()
        by_behavior[day, row["behavior"]].append(row)

    values: dict[tuple[date, str], tuple[Decimal | None, str]] = {}
    for day in dates:
        fridge = by_appliance[day, "냉장고"]
        fridge_refs = [
            f"{episode_id}@{pair[0]['source_anchor']}" for episode_id, pair in fridge
        ]
        values[day, "door_open_count"] = (
            Decimal(len(fridge)),
            f"가전 CSV: 문 열림 {len(fridge)}행/episode_id={fridge_refs}; "
            "AI-Hub 전력시각 기반 합성 문 상태(실측 도어 센서 아님)",
        )

        purifier = by_appliance[day, "정수기"]
        volumes = [(episode_id, Decimal(pair[1]["volume_ml"])) for episode_id, pair in purifier]
        ml = sum((amount for _, amount in volumes), Decimal(0))
        values[day, "dispensed_volume_l"] = (
            ml / 1000,
            f"가전 CSV: 출수 종료 {len(volumes)}행/episode_id+volume_ml={volumes}; "
            f"sum(volume_ml)={number(ml)}mL/1000; 합성 출수량(마신 양 아님)",
        )

        tv = by_appliance[day, "TV"]
        intervals = [
            (episode_id, pair[0]["event_time"], pair[1]["event_time"],
             Decimal(str((datetime.fromisoformat(pair[1]["event_time"]) -
                          datetime.fromisoformat(pair[0]["event_time"])).total_seconds())) / 60)
            for episode_id, pair in tv
        ]
        minutes = sum((length for _, _, _, length in intervals), Decimal(0))
        values[day, "tv_on_minutes"] = (
            minutes,
            f"가전 CSV: TV 켜짐-꺼짐 {len(intervals)}쌍 "
            f"[episode_id,시작,종료,분]={[(i, s, e, number(m)) for i, s, e, m in intervals]}; "
            "sum(종료-시작)/60초; 전력 활성 추정(실제 시청 여부 아님)",
        )

        walking = by_behavior[day, "걷기"]
        walk_refs = [f"{row['event_time']}|{row['source_status']}" for row in walking]
        values[day, "walking_observation_count"] = (
            Decimal(len(walking)),
            f"행동 CSV: behavior=걷기 {len(walking)}행/사건=[{'; '.join(walk_refs)}]; "
            "재배치된 시각·가상 위치(관측 횟수이지 실제 걷기 총횟수 아님)",
        )

        # Morning is an explicit demo definition; do not infer a missed meal.
        eating = sorted(
            (row for row in by_behavior[day, "식사"]
             if time(5) <= datetime.fromisoformat(row["event_time"]).time() < time(11)),
            key=lambda row: row["event_time"],
        )
        if eating:
            first = eating[0]
            moment = datetime.fromisoformat(first["event_time"])
            values[day, "breakfast_start_minute"] = (
                Decimal(moment.hour * 60 + moment.minute),
                f"행동 CSV: 05:00~10:59 '식사' 중 첫 사건 "
                f"{first['event_time']}|{first['source_status']}; "
                "자정 후 분=시*60+분(초 버림); 아침 식사로 가정한 데모 기준",
            )
        else:
            values[day, "breakfast_start_minute"] = (
                None,
                "행동 CSV: 05:00~10:59 '식사' 사건 미관측; 식사하지 않았다는 뜻 아님",
            )
    return values


def build_rows(
    appliance_rows: list[dict[str, str]],
    behavior_rows: list[dict[str, str]],
) -> list[dict[str, str]]:
    appliance_homes = {row["home_id"] for row in appliance_rows}
    behavior_homes = {row["home_id"] for row in behavior_rows}
    if len(appliance_homes) != 1 or appliance_homes != behavior_homes:
        raise ValueError("Expected the same single virtual home in both CSVs")
    home_id = next(iter(appliance_homes))
    appliance_dates = {datetime.fromisoformat(row["event_time"]).date() for row in appliance_rows}
    behavior_dates = {datetime.fromisoformat(row["event_time"]).date() for row in behavior_rows}
    if appliance_dates != behavior_dates or len(appliance_dates) != 15:
        raise ValueError("Expected the same 15 dates in both sample CSVs")
    dates = sorted(appliance_dates)
    if dates != [dates[0] + timedelta(days=offset) for offset in range(15)]:
        raise ValueError("Demo dates must be consecutive")

    episodes = appliance_episodes(appliance_rows)
    daily = daily_values(dates, episodes, behavior_rows)
    rows: list[dict[str, str]] = []
    for index, day in enumerate(dates):
        for subject_type, subject, code, unit, status in METRICS:
            value, evidence = daily[day, code]
            prior_dates = dates[max(0, index - BASELINE_WINDOW_DAYS):index]
            observed_prior = [
                (prior_day, daily[prior_day, code][0]) for prior_day in prior_dates
                if daily[prior_day, code][0] is not None
            ]
            baseline_days = len(observed_prior)
            baseline = (
                (sum((prior_value for _, prior_value in observed_prior), Decimal(0))
                 / baseline_days).quantize(PRECISION, rounding=ROUND_HALF_UP)
                if baseline_days >= MIN_BASELINE_DAYS else None
            )
            displayed_value = (value.quantize(PRECISION, rounding=ROUND_HALF_UP)
                               if value is not None else None)
            delta = displayed_value - baseline if displayed_value is not None and baseline is not None else None
            prior_labels = [prior_day.isoformat() for prior_day, _ in observed_prior]
            evidence += (
                f"; 평소=당일 제외 직전 {BASELINE_WINDOW_DAYS}일 중 유효 {baseline_days}일 "
                f"{prior_labels}의 일평균"
            )
            if baseline is None:
                evidence += f"(최소 {MIN_BASELINE_DAYS}일 미충족, 비교값 공란)"
            else:
                evidence += f"={number(baseline)}{unit}; 차이=당일-평소"
            rows.append({
                "home_id": home_id, "date": day.isoformat(),
                "subject_type": subject_type, "subject": subject, "metric_code": code,
                "value": number(displayed_value), "unit": unit,
                "baseline_value": number(baseline), "delta_value": number(delta),
                "baseline_days": str(baseline_days),
                "data_status": "not_observed_in_sample" if value is None else status,
                "evidence": evidence,
            })
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--appliance-csv", type=Path, default=APPLIANCE_CSV)
    parser.add_argument("--behavior-csv", type=Path, default=BEHAVIOR_CSV)
    parser.add_argument("--output", type=Path, default=OUTPUT_CSV)
    parser.add_argument("--dry-run", action="store_true", help="Validate and calculate without writing CSV")
    args = parser.parse_args()

    appliance = read_csv(args.appliance_csv, APPLIANCE_FIELDS)
    behavior = read_csv(args.behavior_csv, BEHAVIOR_FIELDS)
    rows = build_rows(appliance, behavior)
    print(f"Validated {len(appliance)} appliance + {len(behavior)} behavior events")
    print(f"Calculated {len(rows)} daily metrics across 15 days for {rows[0]['home_id']}")
    print(f"Report day: {rows[-1]['date']}; baseline: previous up to 14 calendar days (minimum 7 observed days)")
    if args.dry_run:
        print("Dry run: no file or database changes")
        return
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {args.output}; no database changes")


if __name__ == "__main__":
    main()
