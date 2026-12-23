#!/usr/bin/env python3
"""Validate the AIHub demo CSV and optionally upload it with psql.

No database password is stored here. psql prompts in the terminal, or reads an
existing PostgreSQL password file. Run without ``--upload`` to validate first.
"""

from __future__ import annotations

import argparse
import csv
from collections import Counter, defaultdict
from datetime import datetime
import os
from pathlib import Path
import re
import shutil
import subprocess


BACK_ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_ROOT = BACK_ROOT.parent
DEFAULT_CSV = (
    REPOSITORY_ROOT
    / "report_data/appliance_data/sample/sample_fridge_tv_purifier_15days.csv"
)
DEFAULT_METRICS_CSV = (
    BACK_ROOT / "data/processed/public/aihub_appliance_sample/sample_daily_metrics_15days.csv"
)
SCHEMA = BACK_ROOT / "db/create_demo_aihub_appliance_events.sql"
FIELDS = (
    "home_id", "appliance", "action", "event_time", "episode_id",
    "phase", "data_status", "evidence", "source_file", "source_anchor",
    "scenario_note", "volume_ml",
)
METRIC_FIELDS = (
    "home_id", "date", "subject_type", "subject", "metric_code",
    "value", "unit", "baseline_value", "delta_value", "baseline_days",
    "data_status", "evidence",
)
PAIRS = {
    "냉장고": ("문 열림", "문 닫힘"),
    "TV": ("켜짐", "꺼짐"),
    "정수기": ("출수 시작", "출수 종료"),
}


def validate_csv(csv_path: Path) -> tuple[int, str, Counter[str], list[dict[str, str]]]:
    if not csv_path.is_file():
        raise ValueError(f"CSV file not found: {csv_path}")
    episodes: dict[str, list[dict[str, str]]] = defaultdict(list)
    homes: set[str] = set()
    counts: Counter[str] = Counter()
    all_rows: list[dict[str, str]] = []
    row_count = 0
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise ValueError("CSV headers do not match the expected 12 columns")
        for line_no, row in enumerate(reader, start=2):
            if None in row or any(row.get(key) is None for key in FIELDS):
                raise ValueError(f"Malformed CSV row at line {line_no}")
            home = row["home_id"]
            if not re.fullmatch(r"[A-Za-z0-9_]+", home):
                raise ValueError(f"Invalid home_id at line {line_no}")
            device = row["appliance"]
            if device not in PAIRS or row["action"] not in PAIRS[device]:
                raise ValueError(f"Unexpected appliance/action at line {line_no}")
            if row["phase"] not in ("baseline", "report_day"):
                raise ValueError(f"Unexpected phase at line {line_no}")
            if row["data_status"] not in ("source_based_inference", "synthetic_scenario"):
                raise ValueError(f"Unexpected data status at line {line_no}")
            if device == "냉장고" and (
                row["data_status"] != "synthetic_scenario" or not row["source_anchor"]
            ):
                raise ValueError(f"Refrigerator door scenario lacks an AIHub anchor at line {line_no}")
            if device == "정수기" and row["data_status"] != "synthetic_scenario":
                raise ValueError(f"Purifier row is not tagged synthetic at line {line_no}")
            if device != "정수기" and row["volume_ml"]:
                raise ValueError(f"Volume belongs only to purifier events at line {line_no}")
            try:
                datetime.fromisoformat(row["event_time"])
                if row["source_anchor"]:
                    datetime.fromisoformat(row["source_anchor"])
            except ValueError as error:
                raise ValueError(f"Invalid event timestamp at line {line_no}") from error
            homes.add(home)
            counts[device] += 1
            episodes[row["episode_id"]].append(row)
            all_rows.append(row)
            row_count += 1

    if not row_count or len(homes) != 1:
        raise ValueError("Expected nonempty CSV data for exactly one demo home")
    for episode_id, pair in episodes.items():
        if len(pair) != 2 or pair[0]["appliance"] != pair[1]["appliance"]:
            raise ValueError(f"Unpaired episode: {episode_id}")
        expected = PAIRS[pair[0]["appliance"]]
        actual = tuple(event["action"] for event in pair)
        if actual != expected or pair[0]["event_time"] >= pair[1]["event_time"]:
            raise ValueError(f"Invalid event order: {episode_id}")
        if pair[0]["appliance"] == "정수기":
            if pair[0]["volume_ml"] or not pair[1]["volume_ml"]:
                raise ValueError(f"Purifier volume must be on its end row: {episode_id}")
            if int(pair[1]["volume_ml"]) <= 0:
                raise ValueError(f"Invalid purifier volume: {episode_id}")
    return row_count, next(iter(homes)), counts, all_rows


def validate_metrics(
    csv_path: Path, home_id: str, events: list[dict[str, str]]
) -> tuple[int, Counter[str]]:
    if not csv_path.is_file():
        raise ValueError(f"Daily metrics CSV not found: {csv_path}")
    definitions = {
        "냉장고": ("door_open_count", "회", "synthetic_scenario"),
        "TV": ("power_active_duration_hours", "시간", "source_based_inference"),
        "정수기": ("dispensed_volume_l", "L", "synthetic_scenario"),
    }
    by_episode: dict[str, list[dict[str, str]]] = defaultdict(list)
    for event in events:
        by_episode[event["episode_id"]].append(event)
    expected: dict[tuple[str, str], float] = defaultdict(float)
    for pair in by_episode.values():
        pair.sort(key=lambda event: event["event_time"])
        device = pair[0]["appliance"]
        day = pair[0]["event_time"][:10]
        if device == "냉장고":
            expected[day, device] += 1
        elif device == "TV":
            start = datetime.fromisoformat(pair[0]["event_time"])
            end = datetime.fromisoformat(pair[1]["event_time"])
            expected[day, device] += (end - start).total_seconds() / 3600
        else:
            expected[day, device] += int(pair[1]["volume_ml"]) / 1000

    seen: set[tuple[str, str]] = set()
    counts: Counter[str] = Counter()
    metric_rows: dict[tuple[str, str], dict[str, str]] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != METRIC_FIELDS:
            raise ValueError("Daily metrics headers do not match the expected 12 columns")
        for line_no, row in enumerate(reader, start=2):
            if None in row or any(row.get(key) is None for key in METRIC_FIELDS):
                raise ValueError(f"Malformed daily metric at line {line_no}")
            day, subject = row["date"], row["subject"]
            datetime.fromisoformat(day)
            if row["home_id"] != home_id or subject not in definitions:
                raise ValueError(f"Unexpected home or subject at line {line_no}")
            metric_code, unit, status = definitions[subject]
            if (row["subject_type"], row["metric_code"], row["unit"], row["data_status"]) != (
                "appliance", metric_code, unit, status
            ):
                raise ValueError(f"Daily metric definition mismatch at line {line_no}")
            key = (day, subject)
            if key in seen:
                raise ValueError(f"Duplicate daily metric at line {line_no}")
            seen.add(key)
            metric_rows[key] = row
            measured = float(row["value"])
            if measured < 0 or abs(measured - expected[key]) > 0.001:
                raise ValueError(f"Daily metric does not match events at line {line_no}")
            baseline_days = int(row["baseline_days"])
            if baseline_days < 0 or (
                baseline_days == 0 and (row["baseline_value"] or row["delta_value"])
            ):
                raise ValueError(f"Invalid baseline at line {line_no}")
            if baseline_days:
                baseline = float(row["baseline_value"])
                delta = float(row["delta_value"])
                if abs((measured - baseline) - delta) > 0.001:
                    raise ValueError(f"Daily metric delta is inconsistent at line {line_no}")
            counts[subject] += 1
    expected_days = {day for day, _ in expected}
    if len(seen) != len(expected_days) * len(definitions) or len(counts) != len(definitions):
        raise ValueError("Missing daily metric rows for a date or appliance")
    for subject in definitions:
        history: list[float] = []
        for day in sorted(expected_days):
            row = metric_rows[day, subject]
            if int(row["baseline_days"]) != len(history):
                raise ValueError(f"Incorrect baseline day count for {subject} on {day}")
            if history and abs(float(row["baseline_value"]) - sum(history) / len(history)) > 0.001:
                raise ValueError(f"Baseline includes the wrong days for {subject} on {day}")
            history.append(float(row["value"]))
    return len(seen), counts


def upload(csv_path: Path, metrics_path: Path, home_id: str, args: argparse.Namespace) -> None:
    psql = args.psql or shutil.which("psql") or "/opt/homebrew/opt/libpq/bin/psql"
    if not Path(psql).is_file():
        raise ValueError(f"psql executable not found: {psql}")
    if not SCHEMA.is_file():
        raise ValueError(f"Schema file not found: {SCHEMA}")
    # psql's \copy reads a local path. Disallow characters that could change
    # the generated meta-command instead of attempting shell/SQL escaping.
    csv_name = str(csv_path.resolve())
    metrics_name = str(metrics_path.resolve())
    for name in (csv_name, metrics_name):
        if any(character in name for character in ("'", "\n", "\r", "\\")):
            raise ValueError("CSV path contains unsupported quote, newline, or backslash")

    columns = ", ".join(FIELDS)
    metric_columns = ", ".join(METRIC_FIELDS)
    update_columns = [name for name in FIELDS if name not in ("home_id", "episode_id", "action")]
    updates = ",\n    ".join(f"{name} = EXCLUDED.{name}" for name in update_columns)
    metric_keys = ("home_id", "date", "subject_type", "subject", "metric_code")
    metric_updates = ",\n    ".join(
        f"{name} = EXCLUDED.{name}" for name in METRIC_FIELDS if name not in metric_keys
    )
    if args.replace_home and home_id != "demo_solo_house009":
        raise ValueError("Replacement is restricted to the known demo_solo_house009 home")
    replace_sql = f"""
SELECT count(*) AS old_event_rows
FROM public.demo_aihub_appliance_events WHERE home_id = '{home_id}';
SELECT count(*) AS old_daily_metric_rows
FROM public.demo_aihub_daily_metrics WHERE home_id = '{home_id}';
DELETE FROM public.demo_aihub_daily_metrics WHERE home_id = '{home_id}';
DELETE FROM public.demo_aihub_appliance_events WHERE home_id = '{home_id}';
""" if args.replace_home else ""
    schema_sql = SCHEMA.read_text(encoding="utf-8")
    sql = f"""BEGIN;
{schema_sql}
{replace_sql}
CREATE TEMP TABLE demo_appliance_import
    (LIKE public.demo_aihub_appliance_events INCLUDING DEFAULTS) ON COMMIT DROP;
\\copy demo_appliance_import ({columns}) FROM '{csv_name}' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
INSERT INTO public.demo_aihub_appliance_events ({columns})
SELECT {columns} FROM demo_appliance_import
ON CONFLICT (home_id, episode_id, action) DO UPDATE SET
    {updates},
    loaded_at = now();
CREATE TEMP TABLE demo_metrics_import
    (LIKE public.demo_aihub_daily_metrics INCLUDING DEFAULTS) ON COMMIT DROP;
\\copy demo_metrics_import ({metric_columns}) FROM '{metrics_name}' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
INSERT INTO public.demo_aihub_daily_metrics ({metric_columns})
SELECT {metric_columns} FROM demo_metrics_import
ON CONFLICT (home_id, date, subject_type, subject, metric_code) DO UPDATE SET
    {metric_updates},
    loaded_at = now();
COMMIT;
SELECT appliance, count(*) AS rows_for_home
FROM public.demo_aihub_appliance_events
WHERE home_id = '{home_id}'
GROUP BY appliance
ORDER BY appliance;
SELECT subject, count(*) AS daily_rows_for_home
FROM public.demo_aihub_daily_metrics
WHERE home_id = '{home_id}'
GROUP BY subject
ORDER BY subject;
"""
    env = os.environ.copy()
    env["PGSSLMODE"] = "require"
    env["PGCONNECT_TIMEOUT"] = "5"
    command = [
        psql, "-X", "-v", "ON_ERROR_STOP=1",
        "-h", args.host, "-p", str(args.port), "-U", args.user,
        "-d", args.database,
    ]
    subprocess.run(command, input=sql, text=True, env=env, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--metrics-csv", type=Path, default=DEFAULT_METRICS_CSV)
    parser.add_argument("--upload", action="store_true", help="Upload after validation")
    parser.add_argument(
        "--replace-home", action="store_true",
        help="With --upload, replace only demo_solo_house009 rows in the two demo tables",
    )
    parser.add_argument("--host", default="project-db-campus.smhrd.com")
    parser.add_argument("--port", type=int, default=3310)
    parser.add_argument("--database", default="campus_lgdx_1")
    parser.add_argument("--user", default="campus_lgdx_1")
    parser.add_argument("--psql", help="Optional full path to psql")
    args = parser.parse_args()
    if args.replace_home and not args.upload:
        parser.error("--replace-home requires --upload")
    count, home, devices, events = validate_csv(args.csv)
    metric_count, metric_subjects = validate_metrics(args.metrics_csv, home, events)
    print(f"Validated: {count} event rows, home={home}, devices={dict(devices)}")
    print(f"Validated: {metric_count} daily metric rows, subjects={dict(metric_subjects)}")
    if args.upload:
        upload(args.csv, args.metrics_csv, home, args)
        print("Upload complete. Compare the SQL result with the validation counts above.")
    else:
        print("No DB changes. Use --upload --replace-home to replace the previous demo sample.")


if __name__ == "__main__":
    main()
