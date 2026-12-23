"""Offline tests for the authenticated local sensor ingest API."""

from datetime import datetime
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import threading
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from back.api.sensor_ingest_api import (
    DatabaseUnavailable,
    SensorIngestRepository,
    create_handler,
)


KST = ZoneInfo("Asia/Seoul")
TOKEN = "test-token-that-is-longer-than-thirty-two-characters"
EVENT_ID = "11111111-1111-4111-8111-111111111111"
EPISODE_ID = "22222222-2222-4222-8222-222222222222"
CARE_ID = "33333333-3333-4333-8333-333333333333"
RESPONSE_ID = "44444444-4444-4444-8444-444444444444"


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.repository = SensorIngestRepository({
            "PGHOST": "example.invalid",
            "PGDATABASE": "db",
            "PGUSER": "user",
            "PGPASSWORD": "test-secret",
            "SENSOR_HOUSEHOLD_TYPE": "one_person",
        })
        self.repository.psql = "/usr/bin/psql"

    def test_door_mapping_is_server_owned_and_duplicate_is_idempotent(self):
        with patch.object(self.repository, "_query", return_value={"status": "inserted"}) as query:
            result = self.repository.append_door_event({
                "home_id": "home_23",
                "event_id": EVENT_ID,
                "episode_id": EPISODE_ID,
                "state": "OPEN",
                "event_time": "2026-09-30T08:10:00+09:00",
            })
        sql, params = query.call_args.args
        self.assertEqual(result["status"], "inserted")
        self.assertEqual(params["event_type"], "문 열림")
        self.assertEqual(params["data_date"], "2026-09-30")
        self.assertIn("NOT EXISTS", sql)
        self.assertIn("event->>'event_id'", sql)
        self.assertIn("jsonb_set", sql)
        self.assertIn("initialized_refrigerator", sql)
        self.assertIn("a.appliances || jsonb_build_array", sql)
        self.assertNotIn("DELETE FROM", sql)

        with patch.object(self.repository, "_query", return_value={"status": "duplicate"}):
            self.assertEqual(
                self.repository.append_door_event({
                    "home_id": "home_23",
                    "event_id": EVENT_ID,
                    "episode_id": EPISODE_ID,
                    "state": "OPEN",
                    "event_time": "2026-09-30T08:10:00+09:00",
                })["status"],
                "duplicate",
            )

    def test_guidance_and_completion_use_exact_dashboard_evidence(self):
        with patch.object(self.repository, "_query", return_value={"status": "inserted"}) as query:
            result = self.repository.create_guidance({
                "home_id": "home_23",
                "care_event_id": CARE_ID,
                "trigger_event_id": EVENT_ID,
                "guidance_at": "2026-09-30T08:12:00+09:00",
            })
        sql, params = query.call_args.args
        self.assertIn("care_guidance_sent_event", sql)
        self.assertIn("trigger_event_type=APPLIANCE", sql)
        self.assertEqual(params["household_type"], "one_person")
        self.assertEqual(result["reporting_id"], params["reporting_id"])

        with patch.object(self.repository, "_query", return_value={"status": "updated"}) as query:
            result = self.repository.complete_care({
                "home_id": "home_23",
                "care_event_id": CARE_ID,
                "response_event_id": RESPONSE_ID,
            })
        sql, params = query.call_args.args
        self.assertEqual(result["status"], "updated")
        self.assertIn("care_response_confirmed_event", sql)
        self.assertIn("response_event_type=APPLIANCE", sql)
        self.assertIn("response_event_type = 'APPLIANCE'", sql)
        self.assertIn("response_event->>'episode_id' = care_source.episode_id", sql)
        self.assertNotIn("INSERT INTO public.behavior_data", sql)
        self.assertIn("eligible_care", sql)
        self.assertIn("care_status IN ('GUIDING', 'UNANSWERED')", sql)
        self.assertEqual(params["response_event_id"], RESPONSE_ID)
        self.assertEqual(result["reporting_id"], params["reporting_id"])

    def test_psql_write_is_transactional_without_secret_in_command(self):
        with patch("back.api.sensor_ingest_api.subprocess.run") as run:
            run.return_value.stdout = '{"status":"inserted"}\n'
            result = self.repository._query("BEGIN; SELECT 1; COMMIT;", {"home_id": "home_23"})
        self.assertEqual(result, {"status": "inserted"})
        command = run.call_args.args[0]
        self.assertNotIn("test-secret", str(command))
        self.assertEqual(run.call_args.kwargs["env"]["PGPASSWORD"], "test-secret")
        self.assertNotIn("default_transaction_read_only", run.call_args.kwargs["env"]["PGOPTIONS"])
        self.assertEqual(run.call_args.kwargs["input"], "BEGIN; SELECT 1; COMMIT;")

    def test_database_failure_does_not_expose_stderr(self):
        with patch("back.api.sensor_ingest_api.subprocess.run", side_effect=OSError("secret")):
            with self.assertRaisesRegex(DatabaseUnavailable, "Database transaction failed"):
                self.repository._query("BEGIN;", {"home_id": "home_23"})


class HttpTests(unittest.TestCase):
    def request(self, repository, path, *, token=TOKEN, payload=None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), create_handler(repository, TOKEN))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            body = json.dumps(payload or {}).encode()
            headers = {"Content-Type": "application/json", "X-Internal-Token": token}
            connection.request("POST", path, body, headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_auth_is_required_before_repository_call(self):
        class Repository:
            def append_door_event(self, payload):
                raise AssertionError("must not be called")

            create_guidance = append_door_event
            complete_care = append_door_event
            mark_unanswered = append_door_event

        status, body = self.request(
            Repository(), "/internal/sensor/door-events", token="wrong", payload={"secret": "ignored"}
        )
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_valid_door_request_returns_repository_result(self):
        class Repository:
            calls = []

            def append_door_event(self, payload):
                self.calls.append(payload)
                return {"status": "inserted", "event_id": EVENT_ID}

            create_guidance = append_door_event
            complete_care = append_door_event
            mark_unanswered = append_door_event

        repository = Repository()
        payload = {
            "home_id": "home_23",
            "event_id": EVENT_ID,
            "episode_id": EPISODE_ID,
            "state": "CLOSED",
            "event_time": datetime(2026, 9, 30, 8, 10, tzinfo=KST).isoformat(),
        }
        status, body = self.request(
            repository, "/internal/sensor/door-events", payload=payload
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "inserted")
        self.assertEqual(repository.calls, [payload])

    def test_short_server_token_is_rejected(self):
        with self.assertRaises(ValueError):
            create_handler(object(), "short")


if __name__ == "__main__":
    unittest.main()
