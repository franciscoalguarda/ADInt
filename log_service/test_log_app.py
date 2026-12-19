import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

with patch.dict(os.environ, {"LOG_DATABASE_URL": "sqlite:///:memory:", "LOG_SERVICE_SECRET": ""}):
    if __package__:
        from . import log_app as log_service
        from .log_data import LogEvent
    else:
        import log_app as log_service
        from log_data import LogEvent


class LogServiceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"LOG_SERVICE_SECRET": ""}))
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.log_path = root / "events.log"
        self.app = log_service.create_app(
            f"sqlite:///{(root / 'log.sqlite').as_posix()}",
            text_log_path=self.log_path,
        )
        self.app.testing = True
        self.app.config["LOG_SERVICE_SECRET"] = "test-log-secret"
        self.client = self.app.test_client()
        self.session_factory = self.app.extensions["log_session_factory"]
        self.headers = {"Authorization": "Bearer test-log-secret"}
        self.payload = {
            "client": "proxy",
            "server": "admin",
            "endpoint": {"method": "GET", "path": "/exams/42"},
            "user_id": "17",
            "resource": {"type": "exam", "id": "42"},
        }

    def tearDown(self):
        self.app.extensions["log_engine"].dispose()
        self.temp_dir.cleanup()

    def post_event(self, payload, *, headers=None):
        return self.client.post(
            "/internal/events",
            json=payload,
            headers=self.headers if headers is None else headers,
        )

    def stored_events(self):
        with self.session_factory() as session:
            return session.query(LogEvent).order_by(LogEvent.event_id).all()

    def test_event_id_reconciles_database_and_text_record(self):
        response = self.post_event(self.payload)

        self.assertEqual(response.status_code, 201)
        event_id = response.json["event_id"]
        self.assertRegex(event_id, r"^[1-9][0-9]*$")

        events = self.stored_events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(str(event.event_id), event_id)
        self.assertEqual((event.client, event.server), ("proxy", "admin"))
        self.assertEqual((event.method, event.path), ("GET", "/exams/42"))
        self.assertEqual(
            (event.user_id, event.resource_type, event.resource_id),
            ("17", "exam", "42"),
        )

        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["event_id"], event_id)
        self.assertEqual(
            {key: record[key] for key in self.payload},
            self.payload,
        )

    def test_null_user_and_resource_are_supported(self):
        payload = {
            **self.payload,
            "user_id": None,
            "resource": None,
        }

        response = self.post_event(payload)

        self.assertEqual(response.status_code, 201)
        event = self.stored_events()[0]
        self.assertIsNone(event.user_id)
        self.assertIsNone(event.resource_type)
        self.assertIsNone(event.resource_id)

    def test_invalid_payloads_do_not_persist_events(self):
        invalid_payloads = (
            {**self.payload, "unexpected": True},
            {**self.payload, "user_id": 17},
            {**self.payload, "user_id": "0"},
            {
                **self.payload,
                "endpoint": {"method": "GET", "path": "/exams?secret=value"},
            },
            {
                **self.payload,
                "endpoint": {"method": "GET", "path": "/exams#section"},
            },
            {**self.payload, "resource": {"type": "exam", "id": "0"}},
            {
                **self.payload,
                "endpoint": {"method": "GET", "path": "/exams", "extra": 1},
            },
            {key: value for key, value in self.payload.items() if key != "resource"},
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                response = self.post_event(payload)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json, {"error": "invalid_request"})

        self.assertEqual(self.stored_events(), [])
        self.assertFalse(self.log_path.exists())

    def test_authorization_and_missing_secret_are_explicit(self):
        for headers in ({}, {"Authorization": "Bearer incorrect"}):
            with self.subTest(headers=headers):
                response = self.post_event(self.payload, headers=headers)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json, {"error": "forbidden"})

        self.app.config["LOG_SERVICE_SECRET"] = None
        response = self.post_event(self.payload)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json, {"error": "service_unavailable"})
        self.assertEqual(self.stored_events(), [])

    def test_text_file_failure_rolls_back_database_event(self):
        self.log_path.mkdir()

        response = self.post_event(self.payload)

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json, {"error": "log_unavailable"})
        self.assertEqual(self.stored_events(), [])

    def test_concurrent_events_have_unique_reconciled_ids(self):
        def submit(index):
            payload = {**self.payload, "client": f"client-{index}"}
            with self.app.test_client() as client:
                return client.post(
                    "/internal/events",
                    json=payload,
                    headers=self.headers,
                )

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(submit, (1, 2)))

        self.assertEqual([response.status_code for response in responses], [201, 201])
        returned_ids = {response.json["event_id"] for response in responses}
        events = self.stored_events()
        file_ids = {
            json.loads(line)["event_id"]
            for line in self.log_path.read_text(encoding="utf-8").splitlines()
        }
        self.assertEqual(len(returned_ids), 2)
        self.assertEqual({str(event.event_id) for event in events}, returned_ids)
        self.assertEqual(file_ids, returned_ids)


if __name__ == "__main__":
    unittest.main()
