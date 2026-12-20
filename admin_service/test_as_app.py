import csv
import io
import json
import os
import re
import tempfile
import threading
import unittest
from base64 import b64decode
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic
from unittest.mock import ANY, MagicMock, patch
from xmlrpc.client import Binary, Fault, ProtocolError, ServerProxy, dumps

from itsdangerous import URLSafeTimedSerializer
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from admin_data import Enrollment, Exam
with patch.dict(os.environ, {"ADMIN_DATABASE_URL": "sqlite:///:memory:", "LOG_SERVICE_SECRET": ""}):
    from as_app import (
        TimeoutSafeTransport,
        TimeoutTransport,
        create_app,
            load_exam_statistics,
        load_student_eligibility,
        record_service_event,
    )


TEST_COURSES = {7: "Algorithms", 8: "Matemática A", 9: "Português", 10: "Databases"}
TEST_PRINTING_COURSE = {"course_id": "7", "course_name": "Algorithms"}
TEST_QUESTION_GRADES = {f"question_{number}_max_grade": 5 for number in range(1, 5)}


class AdminServiceTests(unittest.TestCase):
    """Exercise Admin Service routes against an isolated temporary SQLite database."""

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"LOG_SERVICE_SECRET": ""}))
        # Each test gets a fresh database and a test client; printing is mocked below.
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "test.sqlite"
        self.app = create_app(
            database_url=f"sqlite:///{database_path.as_posix()}",
            printing_rpc_url="http://printing.test:5003",
        )
        self.app.config.update(TESTING=True)
        self.app.config["ADMIN_PROXY_SECRET"] = "test-admin-proxy-secret"
        self.default_proxy = MagicMock()
        rpc_patch = patch("as_app.ServerProxy", return_value=self.default_proxy)
        rpc_patch.start()
        self.addCleanup(rpc_patch.stop)
        self.catalog = self.enterContext(patch("as_app.load_course_catalog", return_value=TEST_COURSES))
        self.eligibility = self.enterContext(patch("as_app.load_student_eligibility", side_effect=(
            lambda course_id, student_ids: dict.fromkeys(student_ids, "eligible")
        )))
        self.client = self.app.test_client()
        self.client.environ_base["HTTP_AUTHORIZATION"] = "Bearer test-admin-proxy-secret"
        self.app.config.update(EXAM_PRESENCE_PROXY_SECRET="test-presence-secret", CORRECTION_PROXY_SECRET="test-correction-secret")
        self.presence_client = self.app.test_client()
        self.presence_client.environ_base["HTTP_AUTHORIZATION"] = "Bearer test-presence-secret"
        self.correction_client = self.app.test_client()
        self.correction_client.environ_base["HTTP_AUTHORIZATION"] = "Bearer test-correction-secret"
        self.exam_date = date.today() + timedelta(days=7)
        self.exam_start = datetime.combine(self.exam_date, time(10))
        self.enrollment_deadline = datetime.combine(self.exam_date, time(9))
        self.exam_form = {
            "course_id": "7", "date": self.exam_start.isoformat(timespec="minutes"),
            "enrollment_deadline": self.enrollment_deadline.isoformat(timespec="minutes"),
            "time_mode": "duration", "duration_minutes": "120", "attendance_tolerance_minutes": "30",
        }

    def tearDown(self):
        # Close SQLite handles before removing the temporary database directory.
        self.app.extensions["admin_engine"].dispose()
        self.temp_dir.cleanup()

    def schedule_exam(self):
        """Create a common exam fixture through the public scheduling route."""
        response = self.client.post(
            "/exams/schedule",
            data=self.exam_form,
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.history[0].status_code, 302)
        self.assertEqual(response.request.path, "/exams/success")
        self.assertNotIn("Set-Cookie", response.history[0].headers)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertIn(b"Exame agendado com sucesso", response.data)
        return 1

    def test_web_routes_require_proxy_authorization_and_hide_navigation(self):
        anonymous = self.app.test_client()
        response = anonymous.get("/exams/schedule")

        self.assertEqual(response.status_code, 403)
        self.assertIn("Serviço de administração".encode(), response.data)
        self.assertIn("<h2>É necessária uma autorização válida do Proxy.</h2>".encode(), response.data)
        self.assertIn('class="authorization-divider"'.encode(), response.data)
        self.assertNotIn(b'class="message error"', response.data)
        self.assertNotIn(b'<nav', response.data)
        self.assertNotIn("Estatísticas por exame".encode(), response.data)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(anonymous.post("/exams/schedule", data=self.exam_form).status_code, 403)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Exam)), 0)

        authenticated = self.client.get("/exams/schedule")
        self.assertEqual(authenticated.status_code, 200)
        self.assertIn("Estatísticas por exame".encode(), authenticated.data)

    def test_printed_pdf_reports_unavailable_and_invalid_rpc_responses(self):
        exam_id = self.schedule_exam()
        rpc = self.default_proxy.__enter__.return_value
        rpc.get_exam_pdf.side_effect = OSError("offline")
        response = self.client.get(f"/exams/{exam_id}/printed.pdf")
        self.assertEqual(response.status_code, 503)
        self.assertIn("serviço de impressão está indisponível".encode(), response.data)
        rpc.get_exam_pdf.side_effect = None
        for invalid in ("not a PDF", Binary(b"not a PDF")):
            with self.subTest(invalid=invalid):
                rpc.get_exam_pdf.return_value = invalid
                response = self.client.get(f"/exams/{exam_id}/printed.pdf")
                self.assertEqual(response.status_code, 502)
                self.assertIn("resposta inválida".encode(), response.data)
        rpc.get_exam_pdf.side_effect = Fault(-32500, "lookup failed")
        self.assertEqual(self.client.get(f"/exams/{exam_id}/printed.pdf").status_code, 503)
        self.assertEqual(self.app.test_client().get(f"/exams/{exam_id}/printed.pdf").status_code, 403)

    def test_internal_exam_apis_require_the_authorized_service_credential(self):
        exam_id = self.schedule_exam()
        rpc = self.default_proxy.__enter__.return_value
        rpc.get_sheet_exam.return_value = {"sheet_id": "12", "exam_id": str(exam_id), "course_id": "7"}
        routes = {
            "/internal/exams": (self.presence_client, self.correction_client),
            f"/internal/exams/{exam_id}": (self.correction_client,),
            f"/internal/exams/{exam_id}/enrollments/10": (self.presence_client,),
            f"/internal/exams/{exam_id}/sheets/12": (self.presence_client, self.correction_client),
        }
        anonymous = self.app.test_client()
        for path, clients in routes.items():
            for client in (anonymous, self.client, self.presence_client, self.correction_client):
                if client not in clients:
                    with self.subTest(path=path, client=client):
                        response = client.get(path)
                        self.assertEqual(response.status_code, 403)
                        self.assertEqual(response.json, {"error": "forbidden"})
        rpc.get_sheet_exam.assert_not_called()
        for path, clients in routes.items():
            for client in clients:
                with self.subTest(path=path, client=client):
                    self.assertEqual(client.get(path).status_code, 200)
        self.app.config.update(EXAM_PRESENCE_URL="http://presence.test", CORRECTION_URL="http://correction.test",
                               EXAM_PRESENCE_PROXY_SECRET=None, CORRECTION_PROXY_SECRET=None)
        self.assertEqual(anonymous.get("/internal/exams").status_code, 503)

    def read_error_report(self, response):
        download = re.search(
            r'href="data:text/csv;charset=utf-8;base64,([^"]+)" download="erros-inscricao\.csv"', response.text,
        )
        self.assertIsNotNone(download)
        contents = b64decode(download[1], validate=True).decode("utf-8-sig")
        return list(csv.reader(io.StringIO(contents, newline="")))

    def student_exams_headers(self, student_id):
        secret = "test-admin-secret"
        self.app.config["ADMIN_PROXY_SECRET"] = secret
        self.client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {secret}"
        token = URLSafeTimedSerializer(secret, salt="admin.student-exams").dumps(str(student_id))
        return {"Authorization": f"Bearer {token}"}

    '''
        Verify that scheduling an exam makes its course and date appear in the exam list.
    '''
    def test_schedule_and_list_exam(self):
        self.enrollment_deadline -= timedelta(days=1)
        self.exam_form["enrollment_deadline"] = self.enrollment_deadline.isoformat(timespec="minutes")
        self.schedule_exam()

        response = self.client.get("/exams")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Algorithms", response.data)
        self.assertIn(self.exam_start.strftime("%Y-%m-%d %H:%M").encode(), response.data)
        self.assertIn(self.enrollment_deadline.strftime("%Y-%m-%d %H:%M").encode(), response.data)
        with self.app.extensions["admin_session_factory"]() as session:
            exam = session.get(Exam, 1)
            self.assertEqual(exam.date, self.exam_start)
            self.assertEqual(exam.enrollment_deadline, self.enrollment_deadline)
            self.assertEqual(exam.course_id, 7)
            self.assertEqual(exam.course, "Algorithms")

    def test_internal_exam_list_returns_only_exam_metadata_in_chronological_order(self):
        response = self.correction_client.get("/internal/exams")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), [])

        with patch("as_app.exam_now", return_value=datetime(2030, 1, 1)):
            self.exam_form = {
                "course_id": "8", "date": "2030-07-15T15:00",
                "enrollment_deadline": "2030-07-15T14:00",
                "time_mode": "duration", "duration_minutes": "120", "attendance_tolerance_minutes": "30",
            }
            exam_id = self.schedule_exam()
        morning_exam = datetime(2030, 7, 15, 9)
        winter_exam = datetime(2030, 1, 15, 10)
        large_id = 2**63 - 1
        session_factory = self.app.extensions["admin_session_factory"]
        with session_factory.begin() as session:
            session.add_all([
                Exam(
                    id=3, course_id=9, course="Português", date=morning_exam,
                    enrollment_deadline=morning_exam - timedelta(hours=1), end_date=morning_exam + timedelta(hours=2), close_attendance_date=morning_exam + timedelta(minutes=150), **TEST_QUESTION_GRADES,
                ),
                Exam(
                    id=2, course_id=8, course="Matemática A", date=morning_exam,
                    enrollment_deadline=morning_exam - timedelta(hours=1), end_date=morning_exam + timedelta(hours=2), close_attendance_date=morning_exam + timedelta(minutes=150), **TEST_QUESTION_GRADES,
                ),
                Exam(
                    id=large_id, course_id=8, course="Matemática A", date=winter_exam,
                    enrollment_deadline=winter_exam - timedelta(hours=1), end_date=winter_exam + timedelta(hours=2), close_attendance_date=winter_exam + timedelta(minutes=150), **TEST_QUESTION_GRADES,
                ),
            ])

        response = self.correction_client.get("/internal/exams")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), [
            {"exam_id": str(identifier), "exam_date": exam_date, "course_id": course_id, "course_name": course,
             "end_date": (datetime.fromisoformat(exam_date) + timedelta(hours=2)).isoformat(),
             "close_attendance_date": (datetime.fromisoformat(exam_date) + timedelta(minutes=150)).isoformat()}
            for identifier, exam_date, course_id, course in (
                (large_id, "2030-01-15T10:00:00+00:00", "8", "Matemática A"),
                (2, "2030-07-15T09:00:00+01:00", "8", "Matemática A"),
                (3, "2030-07-15T09:00:00+01:00", "9", "Português"),
                (exam_id, "2030-07-15T15:00:00+01:00", "8", "Matemática A"),
            )
        ])

    def test_exam_statistics_aggregate_service_counts_and_preserve_credentials(self):
        self.schedule_exam()
        session_factory = self.app.extensions["admin_session_factory"]
        with session_factory.begin() as session:
            session.add_all(Enrollment(exam_id=1, student_id=student_id) for student_id in (101, 102, 103))
        self.app.config.update(
            EXAM_PRESENCE_URL="http://presence.test",
            EXAM_PRESENCE_PROXY_SECRET="presence-secret",
            CORRECTION_URL="http://correction.test",
            CORRECTION_PROXY_SECRET="correction-secret",
            GRADES_URL="http://grades.test",
            GRADES_CORRECTION_SECRET="grades-secret",
            LOG_SERVICE_URL="http://log.test",
            LOG_SERVICE_SECRET="test-log-secret",
        )
        responses = {
            "presence-stats": {"present_count": 2},
            "scan-stats": {"complete_pdf_count": 3, "missing_pages_pdf_count": 1},
            "grade-stats": {"corrected_sheet_count": 2},
        }
        requests = []
        log_events = []

        def service_reply(outgoing, timeout):
            if outgoing.full_url == "http://log.test/internal/events":
                log_events.append(json.loads(outgoing.data))
                response = io.BytesIO(b'{"event_id":"1"}')
                response.status = 201
                return response
            requests.append(outgoing)
            suffix = next(key for key in responses if key in outgoing.full_url)
            response = io.BytesIO(json.dumps(responses[suffix]).encode())
            response.status = 200
            response.geturl = lambda: outgoing.full_url
            return response

        with patch("as_app.urlopen", side_effect=service_reply):
            actor = URLSafeTimedSerializer("test-log-secret", salt="log.actor").dumps("2001")
            with self.app.test_request_context(headers={"X-Log-Actor": actor}):
                statistics = load_exam_statistics(1)
                repeated = load_exam_statistics(1)

        expected = {
            "exam_id": "1",
            "enrolled_count": 3,
            "present_count": 2,
            "complete_pdf_count": 3,
            "missing_pages_pdf_count": 1,
            "corrected_sheet_count": 2,
            "unavailable_sources": [],
        }
        self.assertEqual(statistics, expected)
        self.assertEqual(repeated, expected)
        self.assertEqual(len(requests), 6)
        self.assertEqual([event["server"] for event in log_events], ["exam_presence", "correction", "grades"] * 2)
        self.assertTrue(all(event["user_id"] == "2001" and event["resource"] == {"type": "exam", "id": "1"}
                            for event in log_events))
        headers = {request.full_url.rsplit("/", 1)[-1]: request.get_header("Authorization") for request in requests[:3]}
        self.assertEqual(headers["presence-stats"], "Bearer presence-secret")
        self.assertEqual(headers["grade-stats"], "Bearer grades-secret")
        correction_token = headers["scan-stats"].removeprefix("Bearer ")
        self.assertEqual(
            URLSafeTimedSerializer(
                "correction-secret", salt="correction.administrator",
            ).loads(correction_token, max_age=60),
            "1",
        )

    def test_exam_statistics_marks_an_unavailable_source_without_faking_zero(self):
        self.schedule_exam()
        self.app.config.update(
            EXAM_PRESENCE_URL="http://presence.test",
            EXAM_PRESENCE_PROXY_SECRET="presence-secret",
            CORRECTION_URL="http://correction.test",
            CORRECTION_PROXY_SECRET="correction-secret",
            GRADES_URL="http://grades.test",
            GRADES_CORRECTION_SECRET="grades-secret",
        )

        def service_reply(outgoing, timeout):
            response = io.BytesIO(b'{"present_count":1}')
            response.status = 503 if "scan-stats" in outgoing.full_url else 200
            response.geturl = lambda: outgoing.full_url
            if "grade-stats" in outgoing.full_url:
                response = io.BytesIO(b'{"corrected_sheet_count":1}')
                response.status = 200
                response.geturl = lambda: outgoing.full_url
            return response

        with patch("as_app.urlopen", side_effect=service_reply):
            with self.app.app_context():
                statistics = load_exam_statistics(1)

        self.assertEqual(statistics["enrolled_count"], 0)
        self.assertEqual(statistics["present_count"], 1)
        self.assertIsNone(statistics["complete_pdf_count"])
        self.assertIsNone(statistics["missing_pages_pdf_count"])
        self.assertEqual(statistics["corrected_sheet_count"], 1)
        self.assertEqual(statistics["unavailable_sources"], ["correction"])

    def test_exam_statistics_reject_boolean_exam_id(self):
        self.schedule_exam()
        with self.app.app_context():
            with self.assertRaisesRegex(ValueError, "invalid_exam_id"):
                load_exam_statistics(True)

    def test_dashboard_lists_each_exam_and_marks_an_unavailable_source(self):
        self.schedule_exam()
        self.schedule_exam()
        self.schedule_exam()
        with self.app.extensions["admin_session_factory"].begin() as session:
            session.add_all(
                Enrollment(exam_id=1, student_id=student_id)
                for student_id in (101, 102, 103)
            )
        self.app.config.update(
            EXAM_PRESENCE_URL="http://presence.test", EXAM_PRESENCE_PROXY_SECRET="presence-secret",
            CORRECTION_URL="http://correction.test", CORRECTION_PROXY_SECRET="correction-secret",
            GRADES_URL="http://grades.test", GRADES_CORRECTION_SECRET="grades-secret", LOG_SERVICE_SECRET=None,
        )
        responses = {
            "presence-stats": {"1": {"present_count": 2}},
            "scan-stats": {"1": {"complete_pdf_count": 1, "missing_pages_pdf_count": 1}},
            "grade-stats": {"1": {"corrected_sheet_count": 1}},
        }

        def reply(outgoing, timeout):
            endpoint = outgoing.full_url.rsplit("/", 1)[-1]
            response = io.BytesIO(json.dumps(responses[endpoint]).encode())
            response.status = 200
            response.geturl = lambda: outgoing.full_url
            return response

        with patch("as_app.urlopen", side_effect=reply) as fetch:
            response = self.client.get("/dashboard", headers={"X-Forwarded-Prefix": "/admin"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual([call.args[0].full_url for call in fetch.call_args_list], [
            "http://presence.test/internal/exams/presence-stats",
            "http://correction.test/internal/exams/scan-stats",
            "http://grades.test/internal/exams/grade-stats",
        ])
        self.assertIn('href="/admin/dashboard"', response.text)
        rows = {
            exam_id: re.search(
                rf'<tr data-exam-id="{exam_id}">(.*?)</tr>',
                response.text,
                re.DOTALL,
            ).group(1)
            for exam_id in (1, 2, 3)
        }
        for exam_id, expected in (
            (1, ["3", "2", "1", "1", "1"]),
            (2, ["0", "0", "0", "0", "0"]),
            (3, ["0", "0", "0", "0", "0"]),
        ):
            with self.subTest(exam_id=exam_id):
                cells = re.findall(
                    r'<td data-metric="[^"]+">(.*?)</td>',
                    rows[exam_id],
                    re.DOTALL,
                )
                values = [
                    re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", cell)).strip()
                    for cell in cells
                ]
                self.assertEqual(values, expected)

        def failed_presence(outgoing, timeout):
            if outgoing.full_url.endswith("/presence-stats"):
                raise TimeoutError("presence unavailable")
            return reply(outgoing, timeout)

        with patch("as_app.urlopen", side_effect=failed_presence) as fetch:
            response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(response.text.count('<span class="statistics-unavailable">Indisponível</span>'), 3)
        self.assertRegex(response.text, r'data-metric="complete_pdf_count">\s*1\s*</td>')

    def test_internal_student_enrollments_include_only_the_students_exams(self):
        student_id = 2**63 - 1
        earlier_exam = datetime(2026, 1, 15, 10)
        later_exam = datetime(2030, 7, 15, 9)
        session_factory = self.app.extensions["admin_session_factory"]
        with session_factory.begin() as session:
            for exam_id, course_id, starts_at in (
                (1, 8, later_exam),
                (2, 9, earlier_exam),
                (3, 10, later_exam),
                (4, 9, later_exam),
            ):
                session.add(Exam(
                    id=exam_id, course_id=course_id, course=TEST_COURSES[course_id],
                    date=starts_at, enrollment_deadline=starts_at - timedelta(hours=1), end_date=starts_at + timedelta(hours=2), close_attendance_date=starts_at + timedelta(minutes=150), **TEST_QUESTION_GRADES,
                ))
            session.flush()
            session.add_all([
                Enrollment(exam_id=1, student_id=student_id),
                Enrollment(exam_id=2, student_id=student_id),
                Enrollment(exam_id=3, student_id=student_id),
                Enrollment(exam_id=1, student_id=12),
                Enrollment(exam_id=4, student_id=12),
            ])

        headers = self.student_exams_headers(student_id)
        response = self.client.get(f"/internal/students/{student_id}/enrollments", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), [
            {"exam_id": exam_id, "exam_date": starts_at, "course_id": course_id, "course_name": course}
            for exam_id, starts_at, course_id, course in (
                ("2", "2026-01-15T10:00:00+00:00", "9", "Português"),
                ("1", "2030-07-15T09:00:00+01:00", "8", "Matemática A"),
                ("3", "2030-07-15T09:00:00+01:00", "10", "Databases"),
            )
        ])

        page = self.client.get("/internal/student-exams?student_id=12", headers={
            **headers, "X-Forwarded-Prefix": "/portal/admin",
        })
        self.assertEqual(page.status_code, 200)
        self.assertIn("Matemática A", page.text)
        self.assertIn("Databases", page.text)
        self.assertEqual(page.text.count("Português"), 1)
        self.assertIn("<h1>Área do aluno</h1>", page.text)
        self.assertIn("2030-07-15 09:00", page.text)
        self.assertIn('href="/portal/grades/results">Consultar resultados</a>', page.text)
        self.assertIn('action="/portal/logout"', page.text)
        self.assertNotIn("Inscrições de alunos", page.text)
        self.assertNotIn("fomantic-ui", page.text)
        self.assertEqual(
            self.client.get("/internal/students/12/enrollments", headers=headers).status_code, 403,
        )

    def test_internal_student_enrollments_distinguish_empty_list_from_invalid_id(self):
        headers = self.student_exams_headers(12)
        response = self.client.get("/internal/students/12/enrollments", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), [])
        page = self.client.get("/internal/student-exams", headers=headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Ainda não estás inscrito em nenhuma prova.", page.text)

        for student_id in (0, -1, 2**63):
            with self.subTest(student_id=student_id):
                response = self.client.get(f"/internal/students/{student_id}/enrollments")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json(), {"error": "invalid_student_id"})

    def test_student_exams_reject_missing_invalid_or_expired_identity(self):
        self.app.config["ADMIN_PROXY_SECRET"] = "test-admin-secret"
        self.client.environ_base["HTTP_AUTHORIZATION"] = "Bearer test-admin-secret"
        with patch("itsdangerous.timed.time.time", return_value=1):
            expired = self.student_exams_headers(12)
        for headers in ({}, {"Authorization": "Bearer invalid"}, expired, self.student_exams_headers(0)):
            with self.subTest(headers=headers):
                for path in ("/internal/student-exams", "/internal/students/12/enrollments"):
                    response = self.client.get(path, headers=headers)
                    self.assertEqual(response.status_code, 403)

    def test_internal_enrollment_checks_the_requested_exam_and_student(self):
        exam_id = self.schedule_exam()
        student_id = 2**63 - 1
        self.assertEqual(self.client.post(f"/exams/{exam_id}/enroll", data={
            "file": (io.BytesIO(f"student_id\n{student_id}\n".encode()), "students.csv"),
        }).status_code, 302)
        session_factory = self.app.extensions["admin_session_factory"]
        with session_factory.begin() as session:
            session.add(Exam(
                id=2, date=self.exam_start, course_id=9, course="Português", enrollment_deadline=self.enrollment_deadline, end_date=self.exam_start + timedelta(hours=2), close_attendance_date=self.exam_start + timedelta(minutes=150),
                **TEST_QUESTION_GRADES,
            ))

        for requested_exam, requested_student, expected in (
            (exam_id, student_id, True),
            (exam_id, 10, False),
            (2, student_id, False),
        ):
            with self.subTest(exam_id=requested_exam, student_id=requested_student):
                response = self.presence_client.get(f"/internal/exams/{requested_exam}/enrollments/{requested_student}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()["enrolled"], expected)
                self.assertEqual(datetime.fromisoformat(response.json["close_attendance_date"]).replace(tzinfo=None), self.exam_start + timedelta(minutes=150))

    def test_internal_enrollment_distinguishes_invalid_ids_and_missing_exams(self):
        exam_id = self.schedule_exam()
        for requested_exam, requested_student, status, error in (
            (999, 10, 404, "exam_not_found"),
            (-1, 10, 404, "exam_not_found"),
            (0, 10, 404, "exam_not_found"),
            (2**63, 10, 404, "exam_not_found"),
            (exam_id, -1, 400, "invalid_student_id"),
            (exam_id, 0, 400, "invalid_student_id"),
            (exam_id, 2**63, 400, "invalid_student_id"),
        ):
            with self.subTest(exam_id=requested_exam, student_id=requested_student):
                response = self.presence_client.get(f"/internal/exams/{requested_exam}/enrollments/{requested_student}")
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.get_json(), {"error": error})

    def test_internal_sheet_validation_compares_the_exam_returned_by_printing(self):
        exam_id = self.schedule_exam()
        sheet_id = 2**63 - 1
        rpc = self.default_proxy.__enter__.return_value
        rpc.get_sheet_exam.return_value = {"sheet_id": str(sheet_id), "exam_id": str(exam_id), "course_id": "7"}
        route = f"/internal/exams/{exam_id}/sheets/{sheet_id}"
        with patch("as_app.record_service_event") as record_event:
            response = self.presence_client.get(route)
        record_event.assert_called_once_with(
            "printing",
            "POST",
            "/RPC2",
            resource={"type": "sheet", "id": str(sheet_id)},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"sheet_id": str(sheet_id), "exam_id": str(exam_id), "course_id": "7"})
        rpc.get_sheet_exam.assert_called_once_with(str(sheet_id))

        rpc.get_sheet_exam.return_value["exam_id"] = "2"
        mismatch = self.presence_client.get(route)
        self.assertEqual(mismatch.status_code, 422)
        self.assertEqual(mismatch.get_json(), {"error": "sheet_exam_mismatch"})

        rpc.get_sheet_exam.return_value.update(exam_id=str(exam_id), course_id="8")
        mismatch = self.presence_client.get(route)
        self.assertEqual(mismatch.status_code, 422)
        self.assertEqual(mismatch.get_json(), {"error": "sheet_course_mismatch"})

    def test_internal_sheet_validation_rejects_bad_ids_before_calling_printing(self):
        exam_id = self.schedule_exam()
        for requested_exam, sheet_id, status, error in (
            (999, 12, 404, "exam_not_found"),
            (2**63, 12, 404, "exam_not_found"),
            (exam_id, -1, 400, "invalid_sheet_id"),
            (exam_id, 2**63, 400, "invalid_sheet_id"),
        ):
            with self.subTest(exam_id=requested_exam, sheet_id=sheet_id):
                response = self.presence_client.get(f"/internal/exams/{requested_exam}/sheets/{sheet_id}")
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.get_json(), {"error": error})
        self.default_proxy.__enter__.assert_not_called()

    def test_internal_sheet_validation_distinguishes_missing_sheets_from_failed_lookups(self):
        exam_id = self.schedule_exam()
        route = f"/internal/exams/{exam_id}/sheets/12"
        rpc = self.default_proxy.__enter__.return_value
        for failure, status, error in (
            (Fault(2, "Resolution sheet not found."), 404, "sheet_not_found"),
            (TimeoutError("Printing Service timed out"), 503, "printing_unavailable"),
        ):
            with self.subTest(failure=failure):
                rpc.get_sheet_exam.side_effect = failure
                response = self.presence_client.get(route)
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.get_json(), {"error": error})

        rpc.get_sheet_exam.side_effect = None
        for payload in (
            {"sheet_id": "13", "exam_id": str(exam_id)},
            {"sheet_id": "12", "exam_id": str(2**63)},
        ):
            with self.subTest(payload=payload):
                rpc.get_sheet_exam.return_value = payload
                response = self.presence_client.get(route)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.get_json(), {"error": "printing_unavailable"})

    '''
        Verify that a malformed exam date displays a validation message.
    '''
    def test_rejects_invalid_exam_date(self):
        response = self.client.post(
            "/exams/schedule",
            data={"course_id": "7", "date": "not-a-date"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("Indica uma data e hora válidas para o exame.".encode(), response.data)

    '''
        Verify that a valid CSV enrolls both students and shows their exam and
        enrollment count on the confirmation page.
    '''
    def test_bulk_enrollment_is_listed(self):
        exam_id = self.schedule_exam()
        response = self.client.post(
            f"/exams/{exam_id}/enroll",
            data={"file": (io.BytesIO(b"student_id\n10\n20\n"), "students.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"2 alunos inscritos com sucesso", response.data)
        self.assertEqual(response.request.path, "/enrollments/success")
        self.assertEqual(response.request.args.get("count"), "2")
        self.assertNotIn("Set-Cookie", response.history[0].headers)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertIn(b"Algorithms", response.data)
        self.assertIn(b">10<", response.data)
        self.assertIn(b">20<", response.data)

    def test_quick_enrollment_uses_the_exams_course_and_skips_existing_students(self):
        exam_id = self.schedule_exam()
        route = f"/exams/{exam_id}/enroll"
        page = self.client.get(route)
        self.assertIn('value="enroll_course">Inscrever alunos</button>', page.text)
        self.assertIn(">Importar CSV</button>", page.text)
        with self.app.extensions["admin_session_factory"].begin() as session:
            session.add(Enrollment(exam_id=exam_id, student_id=10))

        self.app.config.update(ADMIN_PROXY_SECRET="test-admin-secret", PROXY_URL="http://proxy.test")
        self.client.environ_base["HTTP_AUTHORIZATION"] = "Bearer test-admin-secret"
        url = "http://proxy.test/internal/user/students?course_id=7"

        def respond(outgoing, **kwargs):
            self.assertEqual(outgoing.full_url, url)
            self.assertEqual(outgoing.get_method(), "GET")
            self.assertEqual(outgoing.get_header("Authorization"), "Bearer test-admin-secret")
            result = io.BytesIO(b'["10","20"]')
            result.status = 200
            result.geturl = lambda: url
            return result

        with patch("as_app.urlopen", side_effect=respond) as lookup:
            form = {"action": "enroll_course", "course_id": "8", "student_id": "99"}
            first = self.client.post(route, data=form, follow_redirects=True)
            again = self.client.post(route, data=form, follow_redirects=True)
        self.assertEqual(lookup.call_count, 2)
        self.eligibility.assert_not_called()
        self.default_proxy.assert_not_called()
        self.assertIn("1 aluno inscrito com sucesso.", first.text)
        self.assertIn("Sem novas inscrições para este exame.", again.text)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertEqual(session.scalars(select(Enrollment.student_id).order_by(Enrollment.student_id)).all(), [10, 20])

    def test_quick_enrollment_rechecks_the_deadline_and_leaves_existing_data_on_lookup_failure(self):
        exam_id = self.schedule_exam()
        route = f"/exams/{exam_id}/enroll"
        before_deadline = self.enrollment_deadline - timedelta(minutes=1)
        form = {"action": "enroll_course"}
        with patch("as_app.exam_now", return_value=self.enrollment_deadline), patch("as_app.load_course_student_ids") as lookup:
            self.assertEqual(self.client.post(route, data=form).status_code, 409)
            lookup.assert_not_called()
        with (
            patch("as_app.exam_now", side_effect=[before_deadline, self.enrollment_deadline]),
            patch("as_app.load_course_student_ids", return_value=[10]),
        ):
            response = self.client.post(route, data=form)
        self.assertEqual(response.status_code, 409)
        self.assertNotIn('value="enroll_course"', response.text)

        with patch("as_app.request_proxy_json", return_value=["10", "invalid"]):
            unavailable = self.client.post(route, data=form)
        self.assertEqual(unavailable.status_code, 503)
        self.assertIn("Não foi possível obter os alunos da disciplina.", unavailable.text)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertIsNone(session.scalar(select(Enrollment.student_id)))

    '''
        Verify that scheduling in the past preserves the submitted form,
        displays an error, and leaves the exam database empty.
    '''
    def test_past_exam_date_is_rejected_without_saving(self):
        now = datetime(2030, 1, 15, 8)
        past_date = (now - timedelta(days=1)).isoformat(timespec="minutes")
        with patch("as_app.exam_now", return_value=now):
            response = self.client.post(
                "/exams/schedule",
                data={**self.exam_form, "date": past_date},
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Location", response.headers)
        self.assertIn(b"Escolhe uma data e hora futuras para o exame.", response.data)
        self.assertIn(b'<option value="7" selected>Algorithms</option>', response.data)
        self.assertIn(f'value="{past_date}"'.encode(), response.data)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertIsNone(session.scalar(select(Exam.id)))

    '''
        Verify that today's date is accepted and persisted before redirecting to confirmation.
    '''
    def test_exam_can_be_scheduled_for_today(self):
        now = datetime(2030, 1, 15, 8)
        with patch("as_app.exam_now", return_value=now):
            response = self.client.post(
                "/exams/schedule",
                data={**self.exam_form, "date": "2030-01-15T10:00", "enrollment_deadline": "2030-01-15T09:00"},
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/exams/success")
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertEqual(session.get(Exam, 1).date, datetime(2030, 1, 15, 10))

    def test_schedule_rejects_invalid_times_and_deadlines(self):
        now = datetime(2030, 1, 15, 8)
        form = {**self.exam_form, "date": "2030-01-15T10:00", "enrollment_deadline": "2030-01-15T09:00"}
        invalid_exam_date = "Indica uma data e hora válidas para o exame."
        invalid_deadline = "Indica uma data e hora válidas para o fecho das inscrições."
        deadline_order = "O prazo de inscrição tem de ser anterior ao início do exame."
        local_time_error = "Escolhe uma hora válida e inequívoca na hora de Portugal continental."
        cases = (
            ({"date": "2030-01-15"}, invalid_exam_date),
            ({"date": "2030-01-15T25:00"}, invalid_exam_date),
            ({"date": "2030-01-15T07:59"}, "Escolhe uma data e hora futuras para o exame."),
            ({"enrollment_deadline": ""}, invalid_deadline),
            ({"enrollment_deadline": "2030-01-15T09:00+00:00"}, invalid_deadline),
            ({"enrollment_deadline": "2030-01-15T10:00"}, deadline_order),
            ({"enrollment_deadline": "2030-01-16T09:00"}, deadline_order),
            ({"date": "2030-03-31T01:30"}, local_time_error),
            ({"date": "2030-10-27T01:30"}, local_time_error),
        )
        with patch("as_app.exam_now", return_value=now):
            for changes, message in cases:
                with self.subTest(changes=changes):
                    response = self.client.post("/exams/schedule", data={**form, **changes})
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(message, response.text)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertIsNone(session.scalar(select(Exam.id)))

    def test_enrollment_closes_at_the_deadline_and_rechecks_before_saving(self):
        exam_id = self.schedule_exam()
        before_deadline = self.enrollment_deadline - timedelta(minutes=1)
        url = f"/exams/{exam_id}/enroll"

        def enroll(student_id):
            return self.client.post(url, data={
                "file": (io.BytesIO(f"student_id\n{student_id}\n".encode()), "students.csv"),
            })

        with patch("as_app.exam_now", return_value=before_deadline):
            self.assertIn(f'href="{url}"', self.client.get("/exams").text)
            self.assertEqual(enroll(10).status_code, 302)
        with patch("as_app.exam_now", return_value=self.enrollment_deadline):
            self.assertNotIn(f'href="{url}"', self.client.get("/exams").text)
            self.assertEqual(self.client.get(url).status_code, 409)
            self.assertEqual(enroll(20).status_code, 409)
        with patch("as_app.exam_now", side_effect=[before_deadline, self.enrollment_deadline]):
            response = enroll(30)
            self.assertEqual(response.status_code, 409)
            self.assertNotIn('name="file"', response.text)

        with self.app.extensions["admin_session_factory"]() as session:
            self.assertEqual(session.scalars(select(Enrollment.student_id)).all(), [10])

    def test_ineligible_csv_reports_all_affected_lines_and_preserves_enrollments(self):
        exam_id = self.schedule_exam()
        route = f"/exams/{exam_id}/enroll"
        self.assertEqual(self.client.post(route, data={
            "file": (io.BytesIO(b"student_id\n99\n"), "students.csv"),
        }).status_code, 302)
        self.eligibility.side_effect = load_student_eligibility
        self.app.config.update(ADMIN_PROXY_SECRET="test-admin-secret", PROXY_URL="http://proxy.test/")
        self.client.environ_base["HTTP_AUTHORIZATION"] = "Bearer test-admin-secret"
        proxy_url = "http://proxy.test/internal/user/eligibility"
        results = [
            {"user_id": "10", "status": "eligible"},
            {"user_id": "5", "status": "missing_role"},
            {"user_id": "15", "status": "missing_course"},
            {"user_id": "99999", "status": "unknown_user"},
        ]
        upstream = io.BytesIO(json.dumps(results).encode())
        upstream.status = 200
        upstream.geturl = lambda: proxy_url
        contents = b"student_id,student_name\n010,Ana\n\n5,Eva\n15,Rita\n05,Eva\n99999,Desconhecido\n"
        with patch("as_app.urlopen", return_value=upstream) as lookup:
            response = self.client.post(route, data={
                "file": (io.BytesIO(contents), "students.csv"),
            })

        self.assertEqual(response.status_code, 422)
        self.assertIn("Inscrição recusada: <strong>4 linhas com erros.</strong>", response.text)
        self.assertNotIn("A conta não tem o papel de aluno.", response.text)
        self.assertEqual(self.read_error_report(response), [
            ["linha", "student_id", "motivo"],
            ["4", "5", "A conta não tem o papel de aluno."],
            ["5", "15", "O aluno não está associado à disciplina do exame."],
            ["6", "5", "A conta não tem o papel de aluno."],
            ["7", "99999", "A conta não existe."],
        ])
        self.assertIn('name="file"', response.text)
        lookup.assert_called_once()
        request = lookup.call_args.args[0]
        self.assertEqual((request.get_method(), request.full_url), ("POST", proxy_url))
        self.assertEqual(request.get_header("Authorization"), "Bearer test-admin-secret")
        self.assertEqual(json.loads(request.data), {
            "course_id": "7", "role": "Student", "user_ids": ["10", "5", "15", "99999"],
        })
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertEqual(session.scalars(select(Enrollment.student_id)).all(), [99])

    def test_ineligible_csv_downloads_all_errors_without_listing_them_on_page(self):
        exam_id = self.schedule_exam()
        self.eligibility.side_effect = lambda course_id, student_ids: dict.fromkeys(student_ids, "unknown_user")
        for size in (1, 800, 2000):
            with self.subTest(size=size):
                contents = "student_id\n" + "".join(f"{identifier}\n" for identifier in range(1, size + 1))
                response = self.client.post(f"/exams/{exam_id}/enroll", data={
                    "file": (io.BytesIO(contents.encode()), "students.csv"),
                })

                wording = "linha com erros" if size == 1 else "linhas com erros"
                self.assertEqual(response.status_code, 422)
                self.assertIn(f"Inscrição recusada: <strong>{size} {wording}.</strong>", response.text)
                self.assertNotIn("A conta não existe.", response.text)
                expected_rows = [["linha", "student_id", "motivo"]] + [
                    [str(identifier + 1), str(identifier), "A conta não existe."]
                    for identifier in range(1, size + 1)
                ]
                self.assertEqual(self.read_error_report(response), expected_rows)

        with self.app.extensions["admin_session_factory"]() as session:
            self.assertIsNone(session.scalar(select(Enrollment.student_id)))

    def test_csv_eligibility_lookup_failure_returns_form_without_writes(self):
        exam_id = self.schedule_exam()
        route = f"/exams/{exam_id}/enroll"
        self.eligibility.side_effect = load_student_eligibility
        self.app.config.update(ADMIN_PROXY_SECRET="test-admin-secret", PROXY_URL="http://proxy.test")
        self.client.environ_base["HTTP_AUTHORIZATION"] = "Bearer test-admin-secret"
        upstream = io.BytesIO(b'[{"user_id":"20","status":"eligible"}]')
        upstream.status = 200
        upstream.geturl = lambda: "http://proxy.test/internal/user/eligibility"
        with patch("as_app.urlopen", side_effect=[TimeoutError("proxy not responding"), upstream]):
            for attempt in range(2):
                response = self.client.post(route, data={
                    "file": (io.BytesIO(b"student_id\n10\n"), "students.csv"),
                })
                self.assertEqual(response.status_code, 503)
                self.assertIn("Não foi possível verificar a elegibilidade dos alunos.", response.text)
                self.assertIn('name="file"', response.text)
                self.assertNotIn("proxy not responding", response.text)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertIsNone(session.scalar(select(Enrollment.student_id)))

    '''
        Verify that repeated student IDs, including equivalent numeric forms,
        are imported once and the confirmation counts only unique students.
    '''
    def test_duplicate_csv_ids_are_imported_once(self):
        exam_id = self.schedule_exam()
        response = self.client.post(
            f"/exams/{exam_id}/enroll",
            data={"file": (io.BytesIO(b"student_id\n10\n010\n20\n20\n"), "students.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.path, "/enrollments/success")
        self.assertEqual(response.request.args.get("count"), "2")
        self.assertIn(b"2 alunos inscritos com sucesso.", response.data)
        self.default_proxy.assert_not_called()
        session_factory = self.app.extensions["admin_session_factory"]
        with session_factory() as session:
            student_ids = session.scalars(
                select(Enrollment.student_id)
                .where(Enrollment.exam_id == exam_id)
                .order_by(Enrollment.student_id)
            ).all()
        self.assertEqual(student_ids, [10, 20])

    '''
        Verify that rows with missing or extra fields report the offending line
        and reject the entire enrollment upload, including earlier valid rows.
    '''
    def test_invalid_csv_field_counts_reject_entire_upload(self):
        exam_id = self.schedule_exam()
        cases = (
            (b"student_id\n,1001\n", 2),
            (b"student_id\n1001\n,1002\n", 3),
            (b"student_id\n1001,unexpected\n", 2),
            (b"student_id,note\n1001,Valid\n1002\n", 3),
        )
        for contents, line_number in cases:
            with self.subTest(contents=contents):
                response = self.client.post(
                    f"/exams/{exam_id}/enroll",
                    data={"file": (io.BytesIO(contents), "students.csv")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Location", response.headers)
                self.assertIn(
                    f"Número de campos inválido na linha {line_number} do CSV.",
                    response.text,
                )
                self.assertIn(b'enctype="multipart/form-data"', response.data)
                with self.app.extensions["admin_session_factory"]() as session:
                    self.assertIsNone(session.scalar(select(Enrollment.student_id)))

    '''
        Verify that an unclosed quoted CSV field reports a format error and saves no students.
    '''
    def test_unclosed_csv_quotes_are_reported_without_saving(self):
        exam_id = self.schedule_exam()
        response = self.client.post(
            f"/exams/{exam_id}/enroll",
            data={"file": (
                io.BytesIO(b'student_id\n1001\n"1002\n'), "students.csv"
            )},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Formato CSV inválido.".encode(), response.data)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertIsNone(session.scalar(select(Enrollment.student_id)))

    '''
        Verify that enrollment accepts the student_identifier alias, blank lines,
        extra columns, and quoted commas while saving the correct student IDs.
    '''
    def test_valid_csv_extra_columns_and_quoted_commas_are_supported(self):
        exam_id = self.schedule_exam()
        contents = b'student_identifier,note\n\n1001,"Surname, Name"\n1002,Other\n'
        response = self.client.post(
            f"/exams/{exam_id}/enroll",
            data={"file": (io.BytesIO(contents), "students.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"2 alunos inscritos com sucesso", response.data)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertEqual(
                session.scalars(select(Enrollment.student_id).order_by(Enrollment.student_id)).all(),
                [1001, 1002],
            )

    '''
        Verify that existing enrollments and repeated CSV IDs are skipped while
        new students are imported and only new enrollments are counted.
    '''
    def test_existing_enrollments_are_skipped_while_new_students_are_imported(self):
        exam_id = self.schedule_exam()
        self.client.post(
            f"/exams/{exam_id}/enroll",
            data={"file": (io.BytesIO(b"student_id\n10\n"), "students.csv")},
            content_type="multipart/form-data",
        )
        response = self.client.post(
            f"/exams/{exam_id}/enroll",
            data={"file": (io.BytesIO(b"student_id\n20\n10\n20\n010\n"), "students.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.path, "/enrollments/success")
        self.assertEqual(response.request.args.get("count"), "1")
        self.assertIn(b"1 aluno inscrito com sucesso.", response.data)
        self.default_proxy.assert_not_called()
        session_factory = self.app.extensions["admin_session_factory"]
        with session_factory() as session:
            student_ids = session.scalars(
                select(Enrollment.student_id)
                .where(Enrollment.exam_id == exam_id)
                .order_by(Enrollment.student_id)
            ).all()
        self.assertEqual(student_ids, [10, 20])

    '''
        Verify that uploading only existing students is a successful no-op with
        a repeatable zero-enrollment message and no printing calls.
    '''
    def test_upload_with_only_existing_students_reports_no_new_enrollments(self):
        exam_id = self.schedule_exam()
        self.client.post(
            f"/exams/{exam_id}/enroll",
            data={"file": (io.BytesIO(b"student_id\n10\n20\n"), "students.csv")},
            content_type="multipart/form-data",
        )

        response = self.client.post(
            f"/exams/{exam_id}/enroll",
            data={"file": (io.BytesIO(b"student_id\n10\n010\n20\n20\n"), "students.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.history[0].status_code, 302)
        self.assertEqual(response.request.path, "/enrollments/success")
        self.assertEqual(response.request.args.get("count"), "0")
        self.assertNotIn("Set-Cookie", response.history[0].headers)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertIn("A importação terminou sem novas inscrições.".encode(), response.data)
        self.assertNotIn(b'class="message error"', response.data)
        refreshed = self.client.get(response.request.full_path)
        self.assertIn("A importação terminou sem novas inscrições.".encode(), refreshed.data)
        self.default_proxy.assert_not_called()
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertEqual(
                session.scalars(select(Enrollment.student_id).order_by(Enrollment.student_id)).all(),
                [10, 20],
            )

    '''
        Verify that a student already enrolled in another exam can still be
        imported into the selected exam without duplicating their CSV entries.
    '''
    def test_existing_enrollments_in_another_exam_do_not_skip_students(self):
        first_exam_id = self.schedule_exam()
        with self.app.extensions["admin_session_factory"].begin() as session:
            session.add(Enrollment(exam_id=first_exam_id, student_id=10))
        response = self.client.post(
            "/exams/schedule",
            data={**self.exam_form, "course_id": "10"},
        )
        self.assertEqual(response.status_code, 302)

        response = self.client.post(
            "/exams/2/enroll",
            data={"file": (io.BytesIO(b"student_id\n10\n10\n20\n"), "students.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.args.get("count"), "2")
        self.assertIn(b"2 alunos inscritos com sucesso.", response.data)
        with self.app.extensions["admin_session_factory"]() as session:
            enrollments = session.execute(
                select(Enrollment.exam_id, Enrollment.student_id)
                .order_by(Enrollment.exam_id, Enrollment.student_id)
            ).all()
        self.assertEqual(enrollments, [(first_exam_id, 10), (2, 10), (2, 20)])

    '''
        Verify that printing sends exam details and decimal student IDs to the
        configured XML-RPC service and shows a refreshable confirmation.
    '''
    def test_printing_order_calls_xmlrpc_contract(self):
        exam_id = self.schedule_exam()
        self.client.post(
            f"/exams/{exam_id}/enroll",
            data={"file": (io.BytesIO(b"student_id\n10\n20\n"), "students.csv")},
            content_type="multipart/form-data",
        )
        proxy = MagicMock()
        proxy.__enter__.return_value.print_exam.return_value = "Queued"
        with (
            patch("as_app.ServerProxy", return_value=proxy) as server_proxy,
            patch("as_app.record_service_event") as record_event,
        ):
            response = self.client.post(
                f"/exams/{exam_id}/order-printing",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("Pedido de impressão enviado com sucesso.".encode(), response.data)
        self.assertEqual(response.request.path, "/exams/printing/success")
        self.assertNotIn("Set-Cookie", response.history[0].headers)
        self.assertNotIn("Set-Cookie", response.headers)
        refreshed = self.client.get(response.request.path)
        self.assertEqual(refreshed.status_code, 200)
        self.assertIn("Pedido de impressão enviado com sucesso.".encode(), refreshed.data)
        server_proxy.assert_called_once_with("http://printing.test:5003", transport=ANY)
        proxy.__enter__.return_value.print_exam.assert_called_once_with(
            str(exam_id), self.exam_date.isoformat(), TEST_PRINTING_COURSE, ["10", "20"]
        )
        record_event.assert_called_once_with(
            "printing",
            "POST",
            "/RPC2",
            resource={"type": "exam", "id": str(exam_id)},
        )

    def test_log_event_uses_the_log_service_and_only_the_five_fields(self):
        response = io.BytesIO(b'{"event_id":"9"}')
        response.status = 201
        self.app.config.update(
            LOG_SERVICE_URL="http://log.test/",
            LOG_SERVICE_SECRET="test-log-secret",
        )

        with (
            self.app.app_context(),
            patch("as_app.urlopen", return_value=response) as post,
        ):
            record_service_event(
                "printing",
                "POST",
                "/RPC2",
                resource={"type": "exam", "id": "42"},
            )

        sent_request = post.call_args.args[0]
        self.assertEqual(sent_request.full_url, "http://log.test/internal/events")
        self.assertEqual(sent_request.get_method(), "POST")
        self.assertEqual(
            sent_request.unredirected_hdrs.get("Authorization"),
            "Bearer test-log-secret",
        )
        self.assertEqual(json.loads(sent_request.data), {
            "client": "admin",
            "server": "printing",
            "endpoint": {"method": "POST", "path": "/RPC2"},
            "user_id": None,
            "resource": {"type": "exam", "id": "42"},
        })

    '''
        Verify with the real XML-RPC encoder that large exam and student IDs
        are sent as decimal strings, including the largest signed 64-bit value.
    '''
    def test_printing_order_supports_64bit_identifiers(self):
        exam_id = 2**63 - 1
        student_ids = [2**31, 2**63 - 1]
        session_factory = self.app.extensions["admin_session_factory"]
        with session_factory.begin() as session:
            session.add(Exam(
                id=exam_id, date=self.exam_start, course_id=7, course="Algorithms", enrollment_deadline=self.enrollment_deadline, end_date=self.exam_start + timedelta(hours=2), close_attendance_date=self.exam_start + timedelta(minutes=150),
                **TEST_QUESTION_GRADES,
            ))
            session.flush()
            session.add_all(
                Enrollment(exam_id=exam_id, student_id=student_id)
                for student_id in student_ids
            )

        def serialize_request(*args):
            dumps(args, methodname="print_exam")
            return "Queued"

        proxy = MagicMock()
        proxy.__enter__.return_value.print_exam.side_effect = serialize_request
        with patch("as_app.ServerProxy", return_value=proxy):
            response = self.client.post(
                f"/exams/{exam_id}/order-printing", follow_redirects=True
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("Pedido de impressão enviado com sucesso.".encode(), response.data)
        proxy.__enter__.return_value.print_exam.assert_called_once_with(
            str(exam_id), self.exam_date.isoformat(), TEST_PRINTING_COURSE,
            [str(student_id) for student_id in student_ids],
        )

    '''
        Verify that both XML-RPC transports create the appropriate HTTP or HTTPS
        connection with the configured timeout.
    '''
    def test_printing_transport_supports_http_and_https_with_a_timeout(self):
        for transport_type, connection_type in (
            (TimeoutTransport, HTTPConnection),
            (TimeoutSafeTransport, HTTPSConnection),
        ):
            with self.subTest(transport=transport_type.__name__):
                transport = transport_type(0.1)
                connection = transport.make_connection("printing.test")
                try:
                    self.assertIsInstance(connection, connection_type)
                    self.assertEqual(connection.timeout, 0.1)
                finally:
                    transport.close()

    '''
        Verify against an unresponsive HTTP server that enrollment makes no
        printing call, while an explicit order times out promptly and reports an error.
    '''
    def test_enrollment_ignores_printing_and_explicit_printing_order_times_out(self):
        release = threading.Event()

        class UnresponsivePrinting(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                release.wait(5)
                self.close_connection = True

        server = ThreadingHTTPServer(("127.0.0.1", 0), UnresponsivePrinting)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        self.app.config.update(
            PRINTING_RPC_URL=f"http://127.0.0.1:{server.server_port}",
            PRINTING_RPC_TIMEOUT=0.1,
        )
        exam_id = self.schedule_exam()
        try:
            with patch("as_app.ServerProxy", wraps=ServerProxy) as server_proxy:
                started = monotonic()
                response = self.client.post(f"/exams/{exam_id}/enroll", data={
                    "file": (io.BytesIO(b"student_id\n10\n"), "students.csv"),
                })
                self.assertLess(monotonic() - started, 2)
                self.assertEqual(response.status_code, 302)
                server_proxy.assert_not_called()
                confirmation = self.client.get(response.headers["Location"])
                self.assertIn(b"1 aluno inscrito com sucesso.", confirmation.data)
                self.assertNotIn(b'class="message error"', confirmation.data)
                with self.app.extensions["admin_session_factory"]() as session:
                    self.assertEqual(session.scalars(select(Enrollment.student_id)).all(), [10])

                started = monotonic()
                response = self.client.post(f"/exams/{exam_id}/order-printing")
                self.assertLess(monotonic() - started, 2)
                self.assertEqual(response.status_code, 200)
                self.assertIn("O serviço de impressão está indisponível.".encode(), response.data)
                self.assertNotIn("Location", response.headers)
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            server_thread.join()

    '''
        Verify that a student ID above SQLite's signed 64-bit limit rejects
        the entire upload, including an earlier valid student.
    '''
    def test_enrollment_rejects_ids_outside_sqlite_range_atomically(self):
        exam_id = self.schedule_exam()
        contents = f"student_id\n10\n{2**63}\n".encode()
        response = self.client.post(
            f"/exams/{exam_id}/enroll",
            data={"file": (io.BytesIO(contents), "students.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"inteiros positivos de 64 bits", response.data)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertIsNone(session.scalar(select(Enrollment.student_id)))

    '''
        Verify that a printing network failure displays an error without
        redirecting to success.
    '''
    def test_printing_failure_is_reported(self):
        exam_id = self.schedule_exam()
        self.client.post(
            f"/exams/{exam_id}/enroll",
            data={"file": (io.BytesIO(b"student_id\n10\n"), "students.csv")},
            content_type="multipart/form-data",
        )
        proxy = MagicMock()
        proxy.__enter__.return_value.print_exam.side_effect = OSError(
            "Printing Service unavailable"
        )
        with patch("as_app.ServerProxy", return_value=proxy):
            response = self.client.post(
                f"/exams/{exam_id}/order-printing",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("O serviço de impressão está indisponível".encode(), response.data)
        self.assertEqual(response.request.path, f"/exams/{exam_id}/order-printing")
        self.assertEqual(response.history, ())
        self.assertNotIn("Set-Cookie", response.headers)

    '''
        Verify that printing an exam with no enrollments reports an error
        without contacting the Printing Service.
    '''
    def test_printing_without_enrollments_is_not_sent(self):
        exam_id = self.schedule_exam()
        with patch("as_app.ServerProxy") as server_proxy:
            response = self.client.post(
                f"/exams/{exam_id}/order-printing",
                follow_redirects=True,
            )

        self.assertIn("Inscreve alunos antes de pedir a impressão".encode(), response.data)
        server_proxy.assert_not_called()

    '''
        Verify that a False XML-RPC result displays rejection rather than a success message.
    '''
    def test_printing_rejection_is_not_reported_as_success(self):
        exam_id = self.schedule_exam()
        self.client.post(
            f"/exams/{exam_id}/enroll",
            data={"file": (io.BytesIO(b"student_id\n10\n"), "students.csv")},
            content_type="multipart/form-data",
        )
        proxy = MagicMock()
        proxy.__enter__.return_value.print_exam.return_value = False
        with patch("as_app.ServerProxy", return_value=proxy):
            response = self.client.post(
                f"/exams/{exam_id}/order-printing",
                follow_redirects=True,
            )

        self.assertIn("O serviço de impressão recusou o pedido".encode(), response.data)
        self.assertNotIn("Pedido de impressão enviado com sucesso".encode(), response.data)

    '''
        Verify that the main pages load or initial success and error messages.
    '''
    def test_pages_do_not_require_a_session_or_display_initial_messages(self):
        self.assertIsNone(self.app.secret_key)
        for path in ("/", "/exams", "/exams/schedule", "/enrollments"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn('<html lang="pt-PT">', response.text)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertNotIn(b'class="message error"', response.data)
                self.assertNotIn(b'class="message success"', response.data)

    '''
        Verify that missing or unknown course IDs preserve the form and
        display specific errors without saving an exam.
    '''
    def test_schedule_errors_preserve_the_form_without_a_session(self):
        for course_id, message in (("", "A disciplina é obrigatória."), ("999", "Seleciona uma disciplina do catálogo.")):
            with self.subTest(course_id=course_id):
                response = self.client.post("/exams/schedule", data={
                    **self.exam_form, "course_id": course_id,
                })
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Location", response.headers)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertIn(message.encode(), response.data)
                self.assertIn(b'<option value="7">Algorithms</option>', response.data)
                self.assertIn(f'value="{self.exam_form["date"]}"'.encode(), response.data)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertIsNone(session.scalar(select(Exam.id)))
        self.assertNotIn(b'class="message error"', self.client.get("/exams/schedule").data)

    def test_schedule_reports_an_unavailable_course_catalog(self):
        self.catalog.side_effect = ValueError("course_catalog_unavailable")
        response = self.client.post("/exams/schedule", data=self.exam_form)
        self.assertEqual(response.status_code, 503)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertIsNone(session.scalar(select(Exam.id)))

    '''
        Verify that invalid uploads, encoding, headers, and student values
        display specific errors without saving enrollments.
    '''
    def test_enrollment_validation_errors_use_specific_messages_without_saving(self):
        exam_id = self.schedule_exam()
        cases = (
            (None, None, b"Seleciona um ficheiro CSV."),
            (b"student_id\n10\n", "students.txt", "Só são aceites ficheiros CSV.".encode()),
            (b"\xff", "students.csv", b"O ficheiro CSV deve estar codificado em UTF-8."),
            (b"wrong_header\n10\n", "students.csv", b"O CSV deve conter uma coluna student_id"),
            (b"student_id,student_id\n10,20\n", "students.csv", "Os nomes das colunas do CSV devem ser únicos.".encode()),
            (b"Student_ID, student_id \n10,20\n", "students.csv", "Os nomes das colunas do CSV devem ser únicos.".encode()),
            (b"student_id,student_identifier\n10,20\n", "students.csv", b"Usa apenas uma coluna de identificadores"),
            (b"student_id,student_identifier\n10,10\n", "students.csv", b"Usa apenas uma coluna de identificadores"),
            (b"student_id,note\n10,Valid\n,Missing\n", "students.csv", b"Falta o identificador do aluno na linha 3 do CSV."),
            (b"student_id\n10\ninvalid\n", "students.csv", "Identificador de aluno inválido na linha 3 do CSV.".encode()),
            (b"student_id\n10\n10\ninvalid\n", "students.csv", "Identificador de aluno inválido na linha 4 do CSV.".encode()),
            (b"student_id\n10\n0\n", "students.csv", b"Os identificadores dos alunos devem ser inteiros positivos de 64 bits (linha 3 do CSV)."),
            (b"student_id\n", "students.csv", "O ficheiro CSV não contém identificadores de alunos.".encode()),
        )
        for contents, filename, message in cases:
            with self.subTest(contents=contents, filename=filename):
                data = {} if contents is None else {"file": (io.BytesIO(contents), filename)}
                response = self.client.post(f"/exams/{exam_id}/enroll", data=data,
                                            content_type="multipart/form-data")
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Location", response.headers)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertIn(message, response.data)
                self.assertIn(b'class="message error" role="alert"', response.data)
                self.assertIn(b"Algorithms", response.data)
                with self.app.extensions["admin_session_factory"]() as session:
                    self.assertIsNone(session.scalar(select(Enrollment.student_id)))
        self.assertNotIn(b'class="message error"', self.client.get(f"/exams/{exam_id}/enroll").data)

    '''
        Verify that an enrollment integrity conflict displays a predefined
        error without exposing database details or redirecting.
    '''
    def test_enrollment_database_conflict_is_reported_without_a_session(self):
        exam_id = self.schedule_exam()
        conflict = IntegrityError("INSERT", {}, RuntimeError("concurrent enrollment"))
        session_factory = self.app.extensions["admin_session_factory"]
        with patch.object(session_factory, "begin", side_effect=conflict):
            response = self.client.post(f"/exams/{exam_id}/enroll", data={
                "file": (io.BytesIO(b"student_id\n10\n"), "students.csv"),
            }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertNotIn("Location", response.headers)
        self.assertIn("Um ou mais alunos já estão inscritos neste exame.".encode(), response.data)
        self.assertNotIn(b"concurrent enrollment", response.data)

    '''
        Verify that confirmation URLs remain repeatable without printing calls
        or database changes, and invalid counts use a generic message.
        Normal listings must not display success or error messages.
    '''
    def test_success_routes_are_repeatable_and_normal_lists_have_no_messages(self):
        cases = (
            ("/exams/success", b"Exame agendado com sucesso."),
            ("/enrollments/success?count=2", b"2 alunos inscritos com sucesso."),
            ("/enrollments/success?count=0", "A importação terminou sem novas inscrições.".encode()),
            ("/exams/printing/success", "Pedido de impressão enviado com sucesso.".encode()),
        )
        with patch("as_app.ServerProxy") as server_proxy:
            for path, message in cases:
                with self.subTest(path=path):
                    for _ in range(2):
                        response = self.client.get(path)
                        self.assertEqual(response.status_code, 200)
                        self.assertIn(message, response.data)
                        self.assertNotIn("Set-Cookie", response.headers)
            server_proxy.assert_not_called()
        for count in (None, "", "invalid", "-1"):
            response = self.client.get("/enrollments/success", query_string={"count": count})
            self.assertIn(b"Alunos inscritos com sucesso.", response.data)
            self.assertNotIn(b"1 aluno inscrito com sucesso.", response.data)
        for path in ("/exams", "/enrollments"):
            response = self.client.get(path)
            self.assertNotIn(b'class="message error"', response.data)
            self.assertNotIn(b'class="message success"', response.data)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertIsNone(session.scalar(select(Exam.id)))
            self.assertIsNone(session.scalar(select(Enrollment.student_id)))

    '''
        Verify that enrollment and printing routes return 404 for missing or
        out-of-range exam IDs without contacting printing.
    '''
    def test_missing_and_out_of_range_exam_ids_return_not_found(self):
        with patch("as_app.ServerProxy") as server_proxy:
            for exam_id in (0, 999, 2**63, 10**30):
                for method, suffix in (("GET", "enroll"), ("POST", "enroll"), ("POST", "order-printing")):
                    with self.subTest(exam_id=exam_id, method=method, suffix=suffix):
                        response = self.client.open(f"/exams/{exam_id}/{suffix}", method=method)
                        self.assertEqual(response.status_code, 404)
                        self.assertIn("Exame não encontrado", response.text)
                        self.assertNotIn("Set-Cookie", response.headers)
            server_proxy.assert_not_called()

    '''
        Verify that SQLite connections enforce foreign keys, reject enrollments
        for missing exams, and delete enrollments when their exam is deleted.
    '''
    def test_foreign_keys_reject_orphaned_enrollments_and_cascade_exam_deletion(self):
        engine = self.app.extensions["admin_engine"]
        with engine.connect() as first, engine.connect() as second:
            for connection in (first, second):
                self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_keys").scalar(), 1)
        session_factory = self.app.extensions["admin_session_factory"]
        with self.assertRaises(IntegrityError):
            with session_factory.begin() as session:
                session.add(Enrollment(exam_id=999, student_id=10))
        exam_id = self.schedule_exam()
        self.assertEqual(self.client.post(f"/exams/{exam_id}/enroll", data={
            "file": (io.BytesIO(b"student_id\n10\n"), "students.csv"),
        }).status_code, 302)
        with engine.begin() as connection:
            connection.execute(Exam.__table__.delete().where(Exam.id == exam_id))
        with session_factory() as session:
            self.assertIsNone(session.scalar(select(Enrollment.student_id)))

    '''
        Verify that XML-RPC faults and HTTP protocol errors display predefined
        messages without internal details, while a None result is accepted as success.
    '''
    def test_printing_rpc_errors_use_messages_and_default_success_is_supported(self):
        exam_id = self.schedule_exam()
        self.client.post(f"/exams/{exam_id}/enroll", data={
            "file": (io.BytesIO(b"student_id\n10\n"), "students.csv"),
        })
        cases = (
            (Fault(1, "internal details"), "O serviço de impressão não conseguiu concluir o pedido.".encode()),
            (ProtocolError("http://printing.test", 503, "internal details", {}), "O serviço de impressão está indisponível.".encode()),
        )
        for error, message in cases:
            with self.subTest(error=type(error).__name__):
                proxy = MagicMock()
                proxy.__enter__.return_value.print_exam.side_effect = error
                with patch("as_app.ServerProxy", return_value=proxy):
                    response = self.client.post(f"/exams/{exam_id}/order-printing")
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Location", response.headers)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertIn(message, response.data)
                self.assertNotIn(b"internal details", response.data)
                self.assertIn(f'action="/exams/{exam_id}/order-printing"'.encode(), response.data)
        proxy = MagicMock()
        proxy.__enter__.return_value.print_exam.return_value = None
        with patch("as_app.ServerProxy", return_value=proxy):
            response = self.client.post(f"/exams/{exam_id}/order-printing")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/exams/printing/success")
        self.assertNotIn("Set-Cookie", response.headers)

    '''
        Verify that malformed XML, non-RPC replies, and invalid XML-RPC values
        display the printing error instead of causing an internal server error.
    '''
    def test_invalid_xmlrpc_replies_are_reported_without_server_errors(self):
        class InvalidPrintingResponse(BaseHTTPRequestHandler):
            payload = b""

            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(self.payload)))
                self.end_headers()
                self.wfile.write(self.payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), InvalidPrintingResponse)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.app.config["PRINTING_RPC_URL"] = f"http://127.0.0.1:{server.server_port}"
        exam_id = self.schedule_exam()
        self.client.post(f"/exams/{exam_id}/enroll", data={
            "file": (io.BytesIO(b"student_id\n10\n"), "students.csv"),
        })
        try:
            for payload in (
                b"not XML",
                b"<html><body>Unexpected reply</body></html>",
                b"<methodResponse><params><param><value><boolean>invalid</boolean>"
                b"</value></param></params></methodResponse>",
                b"<methodResponse><params><param><value><int>invalid</int>"
                b"</value></param></params></methodResponse>",
            ):
                with self.subTest(payload=payload):
                    InvalidPrintingResponse.payload = payload
                    with patch("as_app.ServerProxy", wraps=ServerProxy):
                        response = self.client.post(f"/exams/{exam_id}/order-printing")
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn("Location", response.headers)
                    self.assertIn("O serviço de impressão não conseguiu concluir o pedido.".encode(), response.data)
                    self.assertNotIn("Pedido de impressão enviado com sucesso.".encode(), response.data)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    '''
        Verify that late printing calls XML-RPC and remains available in the
        exam listing while the enrollment action is closed.
    '''
    def test_printing_after_exam_date_is_allowed_while_enrollment_is_closed(self):
        exam_id = self.schedule_exam()
        self.client.post(f"/exams/{exam_id}/enroll", data={
            "file": (io.BytesIO(b"student_id\n10\n"), "students.csv"),
        })
        with patch("as_app.exam_now", return_value=self.enrollment_deadline + timedelta(days=1)):
            with patch("as_app.ServerProxy", return_value=self.default_proxy):
                response = self.client.post(f"/exams/{exam_id}/order-printing")
            listing = self.client.get("/exams")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/exams/printing/success")
        self.default_proxy.__enter__.return_value.print_exam.assert_called_once_with(
            str(exam_id), self.exam_date.isoformat(), TEST_PRINTING_COURSE, ["10"]
        )
        self.assertIn("Inscrições encerradas".encode(), listing.data)
        self.assertIn(f'action="/exams/{exam_id}/order-printing"'.encode(), listing.data)
        self.assertNotIn(f'href="/exams/{exam_id}/enroll"'.encode(), listing.data)

    '''
        Verify that printing and additional enrollment remain allowed on the exam date before the deadline.
    '''
    def test_printing_on_exam_date_is_allowed(self):
        exam_id = self.schedule_exam()
        self.client.post(f"/exams/{exam_id}/enroll", data={
            "file": (io.BytesIO(b"student_id\n10\n"), "students.csv"),
        })
        proxy = MagicMock()
        proxy.__enter__.return_value.print_exam.return_value = True
        with patch("as_app.exam_now", return_value=self.enrollment_deadline - timedelta(minutes=1)):
            with patch("as_app.ServerProxy", return_value=proxy):
                response = self.client.post(f"/exams/{exam_id}/order-printing")
                enrollment_response = self.client.post(f"/exams/{exam_id}/enroll", data={
                    "file": (io.BytesIO(b"student_id\n20\n"), "students.csv"),
                })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(enrollment_response.status_code, 302)
        proxy.__enter__.return_value.print_exam.assert_called_once_with(
            str(exam_id), self.exam_date.isoformat(), TEST_PRINTING_COURSE, ["10"]
        )

    '''
        Verify that late enrollment GET and POST requests return 409, hide the
        upload form, preserve enrolled students, and make no printing calls.
    '''
    def test_late_enrollment_is_blocked_without_changing_students_or_pdf_status(self):
        exam_id = self.schedule_exam()
        self.client.post(f"/exams/{exam_id}/enroll", data={
            "file": (io.BytesIO(b"student_id\n10\n"), "students.csv"),
        })
        proxy = MagicMock()
        proxy.__enter__.return_value.print_exam.return_value = True
        with patch("as_app.ServerProxy", return_value=proxy):
            self.client.post(f"/exams/{exam_id}/order-printing")
        with patch("as_app.exam_now", return_value=self.enrollment_deadline + timedelta(days=1)):
            with patch("as_app.ServerProxy") as server_proxy:
                for method in ("GET", "POST"):
                    response = self.client.open(f"/exams/{exam_id}/enroll", method=method, data={
                        "file": (io.BytesIO(b"student_id\n20\n"), "students.csv"),
                    })
                    self.assertEqual(response.status_code, 409)
                    self.assertIn("O prazo de inscrição deste exame terminou.".encode(), response.data)
                    self.assertNotIn(b'name="file"', response.data)
                server_proxy.assert_not_called()
            listing = self.client.get("/exams")
        self.assertIn("Inscrições encerradas".encode(), listing.data)
        self.assertIn(f'action="/exams/{exam_id}/order-printing"'.encode(), listing.data)
        self.assertNotIn(f'href="/exams/{exam_id}/enroll"'.encode(), listing.data)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertEqual(session.scalars(select(Enrollment.student_id).order_by(Enrollment.student_id)).all(), [10])

    '''
        Verify that adding enrollments never triggers printing automatically
        and that the next explicit order includes all currently enrolled students.
    '''
    def test_new_enrollments_require_an_explicit_printing_order_with_all_students(self):
        exam_id = self.schedule_exam()
        proxy = MagicMock()
        proxy.__enter__.return_value.print_exam.return_value = True
        with patch("as_app.ServerProxy", return_value=proxy) as server_proxy:
            self.client.post(f"/exams/{exam_id}/enroll", data={
                "file": (io.BytesIO(b"student_id\n10\n20\n"), "students.csv"),
            })
            server_proxy.assert_not_called()
            self.assertEqual(self.client.post(f"/exams/{exam_id}/order-printing").status_code, 302)
            response = self.client.post(f"/exams/{exam_id}/enroll", data={
                "file": (io.BytesIO(b"student_id\n30\n40\n"), "students.csv"),
            })
            self.assertEqual(server_proxy.call_count, 1)
            self.assertEqual(proxy.__enter__.return_value.print_exam.call_count, 1)
            self.assertEqual(self.client.post(f"/exams/{exam_id}/order-printing").status_code, 302)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/enrollments/success?count=2")
        self.assertEqual(proxy.__enter__.return_value.print_exam.call_count, 2)
        proxy.__enter__.return_value.print_exam.assert_called_with(
            str(exam_id), self.exam_date.isoformat(), TEST_PRINTING_COURSE, ["10", "20", "30", "40"]
        )

    '''
        Verify that enrollment succeeds while printing is offline and remains
        independent after an Admin restart, with explicit orders using persisted students.
    '''
    def test_enrollment_without_printing_and_explicit_orders_work_after_restart(self):
        exam_id = self.schedule_exam()
        self.client.post(f"/exams/{exam_id}/enroll", data={
            "file": (io.BytesIO(b"student_id\n10\n20\n"), "students.csv"),
        })
        proxy = MagicMock()
        remote = proxy.__enter__.return_value
        remote.print_exam.return_value = True
        with patch("as_app.ServerProxy", return_value=proxy):
            self.client.post(f"/exams/{exam_id}/order-printing")
        with patch("as_app.ServerProxy", side_effect=OSError("service offline")) as unavailable_proxy:
            response = self.client.post(f"/exams/{exam_id}/enroll", data={
                "file": (io.BytesIO(b"student_id\n30\n40\n"), "students.csv"),
            }, follow_redirects=True)
            unavailable_proxy.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.history[0].status_code, 302)
        self.assertEqual(response.request.path, "/enrollments/success")
        self.assertIn(b"2 alunos inscritos com sucesso.", response.data)
        self.assertNotIn("Não foi possível confirmar a atualização automática do PDF.".encode(), response.data)
        self.assertNotIn(b'class="message notice"', response.data)
        self.assertNotIn(b'class="message error"', response.data)
        self.assertNotIn(b'name="file"', response.data)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertEqual(session.scalars(select(Enrollment.student_id).order_by(Enrollment.student_id)).all(), [10, 20, 30, 40])
        restarted = create_app(database_url=self.app.config["DATABASE_URL"], printing_rpc_url="http://printing.test:5003")
        restarted.testing = True
        restarted.config["ADMIN_PROXY_SECRET"] = "test-admin-proxy-secret"
        try:
            authenticated = restarted.test_client()
            authenticated.environ_base["HTTP_AUTHORIZATION"] = "Bearer test-admin-proxy-secret"
            with patch("as_app.ServerProxy", return_value=proxy):
                response = authenticated.post(f"/exams/{exam_id}/order-printing")
            self.assertEqual(response.status_code, 302)
            remote.print_exam.assert_called_with(str(exam_id), self.exam_date.isoformat(), TEST_PRINTING_COURSE, ["10", "20", "30", "40"])
            with patch("as_app.ServerProxy", return_value=proxy) as server_proxy:
                response = authenticated.post(f"/exams/{exam_id}/enroll", data={
                    "file": (io.BytesIO(b"student_id\n50\n"), "students.csv"),
                })
                server_proxy.assert_not_called()
            self.assertEqual(response.status_code, 302)
            remote.print_exam.assert_called_with(str(exam_id), self.exam_date.isoformat(), TEST_PRINTING_COURSE, ["10", "20", "30", "40"])
            with patch("as_app.ServerProxy", return_value=proxy):
                self.assertEqual(authenticated.post(f"/exams/{exam_id}/order-printing").status_code, 302)
            remote.print_exam.assert_called_with(str(exam_id), self.exam_date.isoformat(), TEST_PRINTING_COURSE, ["10", "20", "30", "40", "50"])
        finally:
            restarted.extensions["admin_engine"].dispose()

    '''
        Verify that the first enrollment succeeds without the Printing Service,
        persists students, and shows a refreshable confirmation without warnings.
    '''
    def test_first_enrollment_succeeds_when_printing_is_unavailable(self):
        exam_id = self.schedule_exam()
        with patch("as_app.ServerProxy", side_effect=OSError("service offline")) as server_proxy:
            response = self.client.post(f"/exams/{exam_id}/enroll", data={
                "file": (io.BytesIO(b"student_id\n10\n20\n"), "students.csv"),
            }, follow_redirects=True)
            server_proxy.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.history), 1)
        self.assertEqual(response.history[0].status_code, 302)
        self.assertEqual(response.request.path, "/enrollments/success")
        self.assertEqual(response.request.args.get("count"), "2")
        self.assertNotIn("printing", response.request.args)
        self.assertIn(b"2 alunos inscritos com sucesso.", response.data)
        self.assertNotIn("atualização automática do PDF".encode(), response.data)
        self.assertNotIn(b'class="message notice"', response.data)
        self.assertNotIn(b'class="message error"', response.data)
        self.assertNotIn(b'name="file"', response.data)
        self.assertNotIn(b"service offline", response.data)
        self.assertNotIn("Set-Cookie", response.history[0].headers)
        self.assertNotIn("Set-Cookie", response.headers)
        for _ in range(2):
            refreshed = self.client.get(response.request.full_path)
            self.assertIn(b"2 alunos inscritos com sucesso.", refreshed.data)
            self.assertNotIn(b'class="message error"', refreshed.data)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertEqual(session.scalars(select(Enrollment.student_id).order_by(Enrollment.student_id)).all(), [10, 20])

    '''
        Verify that obsolete printing query parameters cannot add warnings,
        errors, or injected script markup to enrollment confirmations.
    '''
    def test_enrollment_confirmation_ignores_old_printing_notice_parameters(self):
        for status in ("unavailable", "", "other", "<script>invalid</script>"):
            response = self.client.get("/enrollments/success", query_string={"count": "2", "printing": status})
            self.assertIn(b'class="message success"', response.data)
            self.assertNotIn(b'class="message notice"', response.data)
            self.assertNotIn(b'class="message error"', response.data)
            self.assertNotIn("atualização automática do PDF".encode(), response.data)
            self.assertNotIn(b"<script>", response.data)
        self.assertNotIn(b'class="message notice"', self.client.get("/enrollments").data)

    '''
        Verify that an enrollment added during printing triggers a second RPC
        request containing the updated student list before success is reported.
    '''
    def test_first_printing_order_retries_if_students_are_added_during_the_request(self):
        exam_id = self.schedule_exam()
        self.client.post(f"/exams/{exam_id}/enroll", data={
            "file": (io.BytesIO(b"student_id\n10\n"), "students.csv"),
        })
        proxy = MagicMock()
        def printing_response(exam_id_arg, exam_date, course, student_ids):
            if student_ids == ["10"]:
                authenticated = self.app.test_client()
                authenticated.environ_base["HTTP_AUTHORIZATION"] = "Bearer test-admin-proxy-secret"
                response = authenticated.post(f"/exams/{exam_id}/enroll", data={
                    "file": (io.BytesIO(b"student_id\n20\n"), "students.csv"),
                })
                self.assertEqual(response.status_code, 302)
            return True
        proxy.__enter__.return_value.print_exam.side_effect = printing_response
        with patch("as_app.ServerProxy", return_value=proxy):
            self.assertEqual(self.client.post(f"/exams/{exam_id}/order-printing").status_code, 302)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertEqual(session.scalars(select(Enrollment.student_id).order_by(Enrollment.student_id)).all(), [10, 20])
        self.assertEqual(proxy.__enter__.return_value.print_exam.call_count, 2)
        proxy.__enter__.return_value.print_exam.assert_called_with(
            str(exam_id), self.exam_date.isoformat(), TEST_PRINTING_COURSE, ["10", "20"]
        )

    '''
        Verify that continuously changing enrollments stop printing retries
        after three calls and display a message asking for another explicit order.
    '''
    def test_printing_reports_continuous_enrollment_changes(self):
        exam_id = self.schedule_exam()
        self.client.post(f"/exams/{exam_id}/enroll", data={
            "file": (io.BytesIO(b"student_id\n10\n"), "students.csv"),
        })
        additions = iter((20, 30, 40))
        proxy = MagicMock()
        def printing_response(*args):
            with self.app.extensions["admin_session_factory"].begin() as session:
                session.add(Enrollment(exam_id=exam_id, student_id=next(additions)))
            return True
        proxy.__enter__.return_value.print_exam.side_effect = printing_response
        with patch("as_app.ServerProxy", return_value=proxy):
            response = self.client.post(f"/exams/{exam_id}/order-printing")
        self.assertEqual(response.status_code, 200)
        self.assertIn("As inscrições mudaram durante a atualização do PDF.".encode(), response.data)
        self.assertEqual(proxy.__enter__.return_value.print_exam.call_count, 3)

    def test_schedule_form_defaults_to_equal_grades_and_keeps_the_maximum_on_error(self):
        response = self.client.get("/exams/schedule")
        self.assertIn("Cotação do exame", response.text)
        self.assertRegex(response.text, r'name="max_grade"[^>]*value="20"')
        self.assertIn('id="grade-total" aria-live="polite"', response.text)
        invalid = self.client.post("/exams/schedule", data={**self.exam_form, "max_grade": "19,5", "date": ""})
        self.assertRegex(invalid.text, r'name="max_grade"[^>]*value="19,5"')
        for page in (response, invalid):
            self.assertRegex(page.text, r'id="equal-grades"[^>]* checked')
            for field in TEST_QUESTION_GRADES:
                self.assertRegex(page.text, rf'name="{field}"[^>]* disabled')

    def test_schedule_form_restores_custom_distribution_after_validation_or_catalog_error(self):
        values = dict(zip(TEST_QUESTION_GRADES, ("40", "60", "30,5", "65")))
        form = {**self.exam_form, "max_grade": "200", **values}
        mismatch = self.client.post("/exams/schedule", data=form)
        self.assertIn("A soma das quatro cotações", mismatch.text)
        self.catalog.side_effect = ValueError("course_catalog_unavailable")
        unavailable = self.client.post("/exams/schedule", data=form)
        self.assertEqual(unavailable.status_code, 503)
        for page in (mismatch, unavailable):
            self.assertNotRegex(page.text, r'id="equal-grades"[^>]* checked')
            self.assertRegex(page.text, r'name="max_grade"[^>]*value="200"')
            for field, value in values.items():
                self.assertRegex(page.text, rf'name="{field}"[^>]*value="{value}"')
                self.assertNotRegex(page.text, rf'name="{field}"[^>]* disabled')

    def test_schedule_divides_the_maximum_equally_when_no_question_values_are_sent(self):
        cases = (({}, 20, 5), ({"max_grade": "100"}, 100, 25), ({"max_grade": "200"}, 200, 50),
                 ({"max_grade": "19,5"}, Decimal("19.5"), 4.875))
        for exam_id, (fields, maximum, share) in enumerate(cases, start=1):
            with self.subTest(fields=fields):
                response = self.client.post("/exams/schedule", data={**self.exam_form, **fields})
                self.assertEqual(response.status_code, 302)
                with self.app.extensions["admin_session_factory"]() as session:
                    exam = session.get(Exam, exam_id)
                    self.assertEqual(exam.max_grade, maximum)
                    self.assertEqual([getattr(exam, field) for field in TEST_QUESTION_GRADES], [share] * 4)

    def test_schedule_persists_custom_grades_and_derives_the_total(self):
        self.assertNotIn("max_grade", Exam.__table__.columns)
        for exam_id, (maximum, values) in enumerate((
            ("200", ("40", "60", "30", "70")),
            ("0.6", ("0.1", "0,1", "0.1", "0.3")),
        ), start=1):
            form = {**self.exam_form, "max_grade": maximum, **dict(zip(TEST_QUESTION_GRADES, values))}
            self.assertEqual(self.client.post("/exams/schedule", data=form).status_code, 302)
            with self.app.extensions["admin_session_factory"]() as session:
                exam = session.get(Exam, exam_id)
                self.assertEqual(exam.max_grade, Decimal(maximum))
                for field, value in zip(TEST_QUESTION_GRADES, values):
                    self.assertEqual(getattr(exam, field), float(value.replace(",", ".")))

    def test_schedule_rejects_missing_invalid_or_inconsistent_grades_without_writing(self):
        custom = {"max_grade": "20", **TEST_QUESTION_GRADES}
        cases = [
            (TEST_QUESTION_GRADES, "classificação máxima válida"),
            ({"max_grade": "20", "question_1_max_grade": "5"}, "quatro perguntas"),
            ({**custom, "question_5_max_grade": "5"}, "quatro perguntas"),
            ({**custom, "question_4_max_grade": ["5", "6"]}, "quatro perguntas"),
            ({"max_grade": ["20", "100"]}, "classificação máxima válida"),
            ({**custom, "max_grade": "21"}, "A soma das quatro cotações"),
            ({**custom, "max_grade": "19"}, "A soma das quatro cotações"),
            ({"max_grade": "20.00000000000000001"}, "sem arredondamento"),
            ({"max_grade": "1" + "0" * 309}, "sem arredondamento"),
            ({**custom, "question_1_max_grade": "5." + "0" * 30 + "1"}, "sem arredondamento"),
        ]
        for invalid in ("", "0", "-1", "NaN", "Infinity", "cinco", "2,5.5"):
            cases.append(({"max_grade": invalid}, "classificação máxima válida"))
            cases.append(({**custom, "question_3_max_grade": invalid}, "quatro perguntas"))
        for fields, message in cases:
            with self.subTest(fields=fields):
                response = self.client.post("/exams/schedule", data={**self.exam_form, **fields})
                self.assertEqual(response.status_code, 200)
                self.assertIn(message, response.text)
        with self.app.extensions["admin_session_factory"]() as session:
            self.assertIsNone(session.scalar(select(Exam.id)))

    def test_schedule_modes_store_equivalent_exam_times_and_reject_invalid_order(self):
        end = self.exam_start + timedelta(minutes=120)
        closing = end + timedelta(minutes=30)
        dates = {**self.exam_form, "time_mode": "dates", "end_date": end.isoformat(timespec="minutes"),
                 "close_attendance_date": closing.isoformat(timespec="minutes"), "max_grade": "20"}
        self.assertEqual(self.client.post("/exams/schedule", data=dates).status_code, 302)
        self.schedule_exam()
        for invalid in ({**dates, "end_date": self.exam_form["date"]},
                        {**dates, "close_attendance_date": self.exam_form["date"]},
                        {**self.exam_form, "duration_minutes": "0", "max_grade": "20"}):
            self.assertEqual(self.client.post("/exams/schedule", data=invalid).status_code, 200)
        with self.app.extensions["admin_session_factory"]() as session:
            exams = session.scalars(select(Exam)).all()
            self.assertEqual(len(exams), 2)
            self.assertTrue(all(exam.end_date == end and exam.close_attendance_date == closing for exam in exams))

    def test_database_requires_four_positive_finite_grades(self):
        for field in TEST_QUESTION_GRADES:
            for value in (None, 0, -1, float("inf")):
                with self.subTest(field=field, value=value), self.assertRaises(IntegrityError):
                    with self.app.extensions["admin_session_factory"].begin() as session:
                        session.add(Exam(
                            date=self.exam_start, enrollment_deadline=self.enrollment_deadline, end_date=self.exam_start + timedelta(hours=2), close_attendance_date=self.exam_start + timedelta(minutes=150),
                            course_id=7, course="Algorithms", **{**TEST_QUESTION_GRADES, field: value},
                        ))

    def test_internal_exam_returns_only_the_requested_exams_grade_limits(self):
        self.exam_form["max_grade"] = "19,5"
        self.schedule_exam()
        custom = {**self.exam_form, "max_grade": "200", **dict(zip(TEST_QUESTION_GRADES, ("40", "60", "30", "70")))}
        self.assertEqual(self.client.post("/exams/schedule", data=custom).status_code, 302)

        # Both exams have the same course and start time but different grading scales.
        metadata = self.correction_client.get("/internal/exams").get_json()
        for exam, maximum, limits in (
            (metadata[0], 19.5, {"1": 4.875, "2": 4.875, "3": 4.875, "4": 4.875}),
            (metadata[1], 200, {"1": 40, "2": 60, "3": 30, "4": 70}),
        ):
            with self.subTest(exam_id=exam["exam_id"]):
                self.assertEqual(set(exam), {"exam_id", "exam_date", "course_id", "course_name", "end_date", "close_attendance_date"})
                response = self.correction_client.get(f"/internal/exams/{exam['exam_id']}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json(), {**exam, "max_grade": maximum, "question_max_grades": limits})

    def test_internal_exam_preserves_large_ids_and_decimal_totals(self):
        exam_id = 2**63 - 1
        with self.app.extensions["admin_session_factory"].begin() as session:
            session.add(Exam(
                id=exam_id, date=self.exam_start, enrollment_deadline=self.enrollment_deadline, end_date=self.exam_start + timedelta(hours=2), close_attendance_date=self.exam_start + timedelta(minutes=150),
                course_id=7, course="Algorithms", question_1_max_grade=0.1, question_2_max_grade=0.1,
                question_3_max_grade=0.1, question_4_max_grade=0.3,
            ))
        response = self.correction_client.get(f"/internal/exams/{exam_id}")
        self.assertEqual(response.status_code, 200)
        details = response.get_json()
        self.assertEqual(details["exam_id"], str(exam_id))
        self.assertEqual(details["max_grade"], 0.6)
        self.assertEqual(details["question_max_grades"], {"1": 0.1, "2": 0.1, "3": 0.1, "4": 0.3})

    def test_internal_exam_rejects_invalid_or_unknown_ids_with_json(self):
        self.schedule_exam()
        for identifier in ("abc", "01", -1, 0, 2**63, 999):
            with self.subTest(identifier=identifier):
                response = self.correction_client.get(f"/internal/exams/{identifier}")
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.get_json(), {"error": "exam_not_found"})
        self.assertEqual(self.client.post("/internal/exams/1").status_code, 405)


if __name__ == "__main__":
    unittest.main()
