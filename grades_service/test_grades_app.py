import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

with patch.dict(os.environ, {"GRADES_DATABASE_URL": "sqlite:///:memory:", "GRADES_CORRECTION_SECRET": "test-grades-secret"}):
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
        with patch.dict(os.environ, {"GRADES_CORRECTION_SECRET": "test-grades-secret"}):
            self.app = grades_service.create_app(f"sqlite:///{database_path.as_posix()}")
        self.app.testing = True
        self.app.config["GRADES_CORRECTION_SECRET"] = "test-grades-secret"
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
