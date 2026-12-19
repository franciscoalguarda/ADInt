import io
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from itsdangerous import URLSafeTimedSerializer

with patch.dict(os.environ, {"GRADES_DATABASE_URL": "sqlite:///:memory:", "GRADES_CORRECTION_SECRET": "test-grades-secret", "LOG_SERVICE_SECRET": ""}):
    if __package__:
        from . import grades_app as grades_service
        from .grades_data import QuestionGrade
    else:
        import grades_app as grades_service
        from grades_data import QuestionGrade


class GradesServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "grades.sqlite"
        with patch.dict(os.environ, {"GRADES_CORRECTION_SECRET": "test-grades-secret", "LOG_SERVICE_SECRET": ""}):
            self.app = grades_service.create_app(f"sqlite:///{database_path.as_posix()}")
        self.app.testing = True
        self.app.config.update(
            GRADES_PROXY_SECRET="test-grades-proxy-secret",
            ADMIN_PROXY_SECRET="test-admin-secret",
            EXAM_PRESENCE_PROXY_SECRET="test-presence-secret",
            GRADES_CORRECTION_SECRET="test-grades-secret",
            ADMIN_URL="http://admin.test",
            EXAM_PRESENCE_URL="http://presence.test",
            CORRECTION_URL="http://correction.test",
        )
        self.client = self.app.test_client()
        self.session_factory = self.app.extensions["grades_session_factory"]
        self.headers = {"Authorization": "Bearer test-grades-secret"}
        self.base_path = "/internal/exams/42/sheets/701/questions/1/grade"

    def tearDown(self):
        self.app.extensions["grades_engine"].dispose()
        self.temp_dir.cleanup()

    def put_grade(self, payload, *, path=None, headers=None):
        return self.client.put(
            path or self.base_path,
            json=payload,
            headers=self.headers if headers is None else headers,
        )

    def stored_grades(self):
        with self.session_factory() as session:
            return session.query(QuestionGrade).order_by(
                QuestionGrade.exam_id,
                QuestionGrade.sheet_id,
                QuestionGrade.question_number,
            ).all()

    def student_headers(self, student_id="17"):
        token = URLSafeTimedSerializer(
            "test-grades-proxy-secret",
            salt=grades_service.STUDENT_RESULTS_TOKEN_SALT,
        ).dumps(student_id)
        return {"Authorization": f"Bearer {token}"}

    def enrollments_reply(self, student_id="17"):
        def reply(url, *, headers):
            self.assertEqual(
                url, f"http://admin.test/internal/students/{student_id}/enrollments",
            )
            token = headers["Authorization"].removeprefix("Bearer ")
            self.assertEqual(
                URLSafeTimedSerializer(
                    "test-admin-secret",
                    salt=grades_service.ADMIN_STUDENT_EXAMS_TOKEN_SALT,
                ).loads(token, max_age=60),
                student_id,
            )
            return 200, [
                {
                    "exam_id": "42",
                    "exam_date": "2030-07-15T09:00:00+01:00",
                    "course_name": "Algorithms",
                },
                {
                    "exam_id": "43",
                    "exam_date": "2030-07-16T09:00:00+01:00",
                    "course_name": "Databases",
                },
            ]
        return reply

    @staticmethod
    def release_state_payload(*, published=True, review_available=False, review_status=None, reviewed=False, unavailable=False):
        return {
            "published": published,
            "unavailable": unavailable,
            "release_at": "2026-01-01T00:00:00Z" if published else None,
            "review_deadline": "2026-01-08T00:00:00Z" if published else None,
            "review_open": published,
            "review_available": review_available,
            "review_status": review_status,
            "reviewed": reviewed,
        }

    def save_sheet_grades(self, exam_id=43, sheet_id=703):
        with self.session_factory.begin() as session:
            session.add_all([
                QuestionGrade(
                    exam_id=exam_id,
                    sheet_id=sheet_id,
                    question_number=question,
                    grade=grade,
                    revision=1,
                )
                for question, grade in enumerate((1, 2.5, 0, 10), start=1)
            ])

    def test_internal_grade_stats_count_distinct_sheets_with_all_four_grades(self):
        with self.session_factory.begin() as session:
            session.add_all([
                QuestionGrade(
                    exam_id=42, sheet_id=701, question_number=question,
                    grade=0 if question == 1 else question, revision=1,
                )
                for question in range(1, 5)
            ])
            session.add_all([
                QuestionGrade(
                    exam_id=42, sheet_id=702, question_number=question,
                    grade=question, revision=1,
                )
                for question in range(1, 4)
            ])
            session.add_all([
                QuestionGrade(
                    exam_id=43, sheet_id=703, question_number=question,
                    grade=question, revision=1,
                )
                for question in range(1, 5)
            ])

        path = "/internal/exams/42/grade-stats"
        unauthorized = self.client.get(path)
        self.assertEqual(unauthorized.status_code, 403)
        self.assertEqual(
            self.client.get(path, headers=self.headers).get_json(),
            {"corrected_sheet_count": 1},
        )
        aggregate = "/internal/exams/grade-stats"
        self.assertEqual(self.client.get(aggregate).status_code, 403)
        self.assertEqual(self.client.get(aggregate, headers=self.headers).json, {
            "42": {"corrected_sheet_count": 1}, "43": {"corrected_sheet_count": 1},
        })
        self.assertEqual(
            self.client.get("/internal/exams/44/grade-stats", headers=self.headers).get_json(),
            {"corrected_sheet_count": 0},
        )
        self.assertEqual(self.client.get(path + "?unexpected=1", headers=self.headers).status_code, 400)

    def test_revision_rules_are_idempotent_and_preserve_newest_grade(self):
        self.assertEqual(self.put_grade({"grade": 8.5, "revision": "0001"}).status_code, 204)
        self.assertEqual(self.put_grade({"grade": 8.5, "revision": "1"}).status_code, 204)
        self.assertEqual(self.put_grade({"grade": 4, "revision": "0"}).status_code, 400)
        self.assertEqual(self.put_grade({"grade": 4, "revision": "1"}).status_code, 409)
        self.assertEqual(self.put_grade({"grade": 10, "revision": "3"}).status_code, 204)
        self.assertEqual(self.put_grade({"grade": 7, "revision": "2"}).status_code, 204)

        records = self.stored_grades()
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0].grade, records[0].revision), (10, 3))

    def test_sheet_result_stays_pending_until_all_questions_are_saved_and_tracks_edits(self):
        result_path = "/internal/exams/42/sheets/701/result"
        pending = self.client.get(result_path, headers=self.headers)
        self.assertEqual(pending.status_code, 200)
        self.assertEqual(pending.json, {
            "exam_id": "42",
            "sheet_id": "701",
            "status": "pending",
            "missing_questions": [1, 2, 3, 4],
            "total_grade": None,
            "reviewed": False,
        })

        for question, grade in ((1, 0), (2, 12.5), (4, 2)):
            path = f"/internal/exams/42/sheets/701/questions/{question}/grade"
            self.assertEqual(self.put_grade(
                {"grade": grade, "revision": "1"}, path=path,
            ).status_code, 204)

        pending = self.client.get(result_path, headers=self.headers)
        self.assertEqual(pending.json["status"], "pending")
        self.assertEqual(pending.json["missing_questions"], [3])
        self.assertIsNone(pending.json["total_grade"])

        question_three = "/internal/exams/42/sheets/701/questions/3/grade"
        self.assertEqual(self.put_grade(
            {"grade": 0, "revision": "1"}, path=question_three,
        ).status_code, 204)
        complete = self.client.get(result_path, headers=self.headers)
        self.assertEqual(complete.json, {
            "exam_id": "42",
            "sheet_id": "701",
            "status": "complete",
            "missing_questions": [],
            "total_grade": 14.5,
            "reviewed": False,
        })

        question_two = "/internal/exams/42/sheets/701/questions/2/grade"
        self.assertEqual(self.put_grade(
            {"grade": 20, "revision": "2"}, path=question_two,
        ).status_code, 204)
        updated = self.client.get(result_path, headers=self.headers)
        self.assertEqual(updated.json["total_grade"], 22.0)

    def test_reviewed_sheet_grades_replace_all_questions_atomically_and_are_idempotent(self):
        self.save_sheet_grades(exam_id=42, sheet_id=701)
        path = "/internal/exams/42/sheets/701/review"
        payload = {
            "grades": [
                {"question_number": 1, "grade": 2},
                {"question_number": 2, "grade": 3},
                {"question_number": 3, "grade": 4},
                {"question_number": 4, "grade": 5},
            ],
        }
        self.assertEqual(self.client.put(path, json=payload, headers=self.headers).status_code, 204)
        self.assertEqual(self.client.put(path, json=payload, headers=self.headers).status_code, 204)
        records = self.stored_grades()
        self.assertEqual([row.grade for row in records], [2, 3, 4, 5])
        self.assertTrue(all(row.reviewed for row in records))
        self.assertEqual(
            self.client.get("/internal/exams/42/sheets/701/result", headers=self.headers).json,
            {
                "exam_id": "42",
                "sheet_id": "701",
                "status": "complete",
                "missing_questions": [],
                "total_grade": 14.0,
                "reviewed": True,
            },
        )

    def test_reviewed_sheet_grades_reject_incomplete_or_duplicate_questions_without_writes(self):
        self.save_sheet_grades(exam_id=42, sheet_id=701)
        path = "/internal/exams/42/sheets/701/review"
        invalid_payloads = (
            {"grades": [{"question_number": 1, "grade": 2}]},
            {"grades": [
                {"question_number": 1, "grade": 2},
                {"question_number": 1, "grade": 3},
                {"question_number": 3, "grade": 4},
                {"question_number": 4, "grade": 5},
            ]},
        )
        for payload in invalid_payloads:
            response = self.client.put(path, json=payload, headers=self.headers)
            self.assertEqual(response.status_code, 400)
        self.assertEqual([row.grade for row in self.stored_grades()], [1, 2.5, 0, 10])

    def test_sheet_result_requires_correction_credentials_and_valid_identifiers(self):
        path = "/internal/exams/42/sheets/701/result"
        for headers in ({}, {"Authorization": "Bearer incorrect"}):
            with self.subTest(headers=headers):
                response = self.client.get(path, headers=headers)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json, {"error": "forbidden"})

        for invalid_path in (
            "/internal/exams/0/sheets/701/result",
            "/internal/exams/-1/sheets/701/result",
            f"/internal/exams/42/sheets/{2**63}/result",
        ):
            with self.subTest(path=invalid_path):
                self.assertEqual(
                    self.client.get(invalid_path, headers=self.headers).status_code,
                    400,
                )

        self.app.config["GRADES_CORRECTION_SECRET"] = None
        unavailable = self.client.get(path, headers=self.headers)
        self.assertEqual(unavailable.status_code, 503)
        self.assertEqual(unavailable.json, {"error": "service_unavailable"})

    def test_sheet_result_rejects_a_sum_that_cannot_be_represented_as_finite(self):
        for question in range(1, 5):
            path = f"/internal/exams/42/sheets/701/questions/{question}/grade"
            self.assertEqual(self.put_grade(
                {"grade": sys.float_info.max, "revision": "1"}, path=path,
            ).status_code, 204)

        response = self.client.get(
            "/internal/exams/42/sheets/701/result",
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json, {"error": "grade_total_overflow"})

    def test_student_results_list_every_enrollment_and_resolve_only_their_presence(self):
        self.save_sheet_grades()
        presence_calls = []
        log_events = []
        self.app.config.update(LOG_SERVICE_URL="http://log.test", LOG_SERVICE_SECRET="test-log-secret")

        def log_reply(outgoing, timeout):
            self.assertEqual(outgoing.full_url, "http://log.test/internal/events")
            log_events.append(json.loads(outgoing.data))
            reply = io.BytesIO(b'{"event_id":"1"}')
            reply.status = 201
            return reply

        def presence(url, *, headers):
            self.assertEqual(headers, {"Authorization": "Bearer test-presence-secret"})
            presence_calls.append(url)
            if url.endswith("/42/students/17/presence"):
                return 404, None
            return 200, {"sheet_id": "703"}

        def service_call(url, *, headers):
            if url.endswith("/enrollments"):
                return self.enrollments_reply()(url, headers=headers)
            if url.startswith("http://correction.test/"):
                return 200, self.release_state_payload()
            return presence(url, headers=headers)

        with (
            patch.object(grades_service, "request_service_json", side_effect=service_call),
            patch.object(grades_service.service_http, "open", side_effect=log_reply),
        ):
            response = self.client.get("/results", headers={
                **self.student_headers(),
                "X-Forwarded-Prefix": "/portal/grades",
            })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("Algorithms", response.text)
        self.assertIn("Sem presença registada", response.text)
        self.assertIn("13,5 pontos", response.text)
        self.assertIn("/portal/grades/results/43/resolution.pdf", response.text)
        self.assertEqual(presence_calls, [
            "http://presence.test/internal/exams/42/students/17/presence",
            "http://presence.test/internal/exams/43/students/17/presence",
        ])
        self.assertEqual([event["server"] for event in log_events], ["admin", "exam_presence", "exam_presence", "correction"])
        self.assertTrue(all(event["user_id"] == "17" for event in log_events))
        self.assertEqual(log_events[-1], {
            "client": "grades", "server": "correction",
            "endpoint": {"method": "GET", "path": "/internal/exams/43/release-state"},
            "user_id": "17", "resource": {"type": "sheet", "id": "703"},
        })

    def test_student_results_remain_hidden_until_the_scheduled_release(self):
        self.save_sheet_grades(exam_id=42, sheet_id=702)
        enrollment = {
            "exam_id": "42",
            "exam_date": "2030-07-15T09:00:00+01:00",
            "course_name": "Algorithms",
        }

        def service_call(url, *, headers):
            if url.endswith("/enrollments"):
                return 200, [enrollment]
            if url.startswith("http://presence.test/"):
                return 200, {"sheet_id": "702"}
            return 200, self.release_state_payload(published=False)

        with patch.object(grades_service, "request_service_json", side_effect=service_call):
            response = self.client.get("/results", headers=self.student_headers())

        self.assertEqual(response.status_code, 200)
        self.assertIn("Resultados ainda não publicados", response.text)
        self.assertNotIn("13,5 pontos", response.text)
        self.assertNotIn("Abrir PDF", response.text)
        self.assertNotIn("Pedir revisão do exame", response.text)

    def test_student_sees_only_generic_unavailable_status_and_reviewed_pdf_follows_grades(self):
        self.save_sheet_grades(exam_id=42, sheet_id=702)
        enrollment = {"exam_id": "42", "exam_date": "2030-07-15T09:00:00+01:00", "course_name": "Algorithms"}
        unavailable = True

        def service_call(url, *, headers):
            if url.endswith("/enrollments"):
                return 200, [enrollment]
            if url.startswith("http://presence.test/"):
                return 200, {"sheet_id": "702"}
            return 200, self.release_state_payload(unavailable=unavailable, review_status="awaiting_sync")

        with patch.object(grades_service, "request_service_json", side_effect=service_call):
            response = self.client.get("/results", headers=self.student_headers())
            self.assertIn("Resultado indisponível", response.text)
            self.assertNotIn("Abrir PDF", response.text)
            self.assertNotIn("13,5 pontos", response.text)
            self.assertEqual(self.client.get("/results/42/resolution.pdf", headers=self.student_headers()).status_code, 409)
            unavailable = False
            self.assertEqual(self.client.put("/internal/exams/42/sheets/702/review", headers=self.headers,
                json={"grades": [{"question_number": q, "grade": 10} for q in range(1, 5)]}).status_code, 204)
            response = self.client.get("/results", headers=self.student_headers())
            self.assertIn("40 pontos", response.text)
            self.assertIn("Nota de revisão", response.text)
            with patch.object(grades_service, "request_service_response", return_value=(200, "application/pdf", b"%PDF-review")) as pdf:
                result = self.client.get("/results/42/resolution.pdf", headers=self.student_headers())
            self.assertEqual(result.status_code, 200)
            self.assertTrue(pdf.call_args.args[0].endswith("/correction.pdf?version=review"))

    def test_student_can_request_a_review_only_when_released_and_complete(self):
        self.save_sheet_grades(exam_id=42, sheet_id=702)
        enrollment = {
            "exam_id": "42",
            "exam_date": "2030-07-15T09:00:00+01:00",
            "course_name": "Algorithms",
        }
        calls = []

        def service_call(url, *, headers):
            if url.endswith("/enrollments"):
                return 200, [enrollment]
            if url.startswith("http://presence.test/"):
                return 200, {"sheet_id": "702"}
            return 200, self.release_state_payload(review_available=True)

        def correction_call(url, *, headers, accept, method="GET", data=None):
            calls.append((url, headers, method, data))
            return 201, "application/json", b'{"review_request_id":"81","status":"requested"}'

        with (
            patch.object(grades_service, "request_service_json", side_effect=service_call),
            patch.object(grades_service, "request_service_response", side_effect=correction_call),
        ):
            response = self.client.post("/results/42/review", headers=self.student_headers())

        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.location.endswith("/results?review_requested=1"))
        self.assertEqual(len(calls), 1)
        url, headers, method, data = calls[0]
        self.assertEqual(
            url, "http://correction.test/internal/exams/42/sheets/702/review-request",
        )
        self.assertEqual(headers["Authorization"], "Bearer test-grades-secret")
        self.assertEqual(method, "POST")
        self.assertEqual(data, b"")

    def test_student_results_reject_unsigned_sessions_and_report_service_failures(self):
        self.assertEqual(self.client.get("/results").status_code, 403)
        with patch.object(grades_service, "request_service_json", return_value=(503, None)):
            unavailable = self.client.get("/results", headers=self.student_headers())
        self.assertEqual(unavailable.status_code, 503)
        self.assertIn("Não foi possível carregar os resultados", unavailable.text)

    def test_student_resolution_checks_enrollment_presence_and_ignores_client_sheet_ids(self):
        path = "/results/42/resolution.pdf"
        def other_exam_only(url, *, headers):
            return 200, [{
                "exam_id": "43",
                "exam_date": "2030-07-16T09:00:00+01:00",
                "course_name": "Databases",
            }]

        with (
            patch.object(
                grades_service, "request_service_json",
                side_effect=other_exam_only,
            ) as admin,
            patch.object(grades_service, "request_service_response") as correction,
        ):
            for query in ("?student_id=18", "?sheet_id=999"):
                response = self.client.get(
                    f"{path}{query}", headers=self.student_headers(),
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json, {"error": "invalid_query"})
            self.assertEqual(self.client.get(path, headers=self.student_headers()).status_code, 404)

        admin.assert_called_once()
        correction.assert_not_called()

    def test_student_resolution_uses_the_attended_sheet_and_returns_the_correction_pdf(self):
        self.save_sheet_grades(exam_id=42, sheet_id=702)
        enrollment = {
            "exam_id": "42",
            "exam_date": "2030-07-15T09:00:00+01:00",
            "course_name": "Algorithms",
        }

        def enrollments(url, *, headers):
            self.assertEqual(
                url, "http://admin.test/internal/students/17/enrollments",
            )
            return 200, [enrollment]

        def presence(url, *, headers):
            self.assertEqual(
                url, "http://presence.test/internal/exams/42/students/17/presence",
            )
            return 200, {"sheet_id": "702"}

        def correction(url, *, headers, accept):
            self.assertEqual(
                url, "http://correction.test/internal/exams/42/sheets/702/correction.pdf?version=original",
            )
            self.assertEqual(headers, {"Authorization": "Bearer test-grades-secret"})
            self.assertEqual(accept, "application/pdf")
            return 200, "application/pdf", b"%PDF-test-resolution"

        def service_call(url, *, headers):
            if url.endswith("/enrollments"):
                return enrollments(url, headers=headers)
            if url.startswith("http://correction.test/"):
                return 200, self.release_state_payload()
            return presence(url, headers=headers)

        with (
            patch.object(grades_service, "request_service_json", side_effect=service_call),
            patch.object(grades_service, "request_service_response", side_effect=correction),
        ):
            response = self.client.get(
                "/results/42/resolution.pdf", headers=self.student_headers(),
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/pdf")
        self.assertEqual(response.data, b"%PDF-test-resolution")
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_student_resolution_does_not_open_a_pdf_for_incomplete_grades(self):
        enrollment = {
            "exam_id": "42",
            "exam_date": "2030-07-15T09:00:00+01:00",
            "course_name": "Algorithms",
        }
        with (
            patch.object(grades_service, "request_service_json", side_effect=[
                (200, [enrollment]), (200, {"sheet_id": "702"}),
                (200, self.release_state_payload()),
            ]),
            patch.object(grades_service, "request_service_response") as correction,
        ):
            response = self.client.get(
                "/results/42/resolution.pdf", headers=self.student_headers(),
            )
        self.assertEqual(response.status_code, 409)
        correction.assert_not_called()

    def test_student_resolution_reports_unrenderable_feedback_explicitly(self):
        self.save_sheet_grades(exam_id=42, sheet_id=702)
        enrollment = {
            "exam_id": "42",
            "exam_date": "2030-07-15T09:00:00+01:00",
            "course_name": "Algorithms",
        }
        with (
            patch.object(grades_service, "request_service_json", side_effect=[
                (200, [enrollment]), (200, {"sheet_id": "702"}),
                (200, self.release_state_payload()),
            ]),
            patch.object(
                grades_service, "request_service_response",
                return_value=(422, "application/json", b'{"error":"comment_does_not_fit"}'),
            ),
        ):
            response = self.client.get(
                "/results/42/resolution.pdf", headers=self.student_headers(),
            )
        self.assertEqual(response.status_code, 422)
        self.assertIn("comentários", response.text)

    def test_questions_sheets_and_exams_have_independent_keys(self):
        paths = (
            self.base_path,
            "/internal/exams/42/sheets/701/questions/2/grade",
            "/internal/exams/42/sheets/702/questions/1/grade",
            "/internal/exams/43/sheets/701/questions/1/grade",
        )
        for index, path in enumerate(paths):
            response = self.put_grade(
                {"grade": index, "revision": "1"}, path=path
            )
            self.assertEqual(response.status_code, 204)

        self.assertEqual(len(self.stored_grades()), 4)

    def test_invalid_payloads_do_not_write_partial_data(self):
        invalid_payloads = (
            None,
            {"grade": 1},
            {"revision": "1"},
            {"grade": 1, "revision": 1},
            {"grade": "1", "revision": "1"},
            {"grade": True, "revision": "1"},
            {"grade": -1, "revision": "1"},
            {"grade": float("inf"), "revision": "1"},
            {"grade": float("nan"), "revision": "1"},
            {"grade": 1, "revision": "0"},
            {"grade": 1, "revision": "-1"},
            {"grade": 1, "revision": "1.0"},
            {"grade": 1, "revision": str(2**63)},
            {"grade": 1, "revision": "9" * 5000},
            {"grade": 1, "revision": "1", "extra": 0},
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                response = self.put_grade(payload)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json, {"error": "invalid_request"})
        self.assertEqual(self.stored_grades(), [])

    def test_identifier_and_question_bounds_are_enforced(self):
        paths = (
            "/internal/exams/0/sheets/701/questions/1/grade",
            f"/internal/exams/{2**63}/sheets/701/questions/1/grade",
            "/internal/exams/42/sheets/0/questions/1/grade",
            f"/internal/exams/42/sheets/{2**63}/questions/1/grade",
            "/internal/exams/42/sheets/701/questions/0/grade",
            "/internal/exams/42/sheets/701/questions/5/grade",
        )
        for path in paths:
            with self.subTest(path=path):
                response = self.put_grade(
                    {"grade": 1, "revision": "1"}, path=path
                )
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.stored_grades(), [])

    def test_authorization_and_missing_configuration_are_explicit(self):
        for headers in ({}, {"Authorization": "Bearer incorrect"}):
            with self.subTest(headers=headers):
                response = self.put_grade(
                    {"grade": 1, "revision": "1"}, headers=headers
                )
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json, {"error": "forbidden"})

        self.app.config["GRADES_CORRECTION_SECRET"] = None
        response = self.put_grade({"grade": 1, "revision": "1"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json, {"error": "service_unavailable"})
        self.assertEqual(self.stored_grades(), [])

    def test_unauthorized_web_pages_display_only_the_service_header_and_message(self):
        for path in ("/", "/results", "/results/42/resolution.pdf"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 403)
                self.assertIn("Serviço de notas", response.text)
                self.assertIn("É necessária uma autorização válida do Proxy.", response.text)
                self.assertIn("<hr>", response.text)
                self.assertNotIn("<a href=", response.text)
        self.app.config["GRADES_PROXY_SECRET"] = None
        response = self.client.get("/")
        self.assertEqual(response.status_code, 503)
        self.assertIn("Falta configurar a ligação autenticada ao Proxy.", response.text)

    def test_concurrent_same_revision_with_different_grades_conflicts(self):
        def submit(grade):
            with self.app.test_client() as client:
                return client.put(
                    self.base_path,
                    json={"grade": grade, "revision": "1"},
                    headers=self.headers,
                ).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            statuses = sorted(executor.map(submit, (6, 9)))

        self.assertEqual(statuses, [204, 409])
        records = self.stored_grades()
        self.assertEqual(len(records), 1)
        self.assertIn(records[0].grade, (6, 9))
        self.assertEqual(records[0].revision, 1)


if __name__ == "__main__":
    unittest.main()
