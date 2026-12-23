"""Authenticated local ingest API for debounced door and CSI care events.

This service is intentionally separate from ``appliance_api``.  The dashboard
service remains read-only, while this process is the only local component that
is allowed to mutate the sensor-owned portions of the three JSON/event tables.
"""

from __future__ import annotations

from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import uuid
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


SEOUL = ZoneInfo("Asia/Seoul")
HOME_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
MAX_BODY_BYTES = 32 * 1024
LOGGER = logging.getLogger(__name__)


class IngestError(Exception):
    """Base class for safe ingest failures."""


class DatabaseUnavailable(IngestError):
    """The configured PostgreSQL connection or transaction failed."""


class MissingSource(IngestError):
    """The requested daily row, refrigerator, or source event is absent."""


class StateConflict(IngestError):
    """The care process is not in the state required by the request."""


def _uuid(value: object, field: str) -> str:
    try:
        parsed = uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as error:
        raise ValueError(f"{field} must be a UUID") from error
    return str(parsed)


def _home_id(value: object) -> str:
    if not isinstance(value, str) or not HOME_ID_PATTERN.fullmatch(value):
        raise ValueError("home_id is invalid")
    return value


def _timestamp(value: object, field: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{field} must be an ISO timestamp") from error
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include an offset")
    return parsed.astimezone(SEOUL)


def _local_timestamp(value: datetime) -> str:
    return value.astimezone(SEOUL).replace(tzinfo=None).isoformat(timespec="milliseconds")


def _offset_timestamp(value: datetime) -> str:
    return value.astimezone(SEOUL).isoformat(timespec="milliseconds")


class SensorIngestRepository:
    """Perform narrowly scoped, transactional writes through the project psql."""

    APPEND_DOOR_SQL = r"""
BEGIN;
WITH requested AS (
    SELECT :'home_id'::varchar AS resident_thinq_id,
           :'data_date'::date AS data_date
), target AS (
    SELECT a.resident_thinq_id, a.data_date, item.ordinality - 1 AS appliance_index
    FROM public.appliance_data a
    JOIN requested r USING (resident_thinq_id, data_date)
    CROSS JOIN LATERAL jsonb_array_elements(a.appliances)
        WITH ORDINALITY AS item(appliance, ordinality)
    WHERE item.appliance->>'appliance_type' = 'REFRIGERATOR'
    ORDER BY item.ordinality
    LIMIT 1
), updated_existing AS (
    UPDATE public.appliance_data a
    SET appliances = jsonb_set(
        a.appliances,
        ARRAY[target.appliance_index::text, 'events'],
        COALESCE(a.appliances #> ARRAY[target.appliance_index::text, 'events'], '[]'::jsonb)
        || jsonb_build_array(jsonb_build_object(
            'event_id', :'event_id'::text,
            'event_time', :'event_time'::text,
            'event_type', :'event_type'::text,
            'episode_id', :'episode_id'::text,
            'event_value', NULL,
            'event_unit', NULL
        )),
        false
    )
    FROM target
    WHERE a.resident_thinq_id = target.resident_thinq_id
      AND a.data_date = target.data_date
      AND NOT EXISTS (
          SELECT 1
          FROM jsonb_array_elements(
              COALESCE(a.appliances #> ARRAY[target.appliance_index::text, 'events'], '[]'::jsonb)
          ) AS event
          WHERE event->>'event_id' = :'event_id'
      )
    RETURNING 1
), initialized_refrigerator AS (
    UPDATE public.appliance_data a
    SET appliances = a.appliances || jsonb_build_array(jsonb_build_object(
        'appliance_id', :'home_id' || '_refrigerator',
        'appliance_type', 'REFRIGERATOR',
        'events', jsonb_build_array(jsonb_build_object(
            'event_id', :'event_id'::text,
            'event_time', :'event_time'::text,
            'event_type', :'event_type'::text,
            'episode_id', :'episode_id'::text,
            'event_value', NULL,
            'event_unit', NULL
        ))
    ))
    FROM requested r
    WHERE a.resident_thinq_id = r.resident_thinq_id
      AND a.data_date = r.data_date
      AND NOT EXISTS (
          SELECT 1 FROM jsonb_array_elements(a.appliances) appliance
          WHERE appliance->>'appliance_type' = 'REFRIGERATOR'
      )
    RETURNING 1
), result AS (
    SELECT CASE
        WHEN EXISTS (SELECT 1 FROM updated_existing)
          OR EXISTS (SELECT 1 FROM initialized_refrigerator) THEN 'inserted'
        WHEN NOT EXISTS (
            SELECT 1 FROM public.appliance_data a JOIN requested r USING (resident_thinq_id, data_date)
        ) THEN 'daily_record_missing'
        ELSE 'duplicate'
    END AS status
)
SELECT json_build_object('status', status)::text FROM result;
COMMIT;
"""

    CREATE_GUIDANCE_SQL = r"""
BEGIN;
WITH source_event AS (
    SELECT 1
    FROM public.appliance_data a
    CROSS JOIN LATERAL jsonb_array_elements(a.appliances) appliance
    CROSS JOIN LATERAL jsonb_array_elements(COALESCE(appliance->'events', '[]'::jsonb)) event
    WHERE a.resident_thinq_id = :'home_id'
      AND a.data_date = :'data_date'::date
      AND appliance->>'appliance_type' = 'REFRIGERATOR'
      AND event->>'event_id' = :'trigger_event_id'
      AND event->>'event_type' = '문 열림'
    LIMIT 1
), inserted_care AS (
    INSERT INTO public.care_event (
        care_event_id, resident_thinq_id, care_type, trigger_type,
        trigger_ref_id, guidance_at, care_status, emergency_alerted
    )
    SELECT :'care_event_id'::uuid, :'home_id', 'MEAL', 'APPLIANCE',
           :'trigger_event_id', :'guidance_at'::timestamptz, 'GUIDING', false
    FROM source_event
    ON CONFLICT (care_event_id) DO NOTHING
    RETURNING care_event_id
), valid_care AS (
    SELECT care_event_id FROM inserted_care
    UNION
    SELECT c.care_event_id
    FROM public.care_event c
    WHERE c.care_event_id = :'care_event_id'::uuid
      AND c.resident_thinq_id = :'home_id'
      AND c.trigger_type = 'APPLIANCE'
      AND c.trigger_ref_id = :'trigger_event_id'
      AND c.care_type = 'MEAL'
), inserted_reporting AS (
    INSERT INTO public.reporting_data (
        reporting_id, resident_thinq_id, household_type, data_date, event_time,
        record_type, subject_type, subject, metric_code, value, unit,
        baseline_value, delta_value, baseline_days, data_status, evidence
    )
    SELECT :'reporting_id'::uuid, :'home_id', :'household_type', :'data_date'::date,
           :'guidance_at'::timestamptz, 'event', 'care', '식사',
           'care_guidance_sent_event', 1, 'event', NULL, NULL, NULL,
           'derived_care_event',
           'source=public.care_event;care_event_id=' || :'care_event_id'
             || ';step=1;trigger_event_type=APPLIANCE;trigger_event_id=' || :'trigger_event_id'
    FROM valid_care
    ON CONFLICT (reporting_id) DO NOTHING
    RETURNING reporting_id
)
SELECT json_build_object(
    'status', CASE
        WHEN EXISTS (SELECT 1 FROM inserted_care) THEN 'inserted'
        WHEN EXISTS (SELECT 1 FROM valid_care) THEN 'duplicate'
        ELSE 'source_missing'
    END
)::text;
COMMIT;
"""

    COMPLETE_CARE_SQL = r"""
BEGIN;
WITH care_source AS (
    SELECT c.care_event_id, c.guidance_at,
           trigger_event->>'episode_id' AS episode_id
    FROM public.care_event c
    JOIN public.appliance_data trigger_day
      ON trigger_day.resident_thinq_id = c.resident_thinq_id
    CROSS JOIN LATERAL jsonb_array_elements(trigger_day.appliances) trigger_appliance
    CROSS JOIN LATERAL jsonb_array_elements(
        COALESCE(trigger_appliance->'events', '[]'::jsonb)
    ) trigger_event
    WHERE c.care_event_id = :'care_event_id'::uuid
      AND c.resident_thinq_id = :'home_id'
      AND c.trigger_type = 'APPLIANCE'
      AND c.trigger_ref_id = trigger_event->>'event_id'
      AND trigger_appliance->>'appliance_type' = 'REFRIGERATOR'
      AND trigger_event->>'event_type' = '문 열림'
), response_source AS (
    SELECT care_source.care_event_id, care_source.guidance_at,
           response_event->>'event_id' AS response_event_id,
           (response_event->>'event_time')::timestamp
               AT TIME ZONE 'Asia/Seoul' AS responded_at
    FROM care_source
    JOIN public.appliance_data response_day
      ON response_day.resident_thinq_id = :'home_id'
    CROSS JOIN LATERAL jsonb_array_elements(response_day.appliances) response_appliance
    CROSS JOIN LATERAL jsonb_array_elements(
        COALESCE(response_appliance->'events', '[]'::jsonb)
    ) response_event
    WHERE response_appliance->>'appliance_type' = 'REFRIGERATOR'
      AND response_event->>'event_id' = :'response_event_id'
      AND response_event->>'event_type' = '문 닫힘'
      AND response_event->>'episode_id' = care_source.episode_id
), eligible_care AS (
    SELECT response_source.*
    FROM response_source
    JOIN public.care_event c USING (care_event_id)
    WHERE c.care_status IN ('GUIDING', 'UNANSWERED')
      AND c.responded_at IS NULL
      AND response_source.guidance_at <= response_source.responded_at
), care_update AS (
    UPDATE public.care_event
    SET care_status = 'COMPLETED',
        responded_at = eligible_care.responded_at,
        response_event_type = 'APPLIANCE',
        response_event_id = eligible_care.response_event_id
    FROM eligible_care
    WHERE public.care_event.care_event_id = eligible_care.care_event_id
      AND public.care_event.resident_thinq_id = :'home_id'
    RETURNING public.care_event.care_event_id, public.care_event.responded_at
), valid_completed AS (
    SELECT care_event_id, responded_at FROM care_update
    UNION
    SELECT care_event_id, responded_at
    FROM public.care_event
    WHERE care_event_id = :'care_event_id'::uuid
      AND resident_thinq_id = :'home_id'
      AND care_status = 'COMPLETED'
      AND response_event_type = 'APPLIANCE'
      AND response_event_id = :'response_event_id'
), inserted_reporting AS (
    INSERT INTO public.reporting_data (
        reporting_id, resident_thinq_id, household_type, data_date, event_time,
        record_type, subject_type, subject, metric_code, value, unit,
        baseline_value, delta_value, baseline_days, data_status, evidence
    )
    SELECT :'reporting_id'::uuid, :'home_id', :'household_type',
           (valid_completed.responded_at AT TIME ZONE 'Asia/Seoul')::date,
           valid_completed.responded_at, 'event', 'care', '식사',
           'care_response_confirmed_event', 1, 'event', NULL, NULL, NULL,
           'derived_care_event',
           'source=public.care_event;care_event_id=' || :'care_event_id'
             || ';step=2;response_event_type=APPLIANCE;response_event_id=' || :'response_event_id'
    FROM valid_completed
    ON CONFLICT (reporting_id) DO NOTHING
    RETURNING reporting_id
)
SELECT json_build_object(
    'status', CASE
        WHEN EXISTS (SELECT 1 FROM care_update) THEN 'updated'
        WHEN EXISTS (SELECT 1 FROM valid_completed) THEN 'duplicate'
        ELSE 'state_conflict'
    END
)::text;
COMMIT;
"""

    MARK_UNANSWERED_SQL = r"""
BEGIN;
WITH changed AS (
    UPDATE public.care_event
    SET care_status = 'UNANSWERED'
    WHERE care_event_id = :'care_event_id'::uuid
      AND resident_thinq_id = :'home_id'
      AND care_status = 'GUIDING'
      AND responded_at IS NULL
    RETURNING care_event_id
)
SELECT json_build_object(
    'status', CASE
        WHEN EXISTS (SELECT 1 FROM changed) THEN 'updated'
        WHEN EXISTS (
            SELECT 1 FROM public.care_event
            WHERE care_event_id = :'care_event_id'::uuid
              AND resident_thinq_id = :'home_id'
              AND care_status = 'UNANSWERED'
        ) THEN 'duplicate'
        ELSE 'state_conflict'
    END
)::text;
COMMIT;
"""

    def __init__(self, environ: dict[str, str] | None = None) -> None:
        self.environ = dict(os.environ if environ is None else environ)
        self.psql = self.environ.get("PSQL_BIN") or shutil.which("psql")
        self.household_type = self.environ.get("SENSOR_HOUSEHOLD_TYPE", "one_person")
        if self.household_type not in {"one_person", "two_to_three_person"}:
            raise ValueError("SENSOR_HOUSEHOLD_TYPE is invalid")

    def _query(self, sql: str, params: dict[str, str]) -> dict[str, Any]:
        required = ("PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD")
        if not self.psql or any(not self.environ.get(name) for name in required):
            raise DatabaseUnavailable("Database configuration is incomplete")
        command = [self.psql, "-X", "-w", "-q", "-t", "-A", "-v", "ON_ERROR_STOP=1"]
        for name, value in sorted(params.items()):
            if not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
                raise ValueError("Invalid SQL parameter name")
            command.extend(("-v", f"{name}={value}"))
        environment = self.environ.copy()
        environment["PGOPTIONS"] = "-c statement_timeout=8000"
        environment["PGCONNECT_TIMEOUT"] = "5"
        environment["PGPASSFILE"] = "/tmp/wifi-care-sensor-no-pgpass"
        try:
            result = subprocess.run(
                command,
                env=environment,
                capture_output=True,
                text=True,
                input=sql,
                timeout=15,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as error:
            # stderr can include connection metadata and is never returned/logged.
            raise DatabaseUnavailable("Database transaction failed") from error
        rows = [line for line in result.stdout.splitlines() if line]
        if len(rows) != 1:
            raise DatabaseUnavailable("Database returned an invalid ingest result")
        try:
            document = json.loads(rows[0])
        except json.JSONDecodeError as error:
            raise DatabaseUnavailable("Database returned an invalid ingest result") from error
        if not isinstance(document, dict) or not isinstance(document.get("status"), str):
            raise DatabaseUnavailable("Database returned an invalid ingest result")
        return document

    def append_door_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        home_id = _home_id(payload.get("home_id"))
        event_id = _uuid(payload.get("event_id"), "event_id")
        episode_id = _uuid(payload.get("episode_id"), "episode_id")
        state = payload.get("state")
        if state not in {"OPEN", "CLOSED"}:
            raise ValueError("state must be OPEN or CLOSED")
        occurred_at = _timestamp(payload.get("event_time"), "event_time")
        result = self._query(
            self.APPEND_DOOR_SQL,
            {
                "home_id": home_id,
                "data_date": occurred_at.date().isoformat(),
                "event_id": event_id,
                "episode_id": episode_id,
                "event_time": _local_timestamp(occurred_at),
                "event_type": "문 열림" if state == "OPEN" else "문 닫힘",
            },
        )
        if result["status"] == "daily_record_missing":
            raise MissingSource(result["status"])
        return {**result, "event_id": event_id, "episode_id": episode_id}

    def create_guidance(self, payload: dict[str, Any]) -> dict[str, Any]:
        home_id = _home_id(payload.get("home_id"))
        care_event_id = _uuid(payload.get("care_event_id"), "care_event_id")
        trigger_event_id = _uuid(payload.get("trigger_event_id"), "trigger_event_id")
        guidance_at = _timestamp(payload.get("guidance_at"), "guidance_at")
        reporting_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"care-guidance:{care_event_id}"))
        result = self._query(
            self.CREATE_GUIDANCE_SQL,
            {
                "home_id": home_id,
                "data_date": guidance_at.date().isoformat(),
                "care_event_id": care_event_id,
                "trigger_event_id": trigger_event_id,
                "guidance_at": _offset_timestamp(guidance_at),
                "reporting_id": reporting_id,
                "household_type": self.household_type,
            },
        )
        if result["status"] == "source_missing":
            raise MissingSource("confirmed_open_event_missing")
        return {
            **result,
            "care_event_id": care_event_id,
            "reporting_id": reporting_id,
        }

    def complete_care(self, payload: dict[str, Any]) -> dict[str, Any]:
        home_id = _home_id(payload.get("home_id"))
        care_event_id = _uuid(payload.get("care_event_id"), "care_event_id")
        response_event_id = _uuid(payload.get("response_event_id"), "response_event_id")
        reporting_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"care-response:{care_event_id}"))
        result = self._query(
            self.COMPLETE_CARE_SQL,
            {
                "home_id": home_id,
                "care_event_id": care_event_id,
                "response_event_id": response_event_id,
                "reporting_id": reporting_id,
                "household_type": self.household_type,
            },
        )
        if result["status"] == "state_conflict":
            raise StateConflict("care_event_not_guiding")
        return {
            **result,
            "care_event_id": care_event_id,
            "response_event_id": response_event_id,
            "reporting_id": reporting_id,
        }

    def mark_unanswered(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = self._query(
            self.MARK_UNANSWERED_SQL,
            {
                "home_id": _home_id(payload.get("home_id")),
                "care_event_id": _uuid(payload.get("care_event_id"), "care_event_id"),
            },
        )
        if result["status"] == "state_conflict":
            raise StateConflict("care_event_not_guiding")
        return result


def create_handler(repository: SensorIngestRepository, token: str):
    if len(token) < 32:
        raise ValueError("SENSOR_INGEST_INTERNAL_TOKEN must contain at least 32 characters")
    routes = {
        "/internal/sensor/door-events": repository.append_door_event,
        "/internal/sensor/care/guidance": repository.create_guidance,
        "/internal/sensor/care/completed": repository.complete_care,
        "/internal/sensor/care/unanswered": repository.mark_unanswered,
    }

    class SensorIngestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            LOGGER.info("%s %s", self.command, urlsplit(self.path).path)

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            action = routes.get(path)
            if action is None:
                self._json(404, {"error": {"code": "not_found"}})
                return
            supplied = self.headers.get("X-Internal-Token", "")
            if not hmac.compare_digest(supplied, token):
                self._json(401, {"error": {"code": "unauthorized"}})
                return
            if self.headers.get_content_type() != "application/json":
                self._json(415, {"error": {"code": "unsupported_media_type"}})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length < 1 or length > MAX_BODY_BYTES:
                self._json(413, {"error": {"code": "invalid_body_size"}})
                return
            try:
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("request body must be an object")
                result = action(payload)
            except (ValueError, json.JSONDecodeError):
                self._json(400, {"error": {"code": "invalid_request"}})
                return
            except MissingSource as error:
                self._json(409, {"error": {"code": str(error)}})
                return
            except StateConflict as error:
                self._json(409, {"error": {"code": str(error)}})
                return
            except DatabaseUnavailable:
                self._json(503, {"error": {"code": "database_unavailable"}})
                return
            self._json(200, result)

    return SensorIngestHandler


def main() -> int:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    token = os.getenv("SENSOR_INGEST_INTERNAL_TOKEN", "")
    host = os.getenv("SENSOR_INGEST_HOST", "127.0.0.1")
    port = int(os.getenv("SENSOR_INGEST_PORT", "8011"))
    server = ThreadingHTTPServer((host, port), create_handler(SensorIngestRepository(), token))
    LOGGER.info("sensor ingest listening on %s:%s", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
