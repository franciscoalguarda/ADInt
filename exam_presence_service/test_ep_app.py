import io
import json
import os
import shutil
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import call, patch
from urllib.error import HTTPError, URLError

from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import sessionmaker
from itsdangerous import URLSafeTimedSerializer

with patch.dict(os.environ, {"EXAM_PRESENCE_DATABASE_URL": "sqlite:///:memory:", "LOG_SERVICE_SECRET": ""}):
    if __package__:
        from . import ep_app
    else:
        import ep_app


class CoverQRTests(unittest.TestCase):
    def test_cover_returns_the_sheet_and_course_identifiers(self):
        self.assertEqual(ep_app.parse_cover_qr("702:7"), (702, 7))
        self.assertEqual(ep_app.parse_cover_qr("9223372036854775807:7"), (2**63 - 1, 7))

    def test_cover_requires_the_new_format(self):
        for payload in ("702", "702:7:1", "702:0", "0702:7", "702:9223372036854775808"):
            with self.subTest(payload=payload), self.assertRaisesRegex(ep_app.DeliveryValidationError, "invalid_cover_qr"):
                ep_app.parse_cover_qr(payload)


class PresencePageTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(ep_app.app.config, {
            "ADMIN_URL": "http://admin.test",
            "EXAM_PRESENCE_PROXY_SECRET": "test-secret",
        }))
        self.client = ep_app.app.test_client()
        self.headers = {"Authorization": "Bearer test-secret", "X-Forwarded-Prefix": "/exam-presence"}

    def test_presence_page_loads_exam_options_and_uses_portal_navigation(self):
        exams = [
            {"exam_id": "4", "course_id": "7", "course_name": "Matemática A", "exam_date": "2030-07-15T09:00:00+01:00"},
            {"exam_id": "3", "course_id": "7", "course_name": "Matemática A", "exam_date": "2030-07-15T15:00:00+01:00"},
        ]
        headers = {
            **self.headers, "X-Forwarded-Prefix": "/portal/exam-presence", "X-Portal-Can-Switch-Role": "1",
        }
        with (
            patch.object(ep_app, "request_json", return_value=(200, exams)) as load,
            patch.object(ep_app, "record_service_event") as record_event,
        ):
            response = self.client.get("/", headers=headers)
        load.assert_called_once_with("http://admin.test/internal/exams", {200},
                                     headers={"Authorization": "Bearer test-secret"})
        record_event.assert_called_once_with("admin", "GET", "/internal/exams")
        self.assertEqual(response.status_code, 200)
        morning = '<option value="4" data-course-id="7">Matemática A · 15/07/2030 às 09:00</option>'
        afternoon = '<option value="3" data-course-id="7">Matemática A · 15/07/2030 às 15:00</option>'
        self.assertLess(response.text.index(morning), response.text.index(afternoon))
        self.assertIn('href="/portal/?choose_role=1"', response.text)
        self.assertIn('action="/portal/logout"', response.text)
        self.assertIn('id="presence-form" class="ui form" method="post" action="/portal/exam-presence/api/presences"', response.text)
        self.assertIn('name="civil_id_number"', response.text)
        self.assertIn('Fotografar QR', response.text)
        self.assertIn('Escolher imagem', response.text)
        self.assertIn('accept="image/*"', response.text)
        self.assertIn('id="qr_camera" type="file" accept="image/*" capture="environment"', response.text)
        self.assertIn('id="qr_image" type="file" accept="image/*" hidden', response.text)
        self.assertIn('name="qr" type="hidden"', response.text)
        self.assertIn('https://cdn.jsdelivr.net/npm/jsqr@1.4.0/dist/jsQR.js', response.text)

    def test_presence_qr_script_handles_camera_selection_and_retry(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js is required for the browser-script test")
        subprocess.run(
            [node, str(Path(__file__).with_name("test_presence_qr.js"))],
            check=True, capture_output=True, text=True, timeout=30,
        )

    def test_presence_page_requires_proxy_and_displays_empty_or_unavailable_list(self):
        with patch.object(ep_app, "request_json") as load:
            denied = self.client.get("/")
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.mimetype, "text/html")
            self.assertIn("Serviço de presenças", denied.text)
            self.assertIn("É necessária uma autorização válida do Proxy.", denied.text)
            self.assertNotIn("<form", denied.text)
            self.assertNotIn("<nav", denied.text)
            load.assert_not_called()
        for result, status, message in (
            ((200, []), 200, "Ainda não há exames agendados."),
            ((503, None), 503, "Não foi possível carregar os exames."),
        ):
            with self.subTest(status=status), patch.object(ep_app, "request_json", return_value=result):
                response = self.client.get("/", headers=self.headers)
                self.assertEqual(response.status_code, status)
                self.assertIn(message, response.text)
                self.assertNotIn("Mudar de papel", response.text)
                self.assertNotIn('id="qr_image"', response.text)
                self.assertNotIn('id="presence-form"', response.text)
                self.assertIn('action="/logout"', response.text)

    def test_presence_page_records_the_invigilator_and_propagates_the_signed_actor(self):
        token = URLSafeTimedSerializer("test-log-secret", salt="log.actor").dumps("2001")
        logged = io.BytesIO(b'{"event_id":"1"}')
        logged.status = 201
        exams = io.BytesIO(b"[]")
        exams.status = 200
        with (
            patch.dict(ep_app.app.config, {"LOG_SERVICE_SECRET": "test-log-secret"}),
            patch.object(ep_app.service_http, "open", side_effect=[logged, exams]) as send,
        ):
            response = self.client.get("/", headers={**self.headers, "X-Log-Actor": token})
        self.assertEqual(response.status_code, 200)
        log_call, admin_call = [entry.args[0] for entry in send.call_args_list]
        self.assertEqual(json.loads(log_call.data)["user_id"], "2001")
        self.assertEqual(json.loads(log_call.data)["server"], "admin")
        self.assertEqual(URLSafeTimedSerializer("test-log-secret", salt="log.actor").loads(
            admin_call.get_header("X-log-actor")), "2001")


class DeliveryValidationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(ep_app.app.config, {
            "PROXY_URL": "http://proxy.test",
            "ADMIN_URL": "http://admin.test",
            "EXAM_PRESENCE_PROXY_SECRET": "test-secret",
        }))

    @staticmethod
    def reply(payload, status=200):
        body = io.BytesIO(json.dumps(payload).encode())
        if status != 200:
            return HTTPError("http://upstream.test", status, "", {}, body)
        body.status = status
        return body

    def test_valid_delivery_returns_an_unsaved_attendance_record(self):
        replies = [
            self.reply({"student_id": "17"}),
            self.reply({"enrolled": True, "exam_date": "2020-01-01T10:00:00+00:00", "close_attendance_date": "2099-01-01T12:00:00+00:00"}),
            self.reply({"exam_id": "42", "sheet_id": "702", "course_id": "7"}),
        ]
        with (
            patch.object(ep_app.service_http, "open", side_effect=replies) as send,
            patch.object(ep_app, "record_service_event") as record_event,
        ):
            attendance, starts_at, closes_at = ep_app.validate_delivery("42", "01234567", "702:7")

        record_event.assert_has_calls([
            call("proxy", "POST", "/internal/user/students/resolve"),
            call(
                "admin",
                "GET",
                "/internal/exams/42/enrollments/17",
                resource={"type": "exam", "id": "42"},
            ),
            call(
                "admin",
                "GET",
                "/internal/exams/42/sheets/702",
                resource={"type": "sheet", "id": "702"},
            ),
        ])
        requests_sent = [request_call.args[0] for request_call in send.call_args_list]
        self.assertEqual([(request.get_method(), request.full_url) for request in requests_sent], [
            ("POST", "http://proxy.test/internal/user/students/resolve"),
            ("GET", "http://admin.test/internal/exams/42/enrollments/17"),
            ("GET", "http://admin.test/internal/exams/42/sheets/702"),
        ])
        self.assertEqual(json.loads(requests_sent[0].data), {"civil_id_number": "01234567"})
        self.assertTrue(all(request.data is None for request in requests_sent[1:]))
        self.assertTrue(all(request.get_header("Authorization") == "Bearer test-secret" for request in requests_sent))
        self.assertEqual((attendance.exam_id, attendance.student_id, attendance.sheet_id), (42, 17, 702))
        self.assertEqual(attendance.civil_id_number, "01234567")
        self.assertTrue(inspect(attendance).transient)
        with ep_app.Session() as session:
            self.assertIsNone(session.scalar(select(ep_app.StudentExamAttendance)))

    def test_log_event_uses_the_log_api_without_logging_request_data(self):
        reply = io.BytesIO(b'{"event_id":"71"}')
        reply.status = 201
        with (
            patch.dict(ep_app.app.config, {
                "LOG_SERVICE_URL": "http://log.test/",
                "LOG_SERVICE_SECRET": "test-log-secret",
            }),
            patch.object(ep_app.service_http, "open", return_value=reply) as send,
        ):
            ep_app.record_service_event(
                "admin",
                "GET",
                "/internal/exams/42/sheets/702?unused=sensitive",
                resource={"type": "sheet", "id": "702"},
            )

        outgoing = send.call_args.args[0]
        self.assertEqual(outgoing.full_url, "http://log.test/internal/events")
        self.assertEqual(outgoing.get_header("Authorization"), "Bearer test-log-secret")
        payload = json.loads(outgoing.data)
        self.assertEqual(payload, {
            "client": "exam_presence",
            "server": "admin",
            "endpoint": {"method": "GET", "path": "/internal/exams/42/sheets/702"},
            "user_id": None,
            "resource": {"type": "sheet", "id": "702"},
        })

    def test_log_unavailability_does_not_raise_or_block_the_caller(self):
        with (
            patch.dict(ep_app.app.config, {
                "LOG_SERVICE_URL": "http://log.test",
                "LOG_SERVICE_SECRET": "test-log-secret",
            }),
            patch.object(ep_app.service_http, "open", side_effect=URLError("Log unavailable")),
            patch.object(ep_app.app.logger, "warning") as warning,
        ):
            self.assertIsNone(
                ep_app.record_service_event("proxy", "POST", "/internal/resolve")
            )

        warning.assert_called_once()

    def test_invalid_inputs_are_rejected_before_consulting_other_services(self):
        for exam, civil_id, qr, code in (
            ("0", "01234567", "702:7", "invalid_exam_id"),
            (42, "01234567", "702:7", "invalid_exam_id"),
            ("42", "1234567", "702:7", "invalid_civil_id"),
            ("42", "\u06612345678", "702:7", "invalid_civil_id"),
            ("42", "01234567", "702:7:1", "invalid_cover_qr"),
        ):
            with self.subTest(code=code), patch.object(ep_app.service_http, "open") as send:
                with self.assertRaisesRegex(ep_app.DeliveryValidationError, code) as rejected:
                    ep_app.validate_delivery(exam, civil_id, qr)
                self.assertEqual(rejected.exception.status, 400)
                send.assert_not_called()

    def test_unknown_or_unenrolled_students_stop_the_lookup(self):
        cases = (
            ([self.reply({"error": "student_not_found"}, 404)], 404, "student_not_found"),
            ([self.reply({"student_id": "17"}), self.reply({"enrolled": False})], 422, "student_not_enrolled"),
        )
        for replies, status, code in cases:
            with self.subTest(code=code), patch.object(ep_app.service_http, "open", side_effect=replies) as send:
                with self.assertRaisesRegex(ep_app.DeliveryValidationError, code) as rejected:
                    ep_app.validate_delivery("42", "01234567", "702:7")
                self.assertEqual(rejected.exception.status, status)
                self.assertEqual(send.call_count, len(replies))

    def test_sheet_errors_and_upstream_failures_are_reported(self):
        cases = (
            (self.reply({"error": "sheet_not_found"}, 404), 404, "sheet_not_found"),
            (self.reply({"error": "sheet_exam_mismatch"}, 422), 422, "sheet_exam_mismatch"),
            (self.reply({"exam_id": "42", "sheet_id": "702", "course_id": "8"}), 422, "sheet_course_mismatch"),
            (self.reply({"exam_id": "42", "sheet_id": "703", "course_id": "7"}), 503, "admin_unavailable"),
            (self.reply({"error": "printing_unavailable"}, 503), 503, "printing_unavailable"),
            (URLError("Connection refused"), 503, "admin_unavailable"),
        )
        for sheet_reply, status, code in cases:
            replies = [self.reply({"student_id": "17"}), self.reply({"enrolled": True, "exam_date": "2020-01-01T10:00:00+00:00", "close_attendance_date": "2099-01-01T12:00:00+00:00"}), sheet_reply]
            with self.subTest(code=code), patch.object(ep_app.service_http, "open", side_effect=replies):
                with self.assertRaisesRegex(ep_app.DeliveryValidationError, code) as rejected:
                    ep_app.validate_delivery("42", "01234567", "702:7")
                self.assertEqual(rejected.exception.status, status)


class AttendancePersistenceTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        engine = create_engine(f"sqlite:///{(directory / 'presence.sqlite').as_posix()}")
        self.addCleanup(engine.dispose)
        ep_app.Base.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine, expire_on_commit=False)
        self.enterContext(patch.object(ep_app, "Session", self.sessions))

    @staticmethod
    def attendance(exam_id=42, student_id=17, sheet_id=702, civil_id_number="01234567"):
        return ep_app.StudentExamAttendance(
            exam_id=exam_id, student_id=student_id, sheet_id=sheet_id,
            civil_id_number=civil_id_number,
        )

    def save(self, attendance):
        now = datetime.now(timezone.utc)
        return ep_app.save_attendance(attendance, now-timedelta(hours=1), now+timedelta(hours=1))

    def test_registration_persists_the_internal_accesses_in_the_log(self):
        with patch.dict(os.environ, {"LOG_DATABASE_URL": "sqlite:///:memory:"}):
            from log_service.log_app import create_app
            from log_service.log_data import LogEvent
        directory = Path(self.enterContext(TemporaryDirectory()))
        log_path = directory / "events.log"
        log_app = create_app(f"sqlite:///{(directory / 'log.sqlite').as_posix()}", log_path)
        self.addCleanup(log_app.extensions["log_engine"].dispose)
        log_app.config["LOG_SERVICE_SECRET"] = "test-log-secret"
        log_client = log_app.test_client()
        now = datetime.now(timezone.utc)
        replies = {
            "http://proxy.test/internal/user/students/resolve": {"student_id": "17"},
            "http://admin.test/internal/exams/42/enrollments/17": {
                "enrolled": True,
                "exam_date": (now - timedelta(hours=1)).isoformat(),
                "close_attendance_date": (now + timedelta(hours=1)).isoformat(),
            },
            "http://admin.test/internal/exams/42/sheets/702": {
                "exam_id": "42", "sheet_id": "702", "course_id": "7",
            },
        }

        def send(outgoing, timeout):
            if outgoing.full_url == "http://log.test/internal/events":
                response = log_client.post("/internal/events", data=outgoing.data,
                                           headers=dict(outgoing.header_items()))
                result = io.BytesIO(response.data)
                result.status = response.status_code
                return result
            return DeliveryValidationTests.reply(replies[outgoing.full_url])

        actor = URLSafeTimedSerializer("test-log-secret", salt="log.actor").dumps("2001")
        with (
            patch.dict(ep_app.app.config, {
                "PROXY_URL": "http://proxy.test", "ADMIN_URL": "http://admin.test",
                "LOG_SERVICE_URL": "http://log.test", "LOG_SERVICE_SECRET": "test-log-secret",
                "EXAM_PRESENCE_PROXY_SECRET": "test-proxy-secret",
            }),
            patch.object(ep_app.service_http, "open", side_effect=send),
        ):
            response = ep_app.app.test_client().post("/api/presences", json={
                "exam_id": "42", "civil_id_number": "01234567", "qr": "702:7",
            }, headers={"Authorization": "Bearer test-proxy-secret", "X-Log-Actor": actor})

        self.assertEqual(response.status_code, 201)
        records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([record["server"] for record in records], ["proxy", "admin", "admin"])
        self.assertTrue(all(record["user_id"] == "2001" for record in records))
        self.assertEqual([record["resource"] for record in records], [
            None, {"type": "exam", "id": "42"}, {"type": "sheet", "id": "702"},
        ])
        self.assertNotIn("01234567", json.dumps(records))
        with log_app.extensions["log_session_factory"]() as session:
            events = session.scalars(select(LogEvent).order_by(LogEvent.event_id)).all()
            self.assertEqual([str(event.event_id) for event in events], [record["event_id"] for record in records])

    def test_internal_presence_lookup_requires_credentials_and_returns_only_the_sheet(self):
        self.save(self.attendance())
        route = "/internal/exams/42/students/17/presence"
        with patch.dict(ep_app.app.config, {"EXAM_PRESENCE_PROXY_SECRET": "test-proxy-secret"}):
            unauthorized = ep_app.app.test_client().get(route)
            self.assertEqual(unauthorized.status_code, 403)
            self.assertEqual(unauthorized.headers["Cache-Control"], "no-store")

            headers = {"Authorization": "Bearer test-proxy-secret"}
            response = ep_app.app.test_client().get(route, headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json(), {"sheet_id": "702"})
            self.assertEqual(response.headers["Cache-Control"], "no-store")

            missing = ep_app.app.test_client().get(
                "/internal/exams/42/students/18/presence", headers=headers,
            )
            self.assertEqual(missing.status_code, 404)
            self.assertEqual(missing.get_json(), {"error": "presence_not_found"})

    def test_repeated_delivery_returns_the_original_record(self):
        status, stored = self.save(self.attendance())
        self.assertEqual(status, 201)
        self.assertIsNotNone(stored.registered_at)
        self.assertEqual(stored.civil_id_number, "01234567")

        original_time = datetime(2030, 1, 15, 10, 30)
        with self.sessions.begin() as session:
            session.get(ep_app.StudentExamAttendance, (42, 17)).registered_at = original_time

        status, repeated = self.save(self.attendance())
        self.assertEqual(status, 200)
        self.assertEqual(repeated.registered_at, original_time)
        with self.sessions() as session:
            self.assertEqual(len(session.scalars(select(ep_app.StudentExamAttendance)).all()), 1)

    def test_registration_requires_service_credentials_and_an_exact_json_request(self):
        client = ep_app.app.test_client()
        payload = {"exam_id": "42", "civil_id_number": "01234567", "qr": "702:7"}
        with (
            patch.dict(ep_app.app.config, {"EXAM_PRESENCE_PROXY_SECRET": "test-proxy-secret"}),
            patch.object(ep_app, "validate_delivery") as validate,
        ):
            unauthorized = client.post("/api/presences", json=payload)
            self.assertEqual(unauthorized.status_code, 403)
            headers = {"Authorization": "Bearer test-proxy-secret"}
            extra_field = client.post("/api/presences", json={**payload, "student_id": "99"}, headers=headers)
            self.assertEqual(extra_field.status_code, 400)
            self.assertEqual(extra_field.get_json(), {"error": "invalid_request"})
            validate.assert_not_called()

    def test_registration_returns_the_stored_presence_without_the_civil_id(self):
        client = ep_app.app.test_client()
        headers = {"Authorization": "Bearer test-proxy-secret"}
        payload = {"exam_id": "42", "civil_id_number": "01234567", "qr": "702:7"}
        now = datetime.now(timezone.utc)
        deliveries = tuple((item, now-timedelta(hours=1), now+timedelta(hours=1))
                           for item in (self.attendance(), self.attendance(), self.attendance(sheet_id=703)))
        with (
            patch.dict(ep_app.app.config, {"EXAM_PRESENCE_PROXY_SECRET": "test-proxy-secret"}),
            patch.object(ep_app, "validate_delivery", side_effect=deliveries),
        ):
            created = client.post("/api/presences", json=payload, headers=headers)
            repeated = client.post("/api/presences", json=payload, headers=headers)
            conflict = client.post("/api/presences", json={**payload, "qr": "703:7"}, headers=headers)

        self.assertEqual(created.status_code, 201)
        data = created.get_json()
        self.assertEqual(data, {
            "exam_id": "42", "student_id": "17", "sheet_id": "702", "registered_at": data["registered_at"],
        })
        self.assertTrue(data["registered_at"].endswith("+00:00"))
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.get_json(), data)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.get_json(), {"error": "student_already_has_sheet"})

    def test_conflicts_keep_the_original_assignment(self):
        self.save(self.attendance())
        for attendance, code in (
            (self.attendance(sheet_id=703), "student_already_has_sheet"),
            (self.attendance(student_id=18, civil_id_number="02345678"), "sheet_already_assigned"),
            (self.attendance(exam_id=43), "sheet_already_assigned"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(ep_app.DeliveryValidationError, code) as conflict:
                self.save(attendance)
            self.assertEqual(conflict.exception.status, 409)

        with self.sessions() as session:
            records = session.scalars(select(ep_app.StudentExamAttendance)).all()
            self.assertEqual([(row.exam_id, row.student_id, row.sheet_id) for row in records], [(42, 17, 702)])
        self.assertEqual(self.save(self.attendance(exam_id=43, sheet_id=703))[0], 201)

    def test_attendance_deadline_and_delivered_sheets(self):
        now = datetime.now(timezone.utc)
        self.save(self.attendance())
        client = ep_app.app.test_client()
        path = "/internal/exams/42/delivered-sheets"
        headers = {"Authorization": "Bearer test-proxy-secret"}
        with patch.dict(ep_app.app.config, {"EXAM_PRESENCE_PROXY_SECRET": "test-proxy-secret"}):
            self.assertEqual(client.get(path).status_code, 403)
            self.assertEqual(client.get(path, headers=headers).json, {"sheet_ids": ["702"]})
            self.assertEqual(ep_app.save_attendance(self.attendance(), now-timedelta(hours=3), now-timedelta(hours=1))[0], 200)
            for start, close, reason in (
                (now+timedelta(hours=1), now+timedelta(hours=3), "attendance_not_started"),
                (now-timedelta(hours=3), now-timedelta(hours=1), "attendance_closed"),
            ):
                with self.assertRaisesRegex(ep_app.DeliveryValidationError, reason):
                    ep_app.save_attendance(self.attendance(student_id=18, sheet_id=703, civil_id_number="02345678"), start, close)
            self.assertEqual(client.get(path, headers=headers).json, {"sheet_ids": ["702"]})

    def test_presence_stats_requires_proxy_secret_and_counts_distinct_attendances(self):
        self.save(self.attendance(exam_id=42, student_id=17, sheet_id=702))
        self.save(self.attendance(exam_id=42, student_id=18, sheet_id=703, civil_id_number="02345678"))
        self.save(self.attendance(exam_id=43, student_id=19, sheet_id=704, civil_id_number="03456789"))
        client = ep_app.app.test_client()
        path = "/internal/exams/42/presence-stats"
        headers = {"Authorization": "Bearer test-proxy-secret"}

        with patch.dict(ep_app.app.config, {"EXAM_PRESENCE_PROXY_SECRET": "test-proxy-secret"}):
            unauthorized = client.get(path)
            self.assertEqual(unauthorized.status_code, 403)

            response = client.get(path, headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json(), {"present_count": 2})
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            aggregate = "/internal/exams/presence-stats"
            self.assertEqual(client.get(aggregate).status_code, 403)
            self.assertEqual(client.get(aggregate, headers=headers).json, {
                "42": {"present_count": 2}, "43": {"present_count": 1},
            })

            empty = client.get("/internal/exams/44/presence-stats", headers=headers)
            self.assertEqual(empty.get_json(), {"present_count": 0})

            invalid = client.get("/internal/exams/0/presence-stats", headers=headers)
            self.assertEqual(invalid.status_code, 400)
            self.assertEqual(invalid.get_json(), {"error": "invalid_request"})
            with_body = client.get(path, headers=headers, data=b"unexpected")
            self.assertEqual(with_body.status_code, 400)

    def test_concurrent_retries_and_conflicting_assignments_create_one_record_each(self):
        def persist_together(deliveries):
            start = Barrier(len(deliveries))

            def save(delivery):
                start.wait(timeout=5)
                try:
                    return self.save(delivery)[0]
                except ep_app.DeliveryValidationError as error:
                    return error.status

            with ThreadPoolExecutor(max_workers=len(deliveries)) as executor:
                return sorted(executor.map(save, deliveries))

        self.assertEqual(persist_together((self.attendance(), self.attendance())), [200, 201])
        self.assertEqual(persist_together((
            self.attendance(student_id=18, sheet_id=703, civil_id_number="02345678"),
            self.attendance(student_id=19, sheet_id=703, civil_id_number="03456789"),
        )), [201, 409])
        with self.sessions() as session:
            records = session.scalars(select(ep_app.StudentExamAttendance)).all()
            self.assertEqual({row.sheet_id for row in records}, {702, 703})
