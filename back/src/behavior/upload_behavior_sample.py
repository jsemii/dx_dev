#!/usr/bin/env python3
"""Validate and upload only the 15-day behavior demo CSV to PostgreSQL.

The upload replaces rows for the demo home in public.behavior_data_sample.
It never touches the appliance table. No password is stored in this file.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime
import os
from pathlib import Path
import shutil
import subprocess


PROJECT_ROOT = Path(__file__).resolve().parents[2]
CSV_PATH = (
    PROJECT_ROOT
    / "data/processed/public/behavior_sample/behavior_data_sample_15days.csv"
)
HOME_ID = "demo_solo_house009"
EXPECTED_ROWS = 577
COLUMNS = ("home_id", "location", "event_time", "behavior", "source_status")
SOURCES = ("CASAS-Aruba:", "ESP-Fi-HAR:", "collected-ESP:")


def validate() -> int:
    seen: set[tuple[str, str, str, str]] = set()
    count = 0
    with CSV_PATH.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != COLUMNS:
            raise ValueError("Behavior CSV must have the expected five columns")
        for number, row in enumerate(reader, 2):
            if None in row or any(not row.get(column) for column in COLUMNS):
                raise ValueError(f"Missing/extra CSV value on line {number}")
            if row["home_id"] != HOME_ID:
                raise ValueError(f"Unexpected home_id on line {number}")
            moment = datetime.fromisoformat(row["event_time"])
            if not ("2023-09-23" <= moment.date().isoformat() <= "2023-10-07"):
                raise ValueError(f"Timestamp outside demo dates on line {number}")
            if not row["source_status"].startswith(SOURCES):
                raise ValueError(f"Unknown source on line {number}")
            if "location=virtual" not in row["source_status"]:
                raise ValueError(f"Missing virtual-location disclosure on line {number}")
            key = (
                row["home_id"], row["event_time"],
                row["behavior"], row["source_status"],
            )
            if key in seen:
                raise ValueError(f"Duplicate event on line {number}")
            seen.add(key)
            count += 1
    if count != EXPECTED_ROWS:
        raise ValueError(f"Expected {EXPECTED_ROWS} rows; found {count}")
    return count


def upload() -> None:
    psql = shutil.which("psql") or "/opt/homebrew/opt/libpq/bin/psql"
    if not Path(psql).is_file():
        raise FileNotFoundError(f"psql not found: {psql}")
    csv_name = str(CSV_PATH.resolve())
    if any(character in csv_name for character in ("'", "\\", "\n", "\r")):
        raise ValueError("Unsupported CSV path for psql \\copy")

    sql = f"""BEGIN;
CREATE TABLE IF NOT EXISTS public.behavior_data_sample (
    home_id text NOT NULL,
    location text NOT NULL,
    event_time timestamp without time zone NOT NULL,
    behavior text NOT NULL,
    source_status text NOT NULL,
    PRIMARY KEY (home_id, event_time, behavior, source_status)
);
DELETE FROM public.behavior_data_sample WHERE home_id = '{HOME_ID}';
\\copy public.behavior_data_sample ({', '.join(COLUMNS)}) FROM '{csv_name}' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')
COMMIT;
SELECT count(*) AS behavior_rows_for_home
FROM public.behavior_data_sample WHERE home_id = '{HOME_ID}';
"""
    environment = os.environ.copy()
    environment["PGSSLMODE"] = "require"
    environment["PGCONNECT_TIMEOUT"] = "5"
    command = [
        psql, "-X", "-v", "ON_ERROR_STOP=1",
        "-h", "project-db-campus.smhrd.com", "-p", "3310",
        "-U", "campus_lgdx_1", "-d", "campus_lgdx_1",
    ]
    subprocess.run(command, input=sql, text=True, env=environment, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upload", action="store_true", help="Replace demo-home behavior rows")
    args = parser.parse_args()
    count = validate()
    print(f"Validated behavior sample: {count} rows, home={HOME_ID}")
    if args.upload:
        upload()
        print("Behavior upload complete; confirm the displayed count is 577")
    else:
        print("No database changes; add --upload to upload this sample")


if __name__ == "__main__":
    main()
