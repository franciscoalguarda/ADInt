import csv
import io
import json
import os
import tempfile
import unittest
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event, current_thread
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import cv2
import numpy as np
import pymupdf
from itsdangerous import URLSafeTimedSerializer
from sqlalchemy import event, inspect, select
from sqlalchemy.exc import IntegrityError

with patch.dict(os.environ, {"CORRECTION_DATABASE_URL": "sqlite:///:memory:", "LOG_SERVICE_SECRET": ""}):
    if __package__:
        from . import cs_app as correction_service
        from .correction_data import (
            ExamCorrectionPdf,
            ExamPublication,
            ProfessorAssignment,
            QuestionCorrection,
            QuestionReview,
            ReviewRequest,
            ScannedSheet, SheetIncident,
        )
    else:
        import cs_app as correction_service
        from correction_data import ExamCorrectionPdf, ProfessorAssignment, QuestionCorrection
        from correction_data import ExamPublication, QuestionReview, ReviewRequest, ScannedSheet, SheetIncident


class CorrectionServiceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"LOG_SERVICE_SECRET": ""}))
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "corrections.sqlite"
        self.app = correction_service.create_app(
            f"sqlite:///{database_path.as_posix()}"
        )
        self.app.testing = True
        self.session_factory = self.app.extensions["correction_session_factory"]
        self.app.config["ADMIN_URL"] = "http://admin.test/"
        self.app.config["PROXY_URL"] = "http://proxy.test/"
        self.app.config["CORRECTION_PROXY_SECRET"] = "test-correction-secret"
        self.app.config["GRADES_URL"] = "http://grades.test"
        self.app.config["GRADES_CORRECTION_SECRET"] = None
        self.app.config["EXAM_PRESENCE_URL"] = "http://presence.test"
        self.app.config["EXAM_PRESENCE_PROXY_SECRET"] = "test-presence-secret"
        self.delivered_ids = ["1", "2", "3", "10", "41", "42", "82"]
        self.attendance_closing = "2020-01-01T12:00:00+00:00"
        self.client = self.signed_client()
        self.admin_exams = [
            {
                "exam_id": str(exam_id), "course_id": "7", "course_name": "Aplicações Distribuídas",
                "exam_date": f"2026-12-{day}T10:00:00+00:00",
            }
            for exam_id, day in ((81001, 16), (81002, 17))
        ]
        self.grade_limits = {
            "81001": {"1": 40, "2": 60, "3": 30, "4": 70},
            "81002": {"1": 2.5, "2": 4.5, "3": 6, "4": 7},
        }
        self.grade_delivery = Mock()

        professor_ids = (2001, 2002, 82001, 82002, 82003, 82004, 82005, 82011, 82012, 82013)
        self.professors = [
            {"professor_id": str(identifier), "name": f"Professor {identifier}"}
            for identifier in professor_ids
        ]
        self.sheet_lookups = {
            f"http://admin.test/internal/exams/81001/sheets/{sheet_id}": (
                200, {"exam_id": "81001", "sheet_id": str(sheet_id), "course_id": "7"},
            )
            for sheet_id in (1, 2, 3, 10, 41, 42, 82)
        }

        def admin_response(outgoing, **kwargs):
            if outgoing.full_url.startswith("http://presence.test/"):
                status, payload = 200, {"sheet_ids": self.delivered_ids}
            elif outgoing.get_method() == "PUT":
                return self.grade_delivery(outgoing, **kwargs)
            elif "/sheets/" in outgoing.full_url:
                status, payload = self.sheet_lookups.get(outgoing.full_url, (404, {"error": "sheet_not_found"}))
            elif outgoing.full_url.startswith("http://admin.test/internal/exams/"):
                exam_id = outgoing.full_url.rsplit("/", 1)[-1]
                limits = self.grade_limits[exam_id]
                status = 200
                payload = {"exam_id": exam_id, "max_grade": sum(limits.values()), "question_max_grades": limits}
            else:
                status = 200
                payload = self.professors if outgoing.full_url.startswith("http://proxy.test/") else [dict(exam, close_attendance_date=self.attendance_closing) for exam in self.admin_exams]
            response = io.BytesIO(json.dumps(payload).encode())
            if status != 200:
                raise HTTPError(outgoing.full_url, status, "", {}, response)
            response.status = status
            response.geturl = lambda: outgoing.full_url
            return response

        admin_request = patch.object(correction_service, "urlopen", side_effect=admin_response)
        self.admin_request = admin_request.start()
        self.addCleanup(admin_request.stop)

    def tearDown(self):
        self.app.extensions["correction_engine"].dispose()
        self.temp_dir.cleanup()

    def test_initialization_creates_current_correction_schema(self):
        schema = inspect(self.app.extensions["correction_engine"])
        for table, field in (
            ("question_corrections", "grade_percentage"),
            ("exam_publications", "last_synced_at"),
            ("exam_correction_pdfs", "unidentified_pages_confirmed"),
            ("sheet_incidents", "confirmed"),
            ("sheet_incidents", "reported_answer_id"),
            ("sheet_incidents", "resolved"),
        ):
            self.assertIn(field, {column["name"] for column in schema.get_columns(table)})

    def test_internal_scan_stats_count_each_complete_or_incomplete_pdf_once(self):
        with self.session_factory.begin() as session:
            session.add_all([
                ExamCorrectionPdf(
                    exam_id=81001, filename="complete.pdf", pdf_file=b"complete",
                    sheets=[
                        ScannedSheet(sheet_id=41, ready=True, review_issues=[]),
                        ScannedSheet(sheet_id=42, ready=True, review_issues=[]),
                    ],
                ),
                ExamCorrectionPdf(
                    exam_id=81001, filename="incomplete.pdf", pdf_file=b"incomplete",
                    needs_review=True,
                    review_issues=[{"reason": "missing_page_qr", "details": {"pdf_page": 9}}],
                    sheets=[
                        ScannedSheet(sheet_id=43, ready=False, review_issues=[]),
                        ScannedSheet(sheet_id=44, ready=False, review_issues=[]),
                    ],
                ),
                ExamCorrectionPdf(
                    exam_id=81001, filename="unidentified.pdf", pdf_file=b"unidentified",
                    needs_review=True,
                    review_issues=[{"reason": "missing_page_qr", "details": {"pdf_page": 1}}],
                ),
                ExamCorrectionPdf(
                    exam_id=81002, filename="other-exam.pdf", pdf_file=b"other",
                    sheets=[ScannedSheet(sheet_id=45, ready=True, review_issues=[])],
                ),
            ])

        path = "/internal/exams/81001/scan-stats"
        unauthorized = self.app.test_client().get(path)
        self.assertEqual(unauthorized.status_code, 403)

        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            "complete_pdf_count": 1,
            "missing_pages_pdf_count": 2,
        })
        aggregate = "/internal/exams/scan-stats"
        self.assertEqual(self.app.test_client().get(aggregate).status_code, 403)
        self.assertEqual(self.client.get(aggregate).json, {
            "81001": {"complete_pdf_count": 1, "missing_pages_pdf_count": 2},
            "81002": {"complete_pdf_count": 1, "missing_pages_pdf_count": 0},
        })

        invalid = self.client.get(path + "?unexpected=1")
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.get_json(), {"error": "invalid_request"})

    def signed_client(self, salt=correction_service.ADMIN_TOKEN_SALT, user_id=1000, *, app=None):
        app = app or self.app
        token = URLSafeTimedSerializer(app.config["CORRECTION_PROXY_SECRET"], salt=salt).dumps(str(user_id))
        client = app.test_client()
        client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        return client

    def professor_client(self, user_id=82001, salt=correction_service.GRADE_ANSWER_TOKEN_SALT, *, app=None):
        return self.signed_client(salt, user_id, app=app)

    @staticmethod
    def qr_image(payload):
        qr = cv2.QRCodeEncoder_create().encode(payload)
        qr = cv2.copyMakeBorder(qr, 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=255)
        qr = cv2.resize(qr, None, fx=8, fy=8, interpolation=cv2.INTER_NEAREST)
        return cv2.imencode(".png", qr)[1].tobytes()

    @classmethod
    def make_scan(cls, payloads):
        with pymupdf.open() as document:
            for payload in payloads:
                page = document.new_page(width=300, height=400)
                page.insert_text((110, 110), "Scanned content")
                for corner, code in enumerate(payload.split("|") if payload else []):
                    x = 18 + corner * 190
                    page.insert_image(pymupdf.Rect(x, 18, x + 72, 90), stream=cls.qr_image(code))
            return document.tobytes()

    @classmethod
    def make_pdf(cls, page_count):
        return cls.make_scan(f"{index // 4 + 1}:7:{index % 4 + 1}" for index in range(page_count))

    def upload_pdf(self, contents, filename="scan.pdf"):
        return self.client.post(
            "/scans/upload",
            data={
                "exam_id": "81001",
                "file": (io.BytesIO(contents), filename),
            },
            content_type="multipart/form-data",
        )

    def assign_professor(self, question_number=1, exam_id=81001, professor_id=None):
        response = self.client.post("/assignments", data={
            "exam_id": str(exam_id),
            "professor_id": str(professor_id if professor_id is not None else 82000 + question_number),
            "question_number": str(question_number),
        })
        self.assertEqual(response.status_code, 302)

    def store_answers_for_distribution(self, exam_id, sheet_ids):
        sheet_ids = tuple(sheet_ids)
        with pymupdf.open() as document:
            document.new_page()
            page_pdf = document.tobytes()
        with self.session_factory.begin() as session:
            session.add(ExamCorrectionPdf(
                exam_id=exam_id, filename="scan.pdf", pdf_file=f"scan:{sheet_ids}".encode(),
                corrections=[
                    QuestionCorrection(
                        sheet_id=sheet_id, question_number=number, page_pdf_file=page_pdf, page_png_file=b"png",
                    )
                    for sheet_id in sheet_ids for number in range(1, 5)
                ],
            ))

    def store_graded_sheet(self, exam_id=81001, sheet_id=41):
        with pymupdf.open() as document:
            document.new_page()
            page_pdf = document.tobytes()
        with self.session_factory.begin() as session:
            session.add(ExamCorrectionPdf(
                exam_id=exam_id,
                filename="scan.pdf",
                pdf_file=f"scan-{sheet_id}".encode(),
                corrections=[
                    QuestionCorrection(
                        sheet_id=sheet_id,
                        question_number=question,
                        professor_id=82000 + question,
                        page_pdf_file=page_pdf,
                        page_png_file=b"png",
                        evaluated=True,
                        grade=10.0,
                        grade_percentage=25.0,
                        grade_revision=1,
                        synced_grade_revision=1,
                        comment="Original",
                    )
                    for question in range(1, 5)
                ],
            ))

    def test_student_resolution_pdf_requires_all_synced_grades_and_includes_feedback(self):
        source_pages = []
        for question in range(1, 5):
            with pymupdf.open() as document:
                page = document.new_page(width=300, height=400)
                page.insert_text((20, 35), f"Answer page Q{question}")
                source_pages.append(document.tobytes())

        with self.session_factory.begin() as session:
            session.add(ExamCorrectionPdf(
                exam_id=42,
                filename="scan.pdf",
                pdf_file=b"source",
                corrections=[
                    QuestionCorrection(
                        sheet_id=702,
                        question_number=question,
                        page_pdf_file=source_pages[question - 1],
                        page_png_file=b"png",
                        evaluated=True,
                        grade=question * 2.5,
                        grade_percentage=question * 10.0,
                        grade_revision=1,
                        synced_grade_revision=1,
                        comment=f"Comentário da questão {question}",
                    )
                    for question in range(1, 5)
                ],
            ))

        route = "/internal/exams/42/sheets/702/correction.pdf"
        self.app.config["GRADES_CORRECTION_SECRET"] = "test-grades-secret"
        unauthorized = self.app.test_client().get(route)
        self.assertEqual(unauthorized.status_code, 403)

        response = self.app.test_client().get(
            route, headers={"Authorization": "Bearer test-grades-secret"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/pdf")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        with pymupdf.open(stream=response.data, filetype="pdf") as document:
            self.assertEqual(document.page_count, 4)
            for question, page in enumerate(document, start=1):
                text = page.get_text().replace("\u00a0", " ")
                self.assertIn(f"Answer page Q{question}", text)
                self.assertIn(f"Comentário da questão {question}", text)
                self.assertIn("Classificação:", text)

        with self.session_factory.begin() as session:
            answer = session.scalar(select(QuestionCorrection).where(
                QuestionCorrection.exam_id == 42,
                QuestionCorrection.sheet_id == 702,
                QuestionCorrection.question_number == 4,
            ))
            answer.synced_grade_revision = 0
        incomplete_sync = self.app.test_client().get(
            route, headers={"Authorization": "Bearer test-grades-secret"},
        )
        self.assertEqual(incomplete_sync.status_code, 409)

        with self.session_factory.begin() as session:
            answer = session.scalar(select(QuestionCorrection).where(
                QuestionCorrection.exam_id == 42,
                QuestionCorrection.sheet_id == 702,
                QuestionCorrection.question_number == 4,
            ))
            answer.synced_grade_revision = answer.grade_revision
            answer.comment = "Comentário demasiado longo. " * 1000
        oversized_comment = self.app.test_client().get(
            route, headers={"Authorization": "Bearer test-grades-secret"},
        )
        self.assertEqual(oversized_comment.status_code, 422)

    def test_student_resolution_pdf_uses_reviewed_grades_and_comments(self):
        source_pages = []
        for question in range(1, 5):
            with pymupdf.open() as document:
                page = document.new_page(width=300, height=400)
                page.insert_text((20, 35), f"Answer page Q{question}")
                source_pages.append(document.tobytes())

        with self.session_factory.begin() as session:
            source = ExamCorrectionPdf(
                exam_id=42,
                filename="scan.pdf",
                pdf_file=b"source",
                corrections=[
                    QuestionCorrection(
                        sheet_id=702,
                        question_number=question,
                        page_pdf_file=source_pages[question - 1],
                        page_png_file=b"png",
                        evaluated=True,
                        grade=5.0,
                        grade_percentage=20.0,
                        grade_revision=1,
                        synced_grade_revision=1,
                        comment=f"Original comment Q{question}",
                    )
                    for question in range(1, 5)
                ],
            )
            session.add(source)
            session.flush()
            review_request = ReviewRequest(
                exam_id=42,
                sheet_id=702,
                reviewer_id=82005,
                review_pdf_file=correction_service.build_student_correction_pdf(source.corrections, {
                    answer.question_number: (20.0 + answer.question_number, f"Reviewed comment Q{answer.question_number}")
                    for answer in source.corrections
                }),
                status="completed",
                requested_at=correction_service.current_utc_time(),
                completed_at=correction_service.current_utc_time(),
            )
            session.add(review_request)
            session.flush()
            session.add_all(
                QuestionReview(
                    review_request_id=review_request.id,
                    question_correction_id=answer.id,
                    grade=20.0 + answer.question_number,
                    comment=f"Reviewed comment Q{answer.question_number}",
                )
                for answer in source.corrections
            )

        self.app.config["GRADES_CORRECTION_SECRET"] = "test-grades-secret"
        response = self.app.test_client().get(
            "/internal/exams/42/sheets/702/correction.pdf?version=review",
            headers={"Authorization": "Bearer test-grades-secret"},
        )
        self.assertEqual(response.status_code, 200)
        with pymupdf.open(stream=response.data, filetype="pdf") as document:
            self.assertEqual(document.page_count, 4)
            for question, page in enumerate(document, start=1):
                text = page.get_text().replace("\u00a0", " ")
                self.assertIn(f"Classificação da revisão: {20 + question} pontos", text)
                self.assertIn(f"Reviewed comment Q{question}", text)
                self.assertNotIn("Original comment", text)
                self.assertNotIn("Classificação: 5 pontos", text)

    def test_internal_answer_lists_only_show_the_signed_professors_work(self):
        secret = "test-correction-secret"
        self.app.config["CORRECTION_PROXY_SECRET"] = secret
        with self.session_factory.begin() as session:
            first = ExamCorrectionPdf(exam_id=42, filename="first.pdf", pdf_file=b"source")
            second = ExamCorrectionPdf(exam_id=43, filename="second.pdf", pdf_file=b"source")
            records = (
                (first, 1, 1, False),
                (first, 1, 2, False),
                (first, 1, 3, False),
                (first, 2, 1, True),
                (second, 3, 1, False),
                (first, 2, 2, True),
            )
            answers = [QuestionCorrection(
                source=source, sheet_id=sheet, question_number=question, page_pdf_file=b"pdf", page_png_file=b"png",
                professor_id=({1: 2001, 2: 2002}.get(question) if source is first else 2002),
                evaluated=evaluated, grade=question - 1 if evaluated else None,
                grade_percentage=(question - 1) * 4 if evaluated else None,
                grade_revision=1 if evaluated else 0,
                comment=f"Comentário da questão {question}" if evaluated else "",
            ) for source, sheet, question, evaluated in records]
            session.add_all(answers)
            session.add_all((
                ProfessorAssignment(exam_id=42, question_number=1, professor_id=2001),
                ProfessorAssignment(exam_id=42, question_number=2, professor_id=2002),
                ProfessorAssignment(exam_id=43, question_number=1, professor_id=2002),
            ))
            session.flush()
            cells = [f'href="/answers/{answer.id}/correct"' for answer in answers]

        for suffix, purpose, edit_label, visible_rows in (
            ("", "pending-answers", "Corrigir resposta", {2001: {0}, 2002: {1, 4}, 2003: set()}),
            ("/corrected", "corrected-answers", "Ver ou editar correção", {2001: {3}, 2002: {5}, 2003: set()}),
        ):
            signer = URLSafeTimedSerializer(secret, salt=f"correction.{purpose}")
            for professor_id, visible in visible_rows.items():
                with self.subTest(professor_id=professor_id, purpose=purpose):
                    token = signer.dumps(str(professor_id))
                    response = self.client.get(
                        f"/answers{suffix}", headers={"Authorization": f"Bearer {token}"},
                    )
                    self.assertEqual(response.status_code, 200)
                    for index, cell in enumerate(cells):
                        self.assertEqual(cell in response.text, index in visible)
                    self.assertNotIn('href="/assignments"', response.text)
                    self.assertEqual(edit_label in response.text, bool(visible))
                    self.assertEqual("Abrir página em PDF" in response.text, bool(visible))
                    self.assertEqual("Abrir imagem" in response.text, bool(visible))
                    for index, question in ((3, 1), (5, 2)):
                        self.assertEqual(f"Comentário da questão {question}" in response.text, index in visible)

    def test_internal_pending_answers_requires_an_unexpired_signature(self):
        path = "/answers"
        self.app.config["CORRECTION_PROXY_SECRET"] = None
        self.assertEqual(self.client.get(path).status_code, 503)
        secret = "test-correction-secret"
        self.app.config["CORRECTION_PROXY_SECRET"] = secret
        self.assertEqual(self.client.get(path).status_code, 403)
        wrong_key = URLSafeTimedSerializer("wrong-test-secret", salt="correction.pending-answers")
        signer = URLSafeTimedSerializer(secret, salt="correction.pending-answers")
        with patch("itsdangerous.timed.time.time", return_value=1):
            expired = signer.dumps("2001")
        for token in (wrong_key.dumps("2001"), expired):
            response = self.client.get(path, headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(response.status_code, 403)

    def test_direct_routes_require_the_proxy_token_for_the_correct_role(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        self.assign_professor()
        anonymous = self.app.test_client()
        denied = anonymous.get("/")
        self.assertEqual(denied.status_code, 403)
        self.assertIn("Serviço de correção", denied.text)
        self.assertIn('class="authorization-divider"', denied.text)
        self.assertIn("É necessária uma autorização válida do Proxy.", denied.text)
        self.assertNotIn("<nav", denied.text)
        self.assertNotIn("<a href=", denied.text)
        self.assertIn("<nav", self.client.get("/").text)
        prefix = {"X-Forwarded-Prefix": "/correction"}
        administration = (
            ("GET", "/scans/1/validation.csv"),
            ("GET", "/scans/1/original.pdf"), ("GET", "/scans"),
            ("POST", "/scans/upload"), ("POST", "/assignments"),
        )
        professor = self.professor_client(salt=correction_service.ANSWER_PAGE_TOKEN_SALT)
        for method, path in administration:
            with self.subTest(method=method, path=path):
                self.assertEqual(anonymous.open(path, method=method, headers=prefix).status_code, 403)
                self.assertEqual(professor.open(path, method=method).status_code, 403)
        for method, path in (
            ("GET", "/answers"), ("GET", "/answers/corrected"), ("GET", "/answers/1/page.pdf"),
            ("GET", "/answers/1/page.png"), ("POST", "/answers/1/correct"),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(anonymous.open(path, method=method, headers=prefix).status_code, 403)
                self.assertEqual(self.client.open(path, method=method).status_code, 403)
        self.assertEqual(self.client.get("/scans/1/original.pdf").status_code, 200)

    def test_internal_answer_page_only_serves_the_signed_professors_assigned_files(self):
        secret = "test-correction-secret"
        self.app.config["CORRECTION_PROXY_SECRET"] = secret
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        self.assign_professor(question_number=1, professor_id=2001)
        self.assign_professor(question_number=2, professor_id=2002)
        with self.session_factory() as session:
            pages = {
                answer.question_number: (answer.id, answer.page_pdf_file, answer.page_png_file)
                for answer in session.scalars(select(QuestionCorrection))
            }
        signer = URLSafeTimedSerializer(secret, salt="correction.answer-page")
        base = "/answers"

        for professor, own_question, other_question in ((2001, 1, 2), (2002, 2, 1)):
            headers = {"Authorization": f"Bearer {signer.dumps(str(professor))}"}
            answer_id, pdf, png = pages[own_question]
            for extension, mimetype, expected in (("pdf", "application/pdf", pdf), ("png", "image/png", png)):
                with self.subTest(professor=professor, extension=extension):
                    with self.client.get(f"{base}/{answer_id}/page.{extension}", headers=headers) as response:
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.mimetype, mimetype)
                        self.assertEqual(response.data, expected)
                    for denied in (pages[other_question][0], pages[3][0], 999, 2**63):
                        response = self.client.get(f"{base}/{denied}/page.{extension}", headers=headers)
                        self.assertEqual(response.status_code, 404)

        listing_signer = URLSafeTimedSerializer(secret, salt="correction.pending-answers")
        listing_token = listing_signer.dumps("2001")
        response = self.client.get(f"{base}/{pages[1][0]}/page.pdf", headers={"Authorization": f"Bearer {listing_token}"})
        self.assertEqual(response.status_code, 403)

    def test_internal_correction_checks_the_current_assignment_before_saving(self):
        secret = "test-correction-secret"
        self.app.config["CORRECTION_PROXY_SECRET"] = secret
        signer = URLSafeTimedSerializer(secret, salt="correction.grade-answer")
        first = {"Authorization": f"Bearer {signer.dumps('2001')}"}
        second = {"Authorization": f"Bearer {signer.dumps('2002')}"}
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        self.assign_professor(question_number=1, professor_id=2001)
        with self.session_factory() as session:
            answer_id = session.scalar(select(QuestionCorrection.id).where(QuestionCorrection.question_number == 1))
        path = f"/answers/{answer_id}/correct"
        success = f"{path}/success"
        fields = {"grade": "0", "comment": "Resposta incompleta"}

        with self.client.get(path, headers=first) as form:
            self.assertEqual(form.status_code, 200)
            self.assertIn(f'src="/answers/{answer_id}/page.png"', form.text)
        self.assertEqual(self.client.get(path, headers=second).status_code, 404)
        self.assertEqual(self.client.get(success, headers=first).status_code, 404)

        self.assertEqual(self.client.post("/assignments", data={
            "exam_id": "81001", "professor_id": "2002", "question_number": "1",
            "action": "assign_sheet", "sheet_id": "1",
        }).status_code, 302)
        self.assertEqual(self.client.post(path, data=fields, headers=first).status_code, 404)
        invalid = self.client.post(path, data={**fields, "grade": "-1"}, headers=second)
        self.assertEqual(invalid.status_code, 200)
        self.assertIn("percentagem deve ser um número finito entre 0 e 100", invalid.text)
        with self.session_factory() as session:
            self.assertFalse(session.get(QuestionCorrection, answer_id).evaluated)

        saved = self.client.post(path, data=fields, headers=second)
        self.assertEqual(saved.status_code, 303)
        self.assertEqual(saved.headers["Location"], success)
        self.assertEqual(self.client.get(success, headers=first).status_code, 404)
        for _ in range(2):
            confirmation = self.client.get(success, headers=second)
            self.assertIn("Correção guardada com sucesso.", confirmation.text)
            self.assertIn("Resposta incompleta", confirmation.text)
            self.assertIn(f'action="/answers/{answer_id}/correct"', confirmation.text)
        with self.session_factory() as session:
            answer = session.get(QuestionCorrection, answer_id)
            self.assertTrue(answer.evaluated)
            self.assertEqual(answer.grade, 0)
            self.assertEqual(answer.comment, fields["comment"])

    '''
        Verify that all main correction pages load without a secret key
        or initial error and success paragraphs.
    '''
    def test_required_pages_load(self):
        self.assertIsNone(self.app.secret_key)
        for path, client in (
            ("/", self.client),
            ("/assignments", self.client),
            ("/scans/upload", self.client),
            ("/answers", self.professor_client(salt=correction_service.PENDING_ANSWERS_TOKEN_SALT)),
            ("/answers/corrected", self.professor_client(salt=correction_service.CORRECTED_ANSWERS_TOKEN_SALT)),
            ("/scans", self.client),
        ):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn('<html lang="pt-PT">', response.text)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertNotIn(b'<p class="error"', response.data)
                self.assertNotIn(b'<p class="success"', response.data)

    '''
        Verify that an empty dashboard shows zero counts and progress, an empty
        state, and links to every correction action.
    '''
    def test_home_handles_empty_data_and_links_to_correction_actions(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        for count_id in ("pdf-count", "page-count", "corrected-count", "pending-count"):
            self.assertIn(f'id="{count_id}">0</dd>'.encode(), response.data)
        self.assertIn(b'id="completion-percent">0%</span>', response.data)
        self.assertIn(b'<progress value="0" max="1"', response.data)
        self.assertIn(b'id="empty-state"', response.data)
        for path in ("/assignments", "/scans/upload", "/scans"):
            self.assertIn(f'href="{path}"'.encode(), response.data)

    def test_home_in_portal_links_to_administrative_actions(self):
        response = self.client.get("/", headers={"X-Forwarded-Prefix": "/correction"})

        self.assertEqual(response.status_code, 200)
        for path in ("/assignments", "/scans/upload", "/scans"):
            self.assertIn(f'class="correction-card" href="/correction{path}"'.encode(), response.data)
        for path in ("/answers", "/answers/corrected"):
            self.assertNotIn(f'href="/correction{path}"'.encode(), response.data)

    '''
        Verify that a zero grade counts as a completed correction and dashboard
        counts and progress advance from 25 percent to full completion.
    '''
    def test_home_progress_updates_for_zero_grade_and_completed_corrections(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        for question_number in range(1, 5):
            self.assign_professor(question_number)
        with self.session_factory() as session:
            answer_ids = session.scalars(
                select(QuestionCorrection.id).order_by(QuestionCorrection.id)
            ).all()
        self.assertEqual(self.professor_client().post(
            f"/answers/{answer_ids[0]}/correct", data={"grade": "0"}
        ).status_code, 303)

        response = self.client.get("/")
        self.assertIn(b'id="pdf-count">1</dd>', response.data)
        self.assertIn(b'id="page-count">4</dd>', response.data)
        self.assertIn(b'id="corrected-count">1</dd>', response.data)
        self.assertIn(b'id="pending-count">3</dd>', response.data)
        self.assertIn(b'id="completion-percent">25%</span>', response.data)
        self.assertIn(b'<progress value="1" max="4"', response.data)
        self.assertNotIn(b'id="empty-state"', response.data)

        for professor_id, answer_id in enumerate(answer_ids[1:], start=82002):
            self.assertEqual(self.professor_client(professor_id).post(
                f"/answers/{answer_id}/correct", data={"grade": "10"}
            ).status_code, 303)
        response = self.client.get("/")
        self.assertIn(b'id="corrected-count">4</dd>', response.data)
        self.assertIn(b'id="pending-count">0</dd>', response.data)
        self.assertIn(b'id="completion-percent">100%</span>', response.data)
        self.assertIn(b'<progress value="4" max="4"', response.data)
        self.assertIn("Todas as respostas disponíveis foram corrigidas.".encode(), response.data)

    def test_assignment_form_lists_scheduled_exams_from_admin(self):
        response = self.client.get("/assignments", headers={"X-Forwarded-Prefix": "/correction"})

        self.assertEqual(response.status_code, 200)
        self.assertIn('action="/correction/assignments"', response.text)
        self.assertIn('<select name="exam_id" required>', response.text)
        self.assertIn('<option value="81001">Aplicações Distribuídas · 16/12/2026 às 10:00</option>', response.text)
        self.assertIn('<option value="81002">Aplicações Distribuídas · 17/12/2026 às 10:00</option>', response.text)
        self.admin_request.assert_called_once()
        request = self.admin_request.call_args.args[0]
        self.assertEqual(request.full_url, "http://admin.test/internal/exams")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-correction-secret")

    def test_assignment_form_uses_only_the_course_of_the_selected_exam(self):
        self.admin_exams[1]["course_id"] = "11"
        self.professors = [{"professor_id": "82001", "name": "Ana"}]
        response = self.client.get("/assignments?exam_id=81002&course_id=999")
        self.assertEqual(response.status_code, 200)
        self.assertIn('<option value="82001">Ana</option>', response.text)
        self.assertIn('name="exam_id" value="81002"', response.text)
        self.assertNotIn('name="professor_id" type="number"', response.text)
        outgoing = self.admin_request.call_args.args[0]
        self.assertEqual(outgoing.full_url, "http://proxy.test/internal/user/professors?course_id=11")
        self.assertEqual(outgoing.get_header("Authorization"), "Bearer test-correction-secret")

    def test_assignment_form_distinguishes_no_professors_from_unavailable_lookup(self):
        self.store_answers_for_distribution(81001, [1])
        self.professors.clear()
        empty = self.client.get("/assignments?exam_id=81001")
        self.assertEqual(empty.status_code, 200)
        self.assertIn("Ainda não há professores associados a esta disciplina.", empty.text)

        self.professors = None
        unavailable = self.client.get("/assignments?exam_id=81001")
        self.assertEqual(unavailable.status_code, 503)
        self.assertIn("Não foi possível carregar os professores da disciplina.", unavailable.text)
        for response in (empty, unavailable):
            for action in ("distribute", "rebalance", "assign_sheet"):
                self.assertIn(f'name="action" value="{action}" disabled', response.text)

    def test_assignment_form_distinguishes_empty_list_from_unavailable_admin(self):
        self.admin_exams.clear()
        empty = self.client.get("/assignments")
        self.assertEqual(empty.status_code, 200)
        self.assertIn("Ainda não há exames agendados.", empty.text)
        self.assertIn('<button type="submit" disabled>', empty.text)

        self.admin_request.side_effect = ConnectionRefusedError
        unavailable = self.client.post("/assignments", data={
            "exam_id": "81001", "professor_id": "82001", "question_number": "1",
        })
        self.assertEqual(unavailable.status_code, 503)
        self.assertIn("Não foi possível carregar os exames agendados.", unavailable.text)
        self.assertIn('<button type="submit" disabled>', unavailable.text)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(ProfessorAssignment.id)))

    def test_assignment_rechecks_eligibility_using_the_exams_course(self):
        self.admin_exams[0]["course_id"] = "11"
        self.assign_professor(professor_id=82001)
        self.assertIn('<option value="82002">Professor 82002</option>',
                      self.client.get("/assignments?exam_id=81001").text)
        self.professors = [{"professor_id": "82001", "name": "Professor 82001"}]
        self.admin_request.reset_mock()

        response = self.client.post("/assignments", data={
            "exam_id": "81001", "professor_id": "82002", "question_number": "1", "course_id": "99",
        })

        self.assertEqual(response.status_code, 422)
        self.assertIn("Seleciona um professor associado à disciplina do exame.", response.text)
        self.assertEqual(
            [call.args[0].full_url for call in self.admin_request.call_args_list],
            ["http://admin.test/internal/exams", "http://proxy.test/internal/user/professors?course_id=11"],
        )
        with self.session_factory() as session:
            rows = session.scalars(select(ProfessorAssignment)).all()
            self.assertEqual([(row.question_number, row.professor_id) for row in rows], [(1, 82001)])

    def test_manual_reassignment_balances_pending_answers_for_question(self):
        self.store_answers_for_distribution(81001, (41, 42, 43, 44))
        self.professors = [
            {"professor_id": str(identifier), "name": f"Professor {identifier}"}
            for identifier in range(82001, 82005)
        ]
        distributed = self.client.post("/assignments", data={
            "exam_id": "81001", "action": "distribute",
        })
        self.assertEqual(distributed.status_code, 302)
        self.professors.append({"professor_id": "83000", "name": "Professor 83000"})

        reassigned = self.client.post("/assignments", data={
            "exam_id": "81001", "professor_id": "83000", "question_number": "1",
        })
        self.assertEqual(reassigned.status_code, 302)

        with self.session_factory() as session:
            owners = session.scalars(select(QuestionCorrection.professor_id).where(
                QuestionCorrection.exam_id == 81001,
                QuestionCorrection.question_number == 1,
            )).all()
            members = session.scalars(select(ProfessorAssignment.professor_id).where(
                ProfessorAssignment.exam_id == 81001,
                ProfessorAssignment.question_number == 1,
            )).all()
        self.assertEqual(Counter(owners), {82001: 2, 83000: 2})
        self.assertEqual(set(members), {82001, 83000})

    def test_manual_reassignment_keeps_corrected_answers_locked(self):
        self.store_answers_for_distribution(81001, (41,))
        self.assign_professor(question_number=1, professor_id=82001)
        with self.session_factory.begin() as session:
            answer = session.scalar(select(QuestionCorrection).where(
                QuestionCorrection.exam_id == 81001,
                QuestionCorrection.question_number == 1,
            ))
            answer.evaluated = True
            answer.grade = 0
            answer.grade_percentage = 0
            answer.grade_revision = 1
            answer.synced_grade_revision = 1

        response = self.client.post("/assignments", data={
            "exam_id": "81001", "professor_id": "82002", "question_number": "1",
        })

        self.assertEqual(response.status_code, 200)
        self.assertIn("Todas as respostas desta questão já estão corrigidas. A atribuição está bloqueada.", response.text)
        with self.session_factory() as session:
            answer = session.scalar(select(QuestionCorrection).where(
                QuestionCorrection.exam_id == 81001,
                QuestionCorrection.question_number == 1,
            ))
            assignment = session.scalar(select(ProfessorAssignment).where(
                ProfessorAssignment.exam_id == 81001,
                ProfessorAssignment.question_number == 1,
            ))
        self.assertEqual(answer.professor_id, 82001)
        self.assertEqual(assignment.professor_id, 82001)

    def test_assignment_leaves_current_professor_when_lookup_is_unavailable(self):
        self.assign_professor(professor_id=82001)
        self.professors = None

        response = self.client.post("/assignments", data={
            "exam_id": "81001", "professor_id": "82002", "question_number": "1",
        })

        self.assertEqual(response.status_code, 503)
        self.assertIn("Não foi possível carregar os professores da disciplina.", response.text)
        with self.session_factory() as session:
            rows = session.scalars(select(ProfessorAssignment)).all()
            self.assertEqual([(row.question_number, row.professor_id) for row in rows], [(1, 82001)])

    def test_automatic_distribution_keeps_each_professor_on_one_question(self):
        for exam_id, professor_count, expected_loads in (
            (81001, 14, Counter({25: 8, 33: 4, 34: 2})),
            (81002, 16, Counter({25: 16})),
        ):
            with self.subTest(professor_count=professor_count):
                self.store_answers_for_distribution(exam_id, range(1, 101))
                self.professors = [
                    {"professor_id": str(identifier), "name": f"Professor {identifier}"}
                    for identifier in range(82001, 82001 + professor_count)
                ]
                page = self.client.get(f"/assignments?exam_id={exam_id}")
                self.assertIn('value="distribute">Atribuir Professores</button>', page.text)
                response = self.client.post(
                    "/assignments", data={"exam_id": str(exam_id), "action": "distribute"}, follow_redirects=True,
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn("Respostas atribuídas ou redistribuídas: 400.", response.text)
                with self.session_factory() as session:
                    answers = session.scalars(
                        select(QuestionCorrection).join(ExamCorrectionPdf).where(ExamCorrectionPdf.exam_id == exam_id)
                    ).all()
                loads = Counter(answer.professor_id for answer in answers)
                self.assertEqual(set(loads), set(range(82001, 82001 + professor_count)))
                self.assertEqual(Counter(loads.values()), expected_loads)
                questions_by_professor = defaultdict(set)
                for answer in answers:
                    questions_by_professor[answer.professor_id].add(answer.question_number)
                self.assertTrue(all(len(questions) == 1 for questions in questions_by_professor.values()))
                self.assertEqual(Counter(answer.question_number for answer in answers), {q: 100 for q in range(1, 5)})
                if professor_count == 16:
                    self.professors.extend(
                        {"professor_id": str(identifier), "name": f"Professor {identifier}"}
                        for identifier in range(82017, 82041)
                    )
                    page = self.client.get(f"/assignments?exam_id={exam_id}")
                    self.assertIn('value="distribute">Atribuir Professores</button>', page.text)
                    response = self.client.post("/assignments", data={
                        "exam_id": str(exam_id), "action": "distribute",
                    }, follow_redirects=True)
                    self.assertIn("Respostas atribuídas ou redistribuídas: 240.", response.text)
                    with self.session_factory() as session:
                        updated = session.scalars(select(QuestionCorrection).where(
                            QuestionCorrection.exam_id == exam_id,
                        )).all()
                    self.assertEqual(Counter(Counter(answer.professor_id for answer in updated).values()), {10: 40})
                    for answer in updated:
                        if answer.professor_id in questions_by_professor:
                            self.assertIn(answer.question_number, questions_by_professor[answer.professor_id])

    def test_automatic_distribution_preserves_assignments_and_limits_professor_access(self):
        self.store_answers_for_distribution(81001, range(1, 5))
        self.assign_professor(question_number=1, professor_id=82001)
        self.professors = self.professors[2:6]
        form = {"exam_id": "81001", "action": "distribute"}
        response = self.client.post("/assignments", data=form, follow_redirects=True)
        self.assertIn("Respostas atribuídas ou redistribuídas: 12.", response.text)
        with self.session_factory() as session:
            assigned = dict(session.execute(select(QuestionCorrection.id, QuestionCorrection.professor_id)).all())
        self.assertEqual(Counter(assigned.values()), Counter({82001: 4, 82002: 4, 82003: 4, 82004: 4}))
        answer_id = next(identifier for identifier, professor in assigned.items() if professor == 82002)
        manual = self.client.post("/assignments", data={
            "exam_id": "81001", "professor_id": "82002", "question_number": "3",
        })
        self.assertIn("Este professor já está atribuído a outra questão deste exame.", manual.text)

        def professor_headers(salt, professor_id):
            token = URLSafeTimedSerializer(self.app.config["CORRECTION_PROXY_SECRET"], salt=salt).dumps(str(professor_id))
            return {"Authorization": f"Bearer {token}"}

        answer_url = f"/answers/{answer_id}"
        for suffix, salt in (("correct", correction_service.GRADE_ANSWER_TOKEN_SALT),
                             ("page.pdf", correction_service.ANSWER_PAGE_TOKEN_SALT)):
            self.assertEqual(self.client.get(f"{answer_url}/{suffix}", headers=professor_headers(salt, 82002)).status_code, 200)
            self.assertEqual(self.client.get(f"{answer_url}/{suffix}", headers=professor_headers(salt, 82003)).status_code, 404)
        grade_headers = professor_headers(correction_service.GRADE_ANSWER_TOKEN_SALT, 82002)
        self.assertEqual(self.client.post(f"{answer_url}/correct", data={"grade": "0"}, headers=grade_headers).status_code, 303)

        repeat = self.client.post("/assignments", data=form, follow_redirects=True)
        self.assertIn("A distribuição já está equilibrada.", repeat.text)
        self.store_answers_for_distribution(81001, (5,))
        professors, self.professors = self.professors, None
        self.assertEqual(self.client.post("/assignments", data=form).status_code, 503)
        self.professors = professors
        later = self.client.post("/assignments", data=form, follow_redirects=True)
        self.assertIn("Respostas atribuídas ou redistribuídas: 4.", later.text)
        with self.session_factory() as session:
            current = dict(session.execute(select(QuestionCorrection.id, QuestionCorrection.professor_id)).all())
            self.assertEqual({identifier: current[identifier] for identifier in assigned}, assigned)
            self.assertEqual(session.get(QuestionCorrection, answer_id).grade, 0)

    def test_automatic_distribution_leaves_questions_free_when_there_are_too_few_professors(self):
        self.store_answers_for_distribution(81001, range(1, 3))
        professors = self.professors
        self.professors = professors[:2]
        form = {"exam_id": "81001", "action": "distribute"}

        first = self.client.post("/assignments", data=form, follow_redirects=True)
        self.assertIn("Respostas atribuídas ou redistribuídas: 4.", first.text)
        self.assertIn("Respostas por atribuir: 4.", first.text)
        repeat = self.client.post("/assignments", data=form, follow_redirects=True)
        self.assertIn("Faltam professores disponíveis para as questões por atribuir.", repeat.text)
        self.professors = professors[:4]
        final = self.client.post("/assignments", data=form, follow_redirects=True)
        self.assertIn("Respostas atribuídas ou redistribuídas: 4.", final.text)
        self.assertIn("Todas as respostas digitalizadas deste exame já têm professor.", final.text)
        with self.session_factory() as session:
            pairs = session.execute(select(QuestionCorrection.question_number, QuestionCorrection.professor_id)).all()
            self.assertEqual(set(pairs), {(1, 2001), (2, 2002), (3, 82001), (4, 82002)})

    def test_automatic_distribution_requires_scans_and_eligible_professors(self):
        form = {"exam_id": "81001", "action": "distribute"}
        self.assertEqual(self.client.post("/assignments", data=form).status_code, 409)
        self.store_answers_for_distribution(81001, (1,))
        self.professors.clear()
        self.assertEqual(self.client.post("/assignments", data=form).status_code, 422)
        with self.session_factory() as session:
            self.assertEqual(set(session.scalars(select(QuestionCorrection.professor_id))), {None})

    '''
        Verify that a valid professor assignment is saved with confirmation,
        while a question outside 1-4 preserves the form and adds no assignment.
    '''
    def test_assignment_is_saved_and_question_range_is_validated(self):
        response = self.client.post(
            "/assignments",
            data={
                "exam_id": "81001",
                "professor_id": "82001",
                "question_number": "2",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.history[0].status_code, 302)
        self.assertEqual(response.request.path, "/assignments/success")
        self.assertNotIn("Set-Cookie", response.history[0].headers)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertIn("Atribuição do professor guardada com sucesso".encode(), response.data)
        self.assertIn(b'<form method="post" action="/assignments">', response.data)
        self.assertNotIn(
            "Atribuição do professor guardada com sucesso".encode(), self.client.get("/assignments").data
        )

        invalid_response = self.client.post(
            "/assignments",
            data={
                "exam_id": "81001",
                "professor_id": "82002",
                "question_number": "5",
            },
        )
        self.assertIn(b"entre 1 e 4", invalid_response.data)
        self.assertEqual(invalid_response.status_code, 200)
        self.assertNotIn("Location", invalid_response.headers)
        self.assertNotIn("Set-Cookie", invalid_response.headers)
        self.assertIn(b'<option value="81001" selected>', invalid_response.data)
        self.assertIn(b'value="82002"', invalid_response.data)
        with self.session_factory() as session:
            assignments = session.scalars(select(ProfessorAssignment)).all()
            self.assertEqual(len(assignments), 1)
            self.assertEqual(assignments[0].question_number, 2)

    '''
        Verify that assigning a professor to a second question in the same exam
        rejects both new and replacement assignments and preserves existing data.
    '''
    def test_professor_cannot_be_assigned_to_another_question_in_the_same_exam(self):
        self.assign_professor(question_number=1)
        self.assign_professor(question_number=2)
        for question_number in (3, 2):
            with self.subTest(question_number=question_number):
                response = self.client.post("/assignments", data={
                    "exam_id": "81001", "professor_id": "82001",
                    "question_number": str(question_number),
                })
                self.assertEqual(response.status_code, 200)
                self.assertIn("Este professor já está atribuído a outra questão deste exame.".encode(), response.data)
                self.assertNotIn("Location", response.headers)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertIn(b'value="82001"', response.data)
                self.assertIn(f'<option value="{question_number}" selected>'.encode(), response.data)
        with self.session_factory() as session:
            assignments = session.scalars(select(ProfessorAssignment).order_by(
                ProfessorAssignment.question_number
            )).all()
            self.assertEqual([(row.question_number, row.professor_id) for row in assignments],
                             [(1, 82001), (2, 82002)])

    '''
        Verify that a professor may be assigned to questions in different exams.
    '''
    def test_same_professor_can_be_assigned_in_different_exams(self):
        self.assign_professor(question_number=1, professor_id=82001)
        self.assign_professor(question_number=2, exam_id=81002, professor_id=82001)
        with self.session_factory() as session:
            self.assertEqual(len(session.scalars(select(ProfessorAssignment)).all()), 2)

    '''
        Verify that repeating an assignment reports that it already exists and
        preserves its ID and any correction, including zero and positive grades.
    '''
    def test_repeated_assignment_shows_message_without_changing_data(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        self.assign_professor()
        with self.session_factory() as session:
            assignment_id = session.scalar(select(ProfessorAssignment.id))
        for grade in (None, "0", "25"):
            with self.subTest(grade=grade):
                comment = "" if grade is None else f"Correction with grade {grade}"
                if grade is not None:
                    self.assertEqual(self.professor_client().post("/answers/1/correct", data={
                        "grade": grade, "comment": comment,
                    }).status_code, 303)
                response = self.client.post("/assignments", data={
                    "exam_id": "81001", "professor_id": "82001", "question_number": "1",
                })
                self.assertEqual(response.status_code, 200)
                self.assertIn("Este professor já está atribuído à questão.".encode(), response.data)
                self.assertNotIn("Location", response.headers)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertNotIn("Atribuição do professor guardada com sucesso.".encode(), response.data)
                self.assertIn(b'value="81001"', response.data)
                self.assertIn(b'value="82001"', response.data)
                self.assertIn(b'<option value="1" selected>', response.data)
                with self.session_factory() as session:
                    assignments = session.scalars(select(ProfessorAssignment)).all()
                    self.assertEqual(len(assignments), 1)
                    self.assertEqual(assignments[0].id, assignment_id)
                    self.assertEqual(assignments[0].professor_id, 82001)
                    answer = session.get(QuestionCorrection, 1)
                    self.assertEqual(answer.evaluated, grade is not None)
                    self.assertEqual(answer.grade, None if grade is None else float(grade) * 0.4)
                    self.assertEqual(answer.comment, comment)

    '''
        Verify that a selective assignment changes only the chosen answer and
        keeps the former professor in the question group.
    '''
    def test_professor_can_be_changed_for_one_pending_sheet(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(8)).status_code, 302)
        self.assign_professor(professor_id=82001)
        response = self.client.post("/assignments", data={
            "exam_id": "81001", "professor_id": "82005", "question_number": "1",
            "action": "assign_sheet", "sheet_id": "2",
        })
        self.assertEqual(response.status_code, 302)
        response = self.client.post("/assignments", data={
            "exam_id": "81001", "professor_id": "82001", "question_number": "2",
        })
        self.assertIn("Este professor já está atribuído a outra questão deste exame.", response.text)
        with self.session_factory() as session:
            assignment = session.scalar(select(ProfessorAssignment).where(
                ProfessorAssignment.exam_id == 81001,
                ProfessorAssignment.question_number == 1,
                ProfessorAssignment.professor_id == 82001,
            ))
            self.assertEqual(assignment.professor_id, 82001)
        professor = self.professor_client(82005)
        self.assertEqual(professor.get("/answers/1/correct").status_code, 404)
        self.assertIn(b"Professor: 82005.", professor.get("/answers/5/correct").data)

    '''
        Verify that a corrected answer, including a zero grade in another
        scan, retains its professor while pending answers can be redistributed.
    '''
    def test_corrected_answer_retains_professor_after_question_redistribution(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(8)).status_code, 302)
        self.assertEqual(self.upload_pdf(self.make_scan(f"3:7:{question}" for question in range(1, 5))).status_code, 302)
        for question_number, grade, expected_points in ((1, "0", 0), (2, "10", 6)):
            with self.subTest(question_number=question_number, grade=grade):
                self.assign_professor(question_number=question_number)
                answer_id = question_number + 8
                self.assertEqual(self.professor_client(82000 + question_number).post(f"/answers/{answer_id}/correct", data={
                    "grade": grade, "comment": "Original professor correction",
                }).status_code, 303)
                response = self.client.post("/assignments", data={
                    "exam_id": "81001", "question_number": str(question_number),
                    "professor_id": str(82010 + question_number),
                })
                self.assertEqual(response.status_code, 302)
                self.assertNotIn("Set-Cookie", response.headers)
                with self.session_factory() as session:
                    answer = session.get(QuestionCorrection, answer_id)
                    self.assertEqual(answer.professor_id, 82000 + question_number)
                    self.assertEqual(answer.grade, expected_points)
                    self.assertEqual(answer.comment, "Original professor correction")
                    self.assertTrue(answer.evaluated)
                    self.assertFalse(session.get(QuestionCorrection, question_number).evaluated)
                locked = self.client.post("/assignments", data={
                    "exam_id": "81001", "question_number": str(question_number),
                    "professor_id": str(82010 + question_number), "action": "assign_sheet", "sheet_id": "3",
                })
                self.assertIn("Esta resposta já está corrigida.", locked.text)
        self.assign_professor(question_number=3)
        self.assign_professor(question_number=3, professor_id=82013)
        self.assign_professor(question_number=1, exam_id=81002, professor_id=82001)

    '''
        Verify that the database rejects a professor assigned to two questions
        in the same exam while accepting a different professor for the second question.
    '''
    def test_database_rejects_duplicate_professor_assignments(self):
        self.assign_professor()
        with self.assertRaises(IntegrityError):
            with self.session_factory.begin() as session:
                session.add(ProfessorAssignment(exam_id=81001, question_number=2, professor_id=82001))
        self.assign_professor(question_number=2, professor_id=82002)

    '''
        Verify that reassignment waits for a concurrent grading transaction,
        then rejects the change once the grade commits, preserving the original professor.
    '''
    def test_grading_and_professor_reassignment_cannot_bypass_each_other(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        self.assign_professor()
        grading_started = Event()
        reassignment_started = Event()
        finish_grading = Event()
        isfinite = correction_service.math.isfinite

        def pause_grading(value):
            grading_started.set()
            if not finish_grading.wait(5):
                raise RuntimeError("Timed out waiting to finish grading")
            return isfinite(value)

        def observe_reassignment(connection, cursor, statement, parameters, context, executemany):
            if current_thread().name.startswith("assignment-race") and statement == "BEGIN IMMEDIATE":
                reassignment_started.set()

        def save_grade():
            with self.professor_client() as client:
                return client.post("/answers/1/correct", data={"grade": "25"})

        def reassign_professor():
            with self.signed_client() as client:
                return client.post("/assignments", data={
                    "exam_id": "81001", "question_number": "1", "professor_id": "82002",
                })

        engine = self.app.extensions["correction_engine"]
        event.listen(engine, "before_cursor_execute", observe_reassignment)
        try:
            with patch.object(correction_service.math, "isfinite", side_effect=pause_grading):
                with ThreadPoolExecutor(max_workers=2, thread_name_prefix="assignment-race") as executor:
                    grading = executor.submit(save_grade)
                    try:
                        self.assertTrue(grading_started.wait(5))
                        # Ignore the BEGIN issued by the grading request itself.
                        reassignment_started.clear()
                        reassignment = executor.submit(reassign_professor)
                        self.assertTrue(reassignment_started.wait(5))
                        self.assertFalse(reassignment.done())
                    finally:
                        finish_grading.set()
                    self.assertEqual(grading.result(timeout=5).status_code, 303)
                    response = reassignment.result(timeout=5)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("Todas as respostas desta questão já estão corrigidas. A atribuição está bloqueada.".encode(), response.data)
        finally:
            event.remove(engine, "before_cursor_execute", observe_reassignment)
        with self.session_factory() as session:
            self.assertEqual(session.scalar(select(ProfessorAssignment)).professor_id, 82001)
            self.assertEqual(session.get(QuestionCorrection, 1).grade, 10)

    '''
        Verify that uploading four pages saves the source and questions 1-4,
        confirms the page count and serves answer PDFs, PNGs,
        and the original scan.
    '''
    def test_four_page_scan_is_saved_and_pages_are_available(self):
        response = self.upload_pdf(self.make_pdf(4))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/scans/success?scan_id=1")
        self.assertNotIn("Set-Cookie", response.headers)
        confirmation = self.client.get(response.headers["Location"])
        self.assertEqual(confirmation.status_code, 200)
        self.assertIn("PDF carregado com sucesso. 4 páginas prontas para correção.".encode(), confirmation.data)
        self.assertNotIn("Set-Cookie", confirmation.headers)

        with self.session_factory() as session:
            source = session.get(ExamCorrectionPdf, 1)
            answers = session.scalars(
                select(QuestionCorrection).order_by(
                    QuestionCorrection.sheet_id, QuestionCorrection.question_number
                )
            ).all()
            self.assertEqual(source.exam_id, 81001)
            self.assertEqual(source.filename, "scan.pdf")
            self.assertEqual(len(answers), 4)
            self.assertEqual(
                [answer.question_number for answer in answers],
                [1, 2, 3, 4],
            )
            answer_id = answers[0].id

        self.assign_professor()
        professor = self.professor_client(salt=correction_service.ANSWER_PAGE_TOKEN_SALT)
        for suffix, mime_type in (
            ("pdf", "application/pdf"),
            ("png", "image/png"),
        ):
            page_response = professor.get(
                f"/answers/{answer_id}/page.{suffix}"
            )
            self.assertEqual(page_response.status_code, 200)
            self.assertEqual(page_response.mimetype, mime_type)
        self.assertEqual(
            self.client.get("/scans/1/original.pdf").status_code, 200
        )

    def test_scans_in_portal_only_offer_administrative_actions(self):
        self.assign_professor()
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        with self.session_factory() as session:
            self.assertEqual(set(session.scalars(select(QuestionCorrection.professor_id))), {None})
        self.assign_professor()
        headers = {"X-Forwarded-Prefix": "/correction"}

        for path in ("/scans", "/scans/success?scan_id=1"):
            with self.subTest(path=path):
                response = self.client.get(path, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertIn('href="/correction/scans/1/original.pdf"', response.text)
                self.assertIn('href="/correction/assignments">Atribuir professor</a>', response.text)
                self.assertIn("<td>82001</td>", response.text)
                self.assertNotIn('href="/correction/answers/', response.text)

    '''
        Verify that interleaved pages with covers at arbitrary positions are
        grouped by sheet ID and displayed in question order.
    '''
    def test_multiple_sheets_are_ordered_by_qr_sheet_and_question(self):
        columns = inspect(self.app.extensions["correction_engine"]).get_columns(
            "question_corrections"
        )
        self.assertTrue({"sheet_number", "page_number"}.isdisjoint(column["name"] for column in columns))
        scan = self.make_scan((
            "82:7:2", "41:7:4", "41:7:1", "82:7", "41:7:2", "82:7:4", "41:7", "82:7:3", "41:7:3", "82:7:1"
        ))
        self.assertEqual(self.upload_pdf(scan).status_code, 302)
        lookups = [call.args[0] for call in self.admin_request.call_args_list]
        self.assertEqual([lookup.full_url for lookup in lookups], [
            "http://admin.test/internal/exams/81001/sheets/41",
            "http://admin.test/internal/exams/81001/sheets/82",
            "http://presence.test/internal/exams/81001/delivered-sheets",
        ])
        self.assertTrue(all(lookup.get_method() == "GET" for lookup in lookups))
        with self.session_factory() as session:
            answers = session.scalars(select(QuestionCorrection).order_by(
                QuestionCorrection.sheet_id, QuestionCorrection.question_number
            )).all()
            self.assertEqual(
                [(answer.sheet_id, answer.question_number) for answer in answers],
                [(sheet_id, question) for sheet_id in (41, 82) for question in range(1, 5)],
            )
            answer_id = answers[5].id
        listing = self.client.get("/scans").data
        positions = [listing.index(f"<td>1 / {answer.id}</td>".encode()) for answer in answers]
        self.assertEqual(positions, sorted(positions))
        self.assign_professor(question_number=2)
        response = self.professor_client(82002).get(f"/answers/{answer_id}/correct")
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"digitalização 1, resposta {answer_id}.", response.text)

    def test_scan_rejects_the_whole_batch_when_one_sheet_belongs_to_another_exam(self):
        self.sheet_lookups["http://admin.test/internal/exams/81001/sheets/2"] = (
            422, {"error": "sheet_exam_mismatch"},
        )
        response = self.upload_pdf(self.make_pdf(8))
        self.assertEqual(response.status_code, 422)
        self.assertIn("O caderno 2 pertence a outro exame.", response.text)
        self.assertEqual(self.admin_request.call_count, 2)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(ExamCorrectionPdf.id)))
            self.assertIsNone(session.scalar(select(QuestionCorrection.id)))

    def test_scan_requires_a_matching_and_valid_admin_response(self):
        url = "http://admin.test/internal/exams/81001/sheets/1"
        scan = self.make_pdf(4)
        cases = (
            (404, {"error": "exam_not_found"}, 404, "O exame 81001 não está agendado."),
            (404, {"error": "sheet_not_found"}, 404, "Não foi encontrado o caderno 1"),
            (422, {"error": "sheet_course_mismatch"}, 422, "A disciplina do caderno 1 não coincide"),
            (200, {"exam_id": "81001", "sheet_id": "1", "course_id": "8"}, 422, "A disciplina do caderno 1 não coincide"),
            (200, {"exam_id": "81002", "sheet_id": "1", "course_id": "7"}, 503, "Não foi possível confirmar o caderno 1."),
            (200, {"exam_id": "81001", "sheet_id": "1", "course_id": "07"}, 503, "Não foi possível confirmar o caderno 1."),
            (503, {"error": "printing_unavailable"}, 503, "Não foi possível confirmar o caderno 1."),
        )
        for status, payload, expected_status, message in cases:
            with self.subTest(payload=payload):
                self.sheet_lookups[url] = status, payload
                response = self.upload_pdf(scan)
                self.assertEqual(response.status_code, expected_status)
                self.assertIn(message, response.text)
        self.admin_request.side_effect = TimeoutError
        self.assertEqual(self.upload_pdf(scan).status_code, 503)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(ExamCorrectionPdf.id)))
            self.assertIsNone(session.scalar(select(QuestionCorrection.id)))

    def test_answer_location_is_unique_per_exam_and_matches_its_source(self):
        def answer(sheet_id, question):
            return QuestionCorrection(
                sheet_id=sheet_id, question_number=question,
                page_pdf_file=b"pdf", page_png_file=b"png",
            )

        with self.session_factory.begin() as session:
            source = ExamCorrectionPdf(
                exam_id=81001, filename="scan.pdf", pdf_file=b"pdf",
                corrections=[answer(1, 2), answer(2, 2)],
            )
            other_source = ExamCorrectionPdf(
                exam_id=81001, filename="other.pdf", pdf_file=b"other data",
            )
            other_exam_source = ExamCorrectionPdf(
                exam_id=81002, filename="scan.pdf", pdf_file=b"pdf",
                corrections=[answer(1, 2)],
            )
            session.add_all([source, other_source, other_exam_source])
            session.flush()
            source_id = source.id
            other_source_id = other_source.id

        cases = (
            (source_id, 81001, 1, 2),
            (other_source_id, 81001, 1, 2),
            (source_id, 81002, 2, 2),
            (source_id, 81001, 0, 1),
            (source_id, 81001, 1, 0),
            (source_id, 81001, 1, 5),
        )
        for scan_id, exam_id, sheet_id, question in cases:
            with self.subTest(scan_id=scan_id, exam_id=exam_id, sheet_id=sheet_id, question=question):
                with self.assertRaises(IntegrityError):
                    with self.session_factory.begin() as session:
                        duplicate_or_invalid = answer(sheet_id, question)
                        duplicate_or_invalid.exam_correction_pdf_id = scan_id
                        duplicate_or_invalid.exam_id = exam_id
                        session.add(duplicate_or_invalid)
        with self.session_factory() as session:
            self.assertEqual(len(session.scalars(select(QuestionCorrection.id)).all()), 3)

    def test_scan_replays_preserve_the_original_answer_and_release_only_new_sheets(self):
        original = self.make_pdf(4)
        first = self.upload_pdf(original)
        self.assertEqual(first.location, "/scans/success?scan_id=1")
        distribution = self.client.post("/assignments", data={"exam_id": "81001", "action": "distribute"})
        self.assertEqual(distribution.status_code, 302)
        with self.session_factory() as session:
            original_professor = session.get(QuestionCorrection, 1).professor_id
        self.assertIsNotNone(original_professor)
        grade = self.professor_client(original_professor).post(
            "/answers/1/correct", data={"grade": "0", "comment": "Original grade"},
        )
        self.assertEqual(grade.status_code, 303)

        self.admin_request.reset_mock()
        repeated = self.upload_pdf(original, "renamed.pdf")
        self.assertEqual(repeated.location, "/scans/success?scan_id=1&repeated=1")
        self.assertIn("Este PDF já estava registado", self.client.get(repeated.location).text)
        self.admin_request.assert_not_called()
        with self.session_factory() as session:
            self.assertEqual(session.scalars(select(ExamCorrectionPdf.id)).all(), [1])

        new_batch = self.upload_pdf(self.make_scan(
            ("1:7:2", "1:7:1", "1:7:3", "1:7:4", "2:7:1", "2:7:2", "2:7:3", "2:7:4")
        ))
        self.assertEqual(new_batch.location, "/scans/success?scan_id=2")
        confirmation = self.client.get(new_batch.location)
        self.assertIn("4 páginas prontas para correção.", confirmation.text)
        self.assertIn("Respostas já registadas noutras digitalizações: 4.", confirmation.text)
        with self.session_factory() as session:
            answers = session.scalars(select(QuestionCorrection).order_by(QuestionCorrection.id)).all()
            self.assertEqual([(answer.exam_correction_pdf_id, answer.sheet_id) for answer in answers],
                             [(1, 1)] * 4 + [(2, 2)] * 4)
            self.assertEqual((answers[0].grade, answers[0].comment, answers[0].professor_id),
                             (0, "Original grade", original_professor))
            self.assertTrue(answers[0].evaluated)

    def test_concurrent_scan_replays_create_one_source_and_four_answers(self):
        pdf = self.make_pdf(4)
        barrier = Barrier(2)
        process_pdf = correction_service.process_pdf

        def finish_processing_together(*args):
            result = process_pdf(*args)
            barrier.wait(timeout=10)
            return result

        def upload():
            return self.signed_client().post("/scans/upload", data={
                "exam_id": "81001", "file": (io.BytesIO(pdf), "scan.pdf"),
            })

        with patch.object(correction_service, "process_pdf", side_effect=finish_processing_together):
            with ThreadPoolExecutor(max_workers=2) as executor:
                first, second = executor.submit(upload), executor.submit(upload)
                self.assertEqual({first.result(timeout=15).location, second.result(timeout=15).location},
                                 {"/scans/success?scan_id=1", "/scans/success?scan_id=1&repeated=1"})
        with self.session_factory() as session:
            self.assertEqual(session.scalars(select(ExamCorrectionPdf.id)).all(), [1])
            self.assertEqual(len(session.scalars(select(QuestionCorrection.id)).all()), 4)

    '''
        Verify that processing pages rotated by 0, 90, 180, and 270 degrees
        makes all four corner QR codes undetectable in both PDF and PNG outputs,
        preserves central answer pixels, and retains the original scan bytes.
    '''
    def test_rotated_scan_masks_qr_codes_and_preserves_original(self):
        detector = cv2.QRCodeDetector()
        rotations = (0, 90, 180, 270)
        with pymupdf.open() as document:
            for question, rotation in enumerate(rotations, start=1):
                page = document.new_page(width=595, height=842)
                page.insert_text((200, 400), "Visible answer content")
                qr_png = self.qr_image(f"42:7:{question}")
                for x, y in ((18, 18), (505, 18), (18, 752), (505, 752)):
                    page.insert_image(pymupdf.Rect(x, y, x + 72, y + 72), stream=qr_png)
                page.set_rotation(rotation)
            contents = document.tobytes()

        with pymupdf.open(stream=contents, filetype="pdf") as original:
            original_images = []
            for page in original:
                pixmap = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
                image = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
                    pixmap.height, pixmap.width, 3
                )
                _, decoded, _, _ = detector.detectAndDecodeMulti(image)
                self.assertEqual(len(decoded), 4, "All four source QR codes must be readable")
                original_images.append(image)

        self.assertEqual(self.upload_pdf(contents).status_code, 302)
        self.assertEqual(self.client.get("/scans/1/original.pdf").data, contents)
        with self.session_factory() as session:
            answers = session.scalars(
                select(QuestionCorrection).order_by(
                    QuestionCorrection.sheet_id, QuestionCorrection.question_number
                )
            ).all()
            self.assertEqual(len(answers), 4)
            for answer, original_image, rotation in zip(answers, original_images, rotations):
                with self.subTest(rotation=rotation):
                    png = cv2.imdecode(np.frombuffer(answer.page_png_file, dtype=np.uint8), cv2.IMREAD_COLOR)
                    with pymupdf.open(stream=answer.page_pdf_file, filetype="pdf") as masked:
                        self.assertEqual(masked[0].rotation, 0)
                        pixmap = masked[0].get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
                        pdf_image = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
                            pixmap.height, pixmap.width, 3
                        )
                    for image in (png, pdf_image):
                        self.assertEqual(image.shape, original_image.shape)
                        _, decoded, points, _ = detector.detectAndDecodeMulti(image)
                        self.assertEqual(len(decoded), 0)
                        self.assertIsNone(points)
                    height, width = original_image.shape[:2]
                    np.testing.assert_array_equal(
                        pdf_image[height // 3:height * 2 // 3, width // 3:width * 2 // 3],
                        original_image[height // 3:height * 2 // 3, width // 3:width * 2 // 3],
                    )

    def test_scan_skips_the_cover_and_retains_an_incomplete_scan_for_review(self):
        complete = self.make_scan(("1:7", "1:7:1", "1:7:2", "1:7:3", "1:7:4"))
        self.delivered_ids = ["2"]
        withheld = self.upload_pdf(complete)
        self.assertEqual(withheld.status_code, 302)
        self.assertIn("O caderno 1 não tem uma presença registada", self.client.get(withheld.location).text)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(QuestionCorrection.id)))
            self.assertEqual(session.get(SheetIncident, (81001, 1)).reason, "unknown")
        self.delivered_ids = ["1", "2"]
        self.assertEqual(self.upload_pdf(complete).status_code, 302)
        with self.session_factory() as session:
            self.assertEqual(
                session.scalar(select(QuestionCorrection.id).order_by(
                    QuestionCorrection.sheet_id.desc(),
                    QuestionCorrection.question_number.desc(),
                )),
                4,
            )
            self.assertIsNone(session.get(SheetIncident, (81001, 1)))

        incomplete = self.make_pdf(3)
        response = self.upload_pdf(incomplete, "incomplete.pdf")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/scans/success?scan_id=2")
        self.assertNotIn("Set-Cookie", response.headers)
        confirmation = self.client.get(response.location)
        self.assertIn("Páginas de resposta em falta no caderno 1 (4).", confirmation.text)
        self.assertIn("Digitalização a rever. O PDF original foi guardado.", confirmation.text)
        self.assertEqual(self.client.get("/scans/2/original.pdf").data, incomplete)
        with self.session_factory() as session:
            source = session.get(ExamCorrectionPdf, 2)
            self.assertTrue(source.needs_review)
            self.assertEqual(len(source.sheets), 1)
            self.assertFalse(source.sheets[0].ready)
            self.assertEqual(source.sheets[0].review_issues[0]["details"]["questions"], [4])
            self.assertEqual(source.corrections, [])

    def test_eight_answers_can_contain_an_incomplete_and_a_duplicate_sheet(self):
        scan = self.make_scan((
            "1:7:1", "1:7:2", "1:7:3",
            "2:7:1", "2:7:2", "2:7:3", "2:7:4", "2:7:1",
        ))
        response = self.upload_pdf(scan)
        self.assertEqual(response.status_code, 302)
        confirmation = self.client.get(response.location)
        self.assertIn("Páginas de resposta em falta no caderno 1 (4).", confirmation.text)
        self.assertIn("Compara as páginas 4 e 8 do PDF", confirmation.text)
        with self.session_factory() as session:
            source = session.get(ExamCorrectionPdf, 1)
            self.assertTrue(source.needs_review)
            self.assertEqual([(sheet.sheet_id, sheet.ready) for sheet in source.sheets], [(1, False), (2, False)])
            self.assertEqual(source.corrections, [])

    def test_a_validated_sheet_can_enter_correction_alongside_an_incomplete_sheet(self):
        response = self.upload_pdf(self.make_pdf(7))
        self.assertEqual(response.status_code, 302)
        self.assertIn("4 páginas prontas para correção.", self.client.get(response.location).text)
        self.assertIn("Páginas de resposta em falta no caderno 2 (4).", self.client.get("/scans").text)
        with self.session_factory() as session:
            source = session.get(ExamCorrectionPdf, 1)
            self.assertTrue(source.needs_review)
            self.assertEqual([(sheet.sheet_id, sheet.ready) for sheet in source.sheets], [(1, True), (2, False)])
            self.assertEqual(sorted((answer.sheet_id, answer.question_number) for answer in source.corrections),
                             [(1, question) for question in range(1, 5)])
            self.assertEqual(session.get(SheetIncident, (81001, 2)).reason, "incomplete")

    def test_an_unidentified_page_does_not_hold_complete_sheets_for_review(self):
        scan = self.make_scan(("1:7:1", "1:7:2", "1:7:3", "1:7:4", "", "2:7:1", "2:7:2", "2:7:3"))
        response = self.upload_pdf(scan)
        self.assertEqual(response.status_code, 302)
        self.assertIn("Volta a digitalizar a página 5", self.client.get(response.location).text)
        with self.session_factory() as session:
            source = session.get(ExamCorrectionPdf, 1)
            self.assertTrue(source.needs_review)
            self.assertEqual([issue["details"]["pdf_page"] for issue in source.review_issues], [5])
            self.assertEqual([(sheet.sheet_id, sheet.ready) for sheet in source.sheets], [(1, True), (2, False)])
            self.assertEqual({(answer.sheet_id, answer.question_number) for answer in source.corrections},
                             {(1, question) for question in range(1, 5)})
            self.assertIsNone(session.get(SheetIncident, (81001, 2)))

    def test_scan_records_review_instructions_for_wrong_page_qrs_and_duplicates(self):
        invalid_qr = "O código QR da página 1 do PDF tem um identificador de caderno, disciplina ou questão inválido."
        invalid_qr_instruction = "Confirma que a página 1 pertence a um caderno impresso pelo sistema"
        cases = (
            (("", "1:7:2", "1:7:3", "1:7:4"), "A página 1 do PDF não tem um código QR legível.",
             "Volta a digitalizar a página 1 com os quatro cantos visíveis."),
            (("1",), invalid_qr, invalid_qr_instruction),
            (("1:7:5",), invalid_qr, invalid_qr_instruction),
            (("9223372036854775808:7:1",), invalid_qr, invalid_qr_instruction),
            (("1:9223372036854775808:1",), invalid_qr, invalid_qr_instruction),
            (("1:7:1|2:7:1",), "A página 1 do PDF tem códigos QR contraditórios.",
             "Compara a página 1 com a folha em papel"),
            (("1:7:1", "1:7:2", "1:7:2", "1:7:4"), "O caderno 1 contém a página de resposta 2 mais do que uma vez.",
             "Compara as páginas 2 e 3 do PDF"),
            (("1:7", "1:7"), "O caderno 1 contém a capa mais do que uma vez.",
             "Compara as páginas 1 e 2 do PDF"),
            (("1:7",), "Páginas de resposta em falta no caderno 1 (1, 2, 3, 4).",
             "Junta ao caderno 1 as páginas das questões em falta"),
        )
        for payloads, message, instruction in cases:
            with self.subTest(payloads=payloads):
                response = self.upload_pdf(self.make_scan(payloads))
                self.assertEqual(response.status_code, 302)
                confirmation = self.client.get(response.location)
                self.assertIn("Digitalização a rever", confirmation.text)
                self.assertIn(message, confirmation.text)
                self.assertIn(instruction, confirmation.text)
        with self.session_factory() as session:
            self.assertEqual(len(session.scalars(select(ExamCorrectionPdf)).all()), len(cases))
            self.assertIsNone(session.scalar(select(QuestionCorrection.id)))

    def test_scan_preview_is_bounded_and_csv_includes_every_issue(self):
        issues = [{"reason": "missing_page_qr", "details": {"pdf_page": page}} for page in range(1, 801)]
        with self.session_factory.begin() as session:
            session.add(ExamCorrectionPdf(
                exam_id=81001, filename="scan.pdf", pdf_file=b"pdf", needs_review=True, review_issues=issues,
            ))
        for path in ("/scans", "/scans/success?scan_id=1", "/scans/success?scan_id=1&repeated=1"):
            with self.subTest(path=path):
                html = self.client.get(path, headers={"X-Forwarded-Prefix": "/correction"}).text
                self.assertIn("800 problemas", html)
                self.assertIn("Ver problemas (3 de 800)", html)
                self.assertNotIn("<details open", html)
                self.assertEqual(html.count("Volta a digitalizar a página"), 3)
                self.assertNotIn("página 800", html)
                self.assertIn('href="/correction/scans/1/validation.csv"', html)
        with self.client.get("/scans/1/validation.csv") as response:
            self.assertEqual(response.mimetype, "text/csv")
            self.assertIn("attachment; filename=validacao-digitalizacao-1.csv", response.headers["Content-Disposition"])
            rows = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
        self.assertEqual([int(row["pagina_pdf"]) for row in rows], list(range(1, 801)))
        self.assertIn("Volta a digitalizar a página 800", rows[-1]["instrucao"])
        self.assertEqual(self.client.get("/scans/999/validation.csv").status_code, 404)

    def test_scan_report_distinguishes_valid_sheets_and_multiple_issues_per_sheet(self):
        scan = self.make_scan(("1:7:1", "1:7:2", "1:7:3", "1:7:4", "2:7:1", "2:7:1"))
        confirmation = self.client.get(self.upload_pdf(scan).location)
        self.assertIn("2 problemas", confirmation.text)
        self.assertIn("Cadernos validados: 1 de 2", confirmation.text)
        with self.client.get("/scans/1/validation.csv") as response:
            rows = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
        self.assertEqual([(row["caderno"], row["estado"]) for row in rows],
                         [("2", "A rever"), ("2", "A rever"), ("1", "Validado")])
        self.assertIn("páginas 5 e 6", rows[0]["instrucao"])
        self.assertIn("(2, 3, 4)", rows[1]["problema"])

    def test_scan_with_mixed_courses_is_rejected_before_review_is_recorded(self):
        response = self.upload_pdf(self.make_scan(("1:7", "1:8:1")))
        self.assertEqual(response.status_code, 200)
        self.assertIn("Confirma a disciplina da página 2", response.text)
        self.admin_request.assert_not_called()
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(ExamCorrectionPdf.id)))
            self.assertIsNone(session.scalar(select(QuestionCorrection.id)))

    '''
        Verify that repeated page QR codes for sheet 10 are hidden in every
        corner of rotated PNG and PDF answer pages, even
        when whole-page detection misses them, while the original scan is preserved.
    '''
    def test_repeated_printing_qr_codes_are_hidden_in_every_corner(self):
        detector = cv2.QRCodeDetector()

        def corners(image):
            height, width = image.shape[:2]
            for x, y in ((36, 36), (width - 180, 36), (36, height - 180), (width - 180, height - 180)):
                yield image[y - 16:y + 160, x - 16:x + 160]

        with pymupdf.open() as document:
            for question, rotation in enumerate((0, 90, 180, 270), start=1):
                page = document.new_page(width=595, height=842)
                page.insert_text((200, 400), "Visible answer content")
                payload = f"10:7:{question}"
                qr_png = self.qr_image(payload)
                for x, y in ((18, 18), (505, 18), (18, 752), (505, 752)):
                    page.insert_image(pymupdf.Rect(x, y, x + 72, y + 72), stream=qr_png)
                page.set_rotation(rotation)
                pixmap = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), colorspace=pymupdf.csGRAY, alpha=False)
                image = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width)
                for corner in corners(image):
                    self.assertEqual(detector.detectAndDecode(corner)[0], payload)
            contents = document.tobytes()

        self.assertEqual(self.upload_pdf(contents).status_code, 302)
        self.assertEqual(self.client.get("/scans/1/original.pdf").data, contents)
        with self.session_factory() as session:
            answers = session.scalars(select(QuestionCorrection).order_by(
                QuestionCorrection.sheet_id, QuestionCorrection.question_number
            )).all()
            self.assertEqual(len(answers), 4)
            for answer in answers:
                png = cv2.imdecode(np.frombuffer(answer.page_png_file, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
                with pymupdf.open(stream=answer.page_pdf_file, filetype="pdf") as masked:
                    pixmap = masked[0].get_pixmap(matrix=pymupdf.Matrix(2, 2), colorspace=pymupdf.csGRAY, alpha=False)
                    pdf_image = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width)
                for image in (png, pdf_image):
                    for corner in corners(image):
                        self.assertEqual(detector.detectAndDecode(corner)[0], "")
                        self.assertTrue(np.any((corner >= 126) & (corner <= 129)))

    '''
        Verify that NaN preserves the form and leaves the answer ungraded,
        while zero saves the grade and comment and displays a confirmation.
    '''
    def test_grade_validation_and_zero_grade_correction(self):
        self.upload_pdf(self.make_pdf(4))
        self.assign_professor()
        professor = self.professor_client()
        with self.session_factory() as session:
            answer_id = session.scalar(
                select(QuestionCorrection.id).order_by(QuestionCorrection.id)
            )

        path = f"/answers/{answer_id}/correct"
        self.assertEqual(self.professor_client(82002).post(path, data={"action": "report_damage"}).status_code, 404)
        reported = professor.post(path, data={"action": "report_damage"}, follow_redirects=True)
        self.assertIn("Caderno assinalado como danificado", reported.text)
        self.assertNotIn('name="grade"', reported.text)
        with self.session_factory() as session:
            incident = session.get(SheetIncident, (81001, 1))
            self.assertEqual((incident.reason, incident.reported_answer_id, incident.confirmed), ("damaged", answer_id, False))
        self.assertIn("aguarda autorização do administrador", professor.post(path, data={"grade": "100"}).text)
        for action in ("confirm_damage", "dismiss_damage"):
            self.assertEqual(self.client.post("/results/publication", data={
                "exam_id": "81001", "sheet_id": "1", "action": action,
            }).status_code, 303)
        self.assertIn('name="grade"', professor.get(path).text)

        invalid_response = professor.post(
            f"/answers/{answer_id}/correct",
            data={"grade": "nan", "comment": "Invalid"},
        )
        self.assertIn("percentagem deve ser um número finito entre 0 e 100".encode(), invalid_response.data)
        self.assertEqual(invalid_response.status_code, 200)
        self.assertNotIn("Location", invalid_response.headers)
        self.assertNotIn("Set-Cookie", invalid_response.headers)
        self.assertIn(b'value="nan"', invalid_response.data)
        self.assertIn(b">Invalid</textarea>", invalid_response.data)
        with self.session_factory() as session:
            answer = session.get(QuestionCorrection, answer_id)
            self.assertFalse(answer.evaluated)
            self.assertIsNone(answer.grade)
            self.assertEqual((answer.grade_revision, answer.synced_grade_revision), (0, 0))

        response = professor.post(
            f"/answers/{answer_id}/correct",
            data={"grade": "0", "comment": "No points"},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.path, f"/answers/{answer_id}/correct/success")
        self.assertIn("Correção guardada com sucesso.".encode(), response.data)
        self.assertNotIn("Set-Cookie", response.history[0].headers)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertIn(b"No points", response.data)
        self.assertNotIn(
            "Correção guardada com sucesso.".encode(),
            self.professor_client(salt=correction_service.CORRECTED_ANSWERS_TOKEN_SALT).get("/answers/corrected").data,
        )
        with self.session_factory() as session:
            answer = session.get(QuestionCorrection, answer_id)
            self.assertTrue(answer.evaluated)
            self.assertEqual(answer.grade, 0)
            self.assertEqual(answer.grade_percentage, 0)
            self.assertEqual(answer.comment, "No points")
            self.assertEqual((answer.grade_revision, answer.synced_grade_revision), (1, 0))

    def test_comment_limits_and_pdf_fit_are_checked_before_saving(self):
        self.store_graded_sheet()
        professor = self.professor_client(82001)
        path = "/answers/1/correct"
        valid = "\n".join(["W" * 99] * 9 + ["W" * 100])
        self.assertEqual(len(valid), 1000)
        response = professor.post(path, data={"grade": "50", "comment": valid}, follow_redirects=True)
        self.assertIn("Correção guardada com sucesso", response.text)
        self.assertIn("1000/1000", response.text)
        self.assertIn('maxlength="1000"', response.text)
        for invalid in ("X" * 1001, "\n".join(["X"] * 11)):
            response = professor.post(path, data={"grade": "60", "comment": invalid})
            self.assertIn("1000 caracteres e 10 linhas", response.text)
            with self.session_factory() as session:
                answer = session.get(QuestionCorrection, 1)
                self.assertEqual((answer.grade, answer.comment), (20, valid))
        with pymupdf.open() as document:
            document.new_page(width=300, height=400)
            small_page = document.tobytes()
        with self.session_factory.begin() as session:
            session.get(QuestionCorrection, 1).page_pdf_file = small_page
        response = professor.post(path, data={"grade": "60", "comment": valid})
        self.assertIn("não cabe no espaço reservado no PDF", response.text)
        with self.session_factory() as session:
            self.assertEqual(session.get(QuestionCorrection, 1).grade, 20)

    def test_grade_form_converts_percentages_using_the_assigned_question_cotation(self):
        professor = self.professor_client(82002)
        for exam_id, sheet_id, answer_id, maximum, expected_points in (
            (81001, 1, 2, "60", 30), (81002, 2, 6, "4.5", 2.25),
        ):
            with self.subTest(exam_id=exam_id):
                self.store_answers_for_distribution(exam_id, [sheet_id])
                self.assign_professor(question_number=2, exam_id=exam_id)
                path = f"/answers/{answer_id}/correct"
                form = professor.get(path)
                lookup = self.admin_request.call_args.args[0]
                self.assertEqual(lookup.full_url, f"http://admin.test/internal/exams/{exam_id}")
                self.assertEqual(lookup.get_header("Accept"), "application/json")
                saved = professor.post(path, data={"grade": "50"}, follow_redirects=True)
                self.assertIn("Correção guardada com sucesso.", saved.text)
                for page in (form, saved, professor.get(path)):
                    self.assertEqual(page.status_code, 200)
                    self.assertIn('max="100"', page.text)
                    self.assertIn('id="grade-limit">%</span>', page.text)
                self.assertIn('value="50"', professor.get(path).text)
                with self.session_factory() as session:
                    answer = session.get(QuestionCorrection, answer_id)
                    self.assertAlmostEqual(answer.grade, expected_points)
                    self.assertEqual(answer.grade_percentage, 50)
                self.assertEqual(professor.post(path, data={"grade": "100"}).status_code, 303)
                with self.session_factory() as session:
                    answer = session.get(QuestionCorrection, answer_id)
                    self.assertEqual(answer.grade, float(maximum))
                    self.assertEqual(answer.grade_percentage, 100)

    def test_grade_percentage_is_bounded_and_recalculated_when_the_question_cotation_changes(self):
        self.store_answers_for_distribution(81001, [1])
        self.assign_professor(question_number=2)
        professor = self.professor_client(82002)
        path = "/answers/2/correct"
        self.assertEqual(professor.post(path, data={"grade": "50", "comment": "Original"}).status_code, 303)
        self.assertIn('max="100"', professor.get(path).text)
        self.grade_limits["81001"]["2"] = 42.5
        page = professor.get(path)
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="grade-limit">%</span>', page.text)
        self.assertIn('value="50"', page.text)
        for grade in ("100.0000000000000001", "101"):
            result = professor.post(path, data={"grade": grade, "comment": "Alteração", "max_grade": "100"})
            self.assertEqual(result.status_code, 200)
            self.assertIn("A percentagem deve ser um número finito entre 0 e 100.", result.text)
            self.assertIn(f'value="{grade}"', result.text)
            self.assertIn(">Alteração</textarea>", result.text)
        self.grade_delivery.assert_not_called()
        with self.session_factory() as session:
            answer = session.get(QuestionCorrection, 2)
            self.assertEqual(
                (answer.grade, answer.grade_percentage, answer.comment,
                 answer.grade_revision, answer.synced_grade_revision),
                (30, 50, "Original", 1, 0),
            )
        self.assertEqual(
            professor.post(path, data={"grade": "50", "comment": "Cotação atualizada"}).status_code,
            303,
        )
        with self.session_factory() as session:
            answer = session.get(QuestionCorrection, 2)
            self.assertAlmostEqual(answer.grade, 21.25)
            self.assertEqual(answer.grade_percentage, 50)

    def test_unavailable_grade_limit_preserves_input_and_allows_retry(self):
        self.store_answers_for_distribution(81001, [1])
        self.assign_professor()
        professor = self.professor_client()
        path = "/answers/1/correct"
        fields = {"grade": "12.5", "comment": "Comentário por guardar"}
        with patch.object(correction_service, "urlopen", side_effect=TimeoutError):
            page = professor.get(path)
            self.assertEqual(page.status_code, 503)
            self.assertIn("Cotação indisponível", page.text)
            self.assertNotIn("Guardar correção", page.text)
            result = professor.post(path, data=fields)
            self.assertEqual(result.status_code, 503)
            self.assertIn('value="12.5"', result.text)
            self.assertIn("Comentário por guardar", result.text)
            self.assertIn("Tentar guardar novamente", result.text)
        with self.session_factory() as session:
            self.assertFalse(session.get(QuestionCorrection, 1).evaluated)
        self.assertEqual(professor.post(path, data=fields).status_code, 303)

    def test_inconsistent_admin_limits_block_new_corrections(self):
        self.store_answers_for_distribution(81001, [1])
        self.assign_professor()
        professor = self.professor_client()
        limits = self.grade_limits["81001"]
        details = {"exam_id": "81001", "max_grade": 200, "question_max_grades": limits}
        cases = [
            {"exam_id": "81002"}, {"max_grade": 201}, {"question_max_grades": {"1": 200}},
            {"question_max_grades": {**limits, "5": 10}}, {"question_max_grades": None},
        ]
        for invalid in (0, -1, "40", True, None, float("inf"), float("nan")):
            cases.append({"question_max_grades": {**limits, "1": invalid}})
        for change in cases:
            with self.subTest(change=change):
                reply = io.BytesIO(json.dumps({**details, **change}).encode())
                reply.status = 200
                reply.geturl = lambda: "http://admin.test/internal/exams/81001"
                with patch.object(correction_service, "urlopen", return_value=reply):
                    result = professor.post("/answers/1/correct", data={"grade": "1"})
                self.assertEqual(result.status_code, 503)
                self.assertIn("Não foi possível confirmar a cotação", result.text)
        with self.session_factory() as session:
            self.assertFalse(session.get(QuestionCorrection, 1).evaluated)

    def test_reassignment_during_grade_lookup_prevents_saving(self):
        self.store_answers_for_distribution(81001, [1])
        self.assign_professor()
        self.admin_request.reset_mock()
        path = "/answers/1/correct"
        self.assertEqual(self.professor_client(82002).get(path).status_code, 404)
        self.admin_request.assert_not_called()

        def reassign_during_lookup(*args):
            with self.session_factory.begin() as session:
                session.scalar(select(ProfessorAssignment)).professor_id = 82002
                session.get(QuestionCorrection, 1).professor_id = 82002
            return correction_service.Decimal("40")

        with patch.object(correction_service, "load_question_max_grade", side_effect=reassign_during_lookup):
            self.assertEqual(self.professor_client().post(path, data={"grade": "10"}).status_code, 404)
        with self.session_factory() as session:
            self.assertFalse(session.get(QuestionCorrection, 1).evaluated)

    def test_grade_changes_create_pending_revisions_and_comment_edits_keep_the_revision(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        self.assign_professor()
        professor = self.professor_client()
        path = "/answers/1/correct"
        self.assertEqual(professor.post(path, data={"grade": "30", "comment": "Primeira correção"}).status_code, 303)
        with self.session_factory.begin() as session:
            answer = session.get(QuestionCorrection, 1)
            self.assertEqual((answer.grade, answer.grade_revision, answer.synced_grade_revision), (12, 1, 0))
            answer.synced_grade_revision = 1  # Simulate confirmation of the first revision.

        updates = (
            ("30.0", "Comentário revisto", 1, []),
            ("35", "Nota revista", 2, [1]),
            ("35.0", "Comentário final", 2, [1]),
        )
        for grade, comment, revision, pending_ids in updates:
            with self.subTest(grade=grade, comment=comment):
                result = professor.post(path, data={"grade": grade, "comment": comment})
                self.assertEqual(result.status_code, 303)
                with self.session_factory() as session:
                    answer = session.get(QuestionCorrection, 1)
                    self.assertEqual((answer.grade, answer.comment), (float(grade) * 0.4, comment))
                    self.assertEqual((answer.grade_revision, answer.synced_grade_revision), (revision, 1))
                    pending = session.scalars(select(QuestionCorrection.id).where(
                        QuestionCorrection.grade_revision > QuestionCorrection.synced_grade_revision,
                    )).all()
                    self.assertEqual(pending, pending_ids)

    def test_sends_grade_after_local_commit_and_marks_only_the_confirmed_revision(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        self.assign_professor()
        self.app.config["GRADES_CORRECTION_SECRET"] = "test-grades-secret"
        professor = self.professor_client()
        path = "/answers/1/correct"
        grades_endpoint = "http://grades.test/internal/exams/81001/sheets/1/questions/1/grade"

        def confirm(outgoing, **kwargs):
            self.assertEqual(outgoing.full_url, grades_endpoint)
            self.assertEqual(outgoing.get_method(), "PUT")
            self.assertEqual(outgoing.get_header("Authorization"), "Bearer test-grades-secret")
            self.assertEqual(json.loads(outgoing.data), {"grade": 0.0, "revision": "1"})
            with self.session_factory.begin() as session:
                answer = session.get(QuestionCorrection, 1)
                self.assertEqual((answer.grade, answer.grade_revision, answer.synced_grade_revision), (0, 1, 0))
                self.assertEqual(answer.comment, "Comentário local")
                # Another edit committed while the first request was in flight.
                answer.grade = 14
                answer.grade_percentage = 35
                answer.grade_revision = 2
            response = io.BytesIO()
            response.status = 204
            response.geturl = lambda: grades_endpoint
            return response

        self.grade_delivery.side_effect = confirm
        self.app.config.update(LOG_SERVICE_URL="http://log.test", LOG_SERVICE_SECRET="test-log-secret")
        events = []
        service_reply = self.admin_request.side_effect

        def reply(outgoing, **kwargs):
            if outgoing.full_url == "http://log.test/internal/events":
                events.append(json.loads(outgoing.data))
                response = io.BytesIO(b'{"event_id":"1"}')
                response.status = 201
                return response
            return service_reply(outgoing, **kwargs)

        self.admin_request.side_effect = reply
        result = professor.post(path, data={"grade": "0", "comment": "Comentário local"}, follow_redirects=True)
        self.grade_delivery.assert_called_once()
        self.assertEqual(result.status_code, 200)
        self.assertIn("Nota pendente de envio", result.text)
        self.assertIn({
            "client": "correction", "server": "grades",
            "endpoint": {"method": "PUT", "path": "/internal/exams/81001/sheets/1/questions/1/grade"},
            "user_id": "82001", "resource": {"type": "sheet", "id": "1"},
        }, events)
        self.assertIn({
            "client": "correction", "server": "admin",
            "endpoint": {"method": "GET", "path": "/internal/exams/81001"},
            "user_id": "82001", "resource": {"type": "exam", "id": "81001"},
        }, events)
        with self.session_factory() as session:
            answer = session.get(QuestionCorrection, 1)
            self.assertEqual((answer.grade, answer.grade_revision, answer.synced_grade_revision), (14, 2, 1))

    def test_unavailable_grades_leaves_local_grade_pending(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        self.assign_professor()
        self.app.config["GRADES_CORRECTION_SECRET"] = "test-grades-secret"
        self.grade_delivery.side_effect = TimeoutError
        result = self.professor_client().post("/answers/1/correct", data={
            "grade": "30", "comment": "Guardado no Correction",
        }, follow_redirects=True)
        self.grade_delivery.assert_called_once()
        self.assertEqual(result.status_code, 200)
        self.assertIn("Correção guardada com sucesso.", result.text)
        self.assertIn("Nota pendente de envio", result.text)
        with self.session_factory() as session:
            answer = session.get(QuestionCorrection, 1)
            self.assertEqual((answer.grade, answer.grade_revision, answer.synced_grade_revision), (12, 1, 0))

    def test_administrator_retries_pending_grades_and_keeps_unconfirmed_revisions(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        for question, grade in ((1, "0"), (2, "14")):
            self.assign_professor(question_number=question)
            saved = self.professor_client(82000 + question).post(f"/answers/{question}/correct", data={
                "grade": grade, "comment": f"Comentário {question}",
            })
            self.assertEqual(saved.status_code, 303)

        path = "/grades/retry"
        self.assertEqual(self.professor_client().post(path).status_code, 403)
        self.assertEqual(self.app.test_client().post(path).status_code, 403)
        dashboard = self.client.get("/").text
        self.assertIn("2 notas pendentes.", dashboard)
        self.assertIn("Reenviar notas pendentes", dashboard)

        self.app.config["GRADES_CORRECTION_SECRET"] = "test-grades-secret"
        with patch.object(correction_service, "urlopen", side_effect=TimeoutError) as outgoing:
            result = self.client.post(path, follow_redirects=True)
        outgoing.assert_called_once()
        self.assertEqual(result.status_code, 200)
        self.assertIn("2 notas pendentes.", result.text)

        def confirm(outgoing, **kwargs):
            response = io.BytesIO()
            response.status = 204
            response.geturl = lambda: outgoing.full_url
            return response

        def confirm_second(outgoing, **kwargs):
            if outgoing.full_url.endswith("/questions/1/grade"):
                raise HTTPError(outgoing.full_url, 409, "Conflict", {}, None)
            return confirm(outgoing, **kwargs)

        with patch.object(correction_service, "urlopen", side_effect=confirm_second) as outgoing:
            result = self.client.post(path, follow_redirects=True)
        deliveries = [call.args[0] for call in outgoing.call_args_list]
        self.assertEqual([delivery.full_url for delivery in deliveries], [
            f"http://grades.test/internal/exams/81001/sheets/1/questions/{question}/grade" for question in (1, 2)
        ])
        self.assertEqual([json.loads(delivery.data) for delivery in deliveries], [
            {"grade": 0.0, "revision": "1"}, {"grade": 8.4, "revision": "1"},
        ])
        self.assertIn("1 nota pendente.", result.text)
        with self.session_factory() as session:
            answers = [session.get(QuestionCorrection, question) for question in (1, 2)]
            self.assertEqual([
                (answer.grade, answer.comment, answer.grade_revision, answer.synced_grade_revision)
                for answer in answers
            ], [(0, "Comentário 1", 1, 0), (8.4, "Comentário 2", 1, 1)])

        with patch.object(correction_service, "urlopen", side_effect=confirm) as outgoing:
            result = self.client.post(path, follow_redirects=True)
            self.client.post(path)
        outgoing.assert_called_once()
        self.assertEqual(outgoing.call_args.args[0].full_url, deliveries[0].full_url)
        self.assertEqual(result.history[0].status_code, 303)
        self.assertIn("Todas as notas guardadas foram confirmadas", result.text)
        self.assertNotIn("Reenviar notas pendentes", result.text)

    '''
        Verify that unassigned answers and their files stay outside the professor's
        access until an assignment is saved.
    '''
    def test_unassigned_answer_is_blocked_until_a_professor_is_assigned(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        path = "/answers/1/correct"
        professor = self.professor_client()
        pending = self.professor_client(salt=correction_service.PENDING_ANSWERS_TOKEN_SALT)
        files = self.professor_client(salt=correction_service.ANSWER_PAGE_TOKEN_SALT)
        for method in ("GET", "POST"):
            with self.subTest(method=method):
                response = professor.open(path, method=method, data={
                    "grade": "10", "comment": "Must not be saved",
                })
                self.assertEqual(response.status_code, 404)
                self.assertNotIn(b'name="grade"', response.data)
                self.assertNotIn("Location", response.headers)
                self.assertNotIn("Set-Cookie", response.headers)
        with self.session_factory() as session:
            answer = session.get(QuestionCorrection, 1)
            self.assertFalse(answer.evaluated)
            self.assertIsNone(answer.grade)
            self.assertEqual(answer.comment, "")
        self.assertNotIn(f'href="{path}"'.encode(), pending.get("/answers").data)
        self.assertIn(b">Atribuir professor</a>", self.client.get("/scans").data)
        for extension in ("pdf", "png"):
            self.assertEqual(files.get(f"/answers/1/page.{extension}").status_code, 404)

        self.assign_professor()
        response = professor.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'name="grade"', response.data)
        self.assertIn(b"Professor: 82001.", response.data)
        self.assertIn(f'href="{path}"'.encode(), pending.get("/answers").data)
        self.assertEqual(files.get("/answers/1/page.pdf").status_code, 200)
        self.assertEqual(professor.post(path, data={"grade": "25"}).status_code, 303)
        with self.session_factory() as session:
            answer = session.get(QuestionCorrection, 1)
            self.assertTrue(answer.evaluated)
            self.assertEqual(answer.grade, 10)

    '''
        Verify that assignments for another exam or question do not enable
        correction, while an exact exam/question match enables viewing and grading.
    '''
    def test_assignment_must_match_both_exam_and_question(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        self.assign_professor(question_number=2)
        self.assign_professor(question_number=1, exam_id=81002)
        professor = self.professor_client(82002)
        for method in ("GET", "POST"):
            response = professor.open("/answers/1/correct", method=method, data={"grade": "10"})
            self.assertEqual(response.status_code, 404)
        with self.session_factory() as session:
            self.assertFalse(session.get(QuestionCorrection, 1).evaluated)
        response = self.professor_client(82002, correction_service.PENDING_ANSWERS_TOKEN_SALT).get("/answers")
        self.assertNotIn(b'href="/answers/1/correct"', response.data)
        self.assertIn(b'href="/answers/2/correct"', response.data)
        self.assertEqual(professor.get("/answers/2/correct").status_code, 200)
        self.assertEqual(professor.post("/answers/2/correct", data={"grade": "10"}).status_code, 303)

    '''
        Verify that removing an assignment blocks viewing the grading form and
        submitting edits with 404 while preserving the existing grade and comment.
    '''
    def test_removed_assignment_prevents_editing_an_existing_correction(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        self.assign_professor()
        professor = self.professor_client()
        path = "/answers/1/correct"
        self.assertEqual(professor.post(path, data={
            "grade": "25", "comment": "Original correction",
        }).status_code, 303)
        self.assertEqual(professor.get(path).status_code, 200)
        with self.session_factory.begin() as session:
            session.delete(session.scalar(select(ProfessorAssignment)))
            session.get(QuestionCorrection, 1).professor_id = None
        for method in ("GET", "POST"):
            response = professor.open(path, method=method, data={
                "grade": "20", "comment": "Must not replace the correction",
            })
            self.assertEqual(response.status_code, 404)
            self.assertNotIn(b'name="grade"', response.data)
            self.assertNotIn(b"Original correction", response.data)
        with self.session_factory() as session:
            answer = session.get(QuestionCorrection, 1)
            self.assertTrue(answer.evaluated)
            self.assertEqual(answer.grade, 10)
            self.assertEqual(answer.comment, "Original correction")

    '''
        Verify that invalid exam, professor, and question identifiers display
        specific errors on the form without redirects or saved assignments.
    '''
    def test_assignment_validation_errors_preserve_the_form(self):
        form = {"exam_id": "81001", "professor_id": "82001", "question_number": "2"}
        cases = (
            ({"exam_id": "invalid"}, b"O identificador do exame deve ser um inteiro positivo de 64 bits."),
            ({"exam_id": "81003"}, "Seleciona um exame agendado na lista.".encode()),
            ({"professor_id": "0"}, b"O identificador do professor deve ser um inteiro positivo de 64 bits."),
            ({"question_number": "invalid"}, "O número da questão deve ser um inteiro positivo de 64 bits.".encode()),
        )
        for changes, message in cases:
            with self.subTest(changes=changes):
                response = self.client.post("/assignments", data={**form, **changes})
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Location", response.headers)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertIn(message, response.data)
                self.assertIn(b'<form method="post" action="/assignments">', response.data)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(ProfessorAssignment.id)))

    '''
        Verify that an assignment integrity conflict displays the predefined
        retry message and submitted professor ID.
    '''
    def test_assignment_database_conflict_is_rendered_without_a_session(self):
        conflict = IntegrityError("INSERT", {}, RuntimeError("conflict"))
        with patch.object(self.session_factory, "begin", side_effect=conflict):
            response = self.client.post("/assignments", data={
                "exam_id": "81001", "professor_id": "82001", "question_number": "2",
            })
        self.assertEqual(response.status_code, 200)
        self.assertIn("A atribuição desta questão mudou. Tenta novamente.".encode(), response.data)
        self.assertIn(b'value="82001"', response.data)
        self.assertNotIn("Set-Cookie", response.headers)

    '''
        Verify that missing, non-PDF, empty, unreadable, and failed-processing
        uploads display predefined errors, preserve the exam ID, hide internal
        exception details, and save no source records.
    '''
    def test_upload_errors_use_predefined_messages_without_saving(self):
        cases = (
            (b"not a PDF", "scan.txt", "Só são aceites ficheiros PDF.".encode()),
            (b"", "scan.pdf", "O ficheiro PDF está vazio.".encode()),
            (b"not a PDF", "scan.pdf", "O ficheiro carregado não é um PDF legível.".encode()),
        )
        for contents, filename, message in cases:
            with self.subTest(filename=filename, contents=contents):
                response = self.upload_pdf(contents, filename)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Location", response.headers)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertIn(message, response.data)
                self.assertIn(b'value="81001"', response.data)
                self.assertNotIn("Digitalização a rever", response.text)

        response = self.client.post("/scans/upload", data={"exam_id": "81001"})
        self.assertIn(b"Seleciona um ficheiro PDF.", response.data)
        with patch.object(correction_service, "process_pdf", side_effect=RuntimeError("internal details")):
            response = self.upload_pdf(b"example", "scan.pdf")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Ocorreu um erro ao processar o PDF.", response.data)
        self.assertNotIn(b"internal details", response.data)
        self.assertNotIn("Set-Cookie", response.headers)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(ExamCorrectionPdf.id)))

    '''
        Verify that confirmation URLs repeatedly display success for a saved scan.
    '''
    def test_success_routes_are_repeatable_and_normal_lists_have_no_message(self):
        self.assertEqual(self.upload_pdf(self.make_pdf(4)).status_code, 302)
        cases = (
            ("/assignments/success", "Atribuição do professor guardada com sucesso.".encode()),
            ("/scans/success?scan_id=1", "PDF carregado com sucesso. 4 páginas prontas para correção.".encode()),
        )
        for path, message in cases:
            with self.subTest(path=path):
                for _ in range(2):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(message, response.data)
                    self.assertNotIn("Set-Cookie", response.headers)
        for scan_id in ("", "invalid", "0", "-1", "99"):
            response = self.client.get("/scans/success", query_string={"scan_id": scan_id})
            self.assertEqual(response.status_code, 404)

    '''
        Verify that missing answers, processed PDFs, and original scans return 404.
    '''
    def test_missing_records_return_not_found(self):
        missing = self.professor_client().get("/answers/999/correct")
        self.assertEqual(missing.status_code, 404)
        self.assertIn("A página ou o registo pedido não foi encontrado.", missing.text)
        self.assertEqual(self.professor_client(salt=correction_service.ANSWER_PAGE_TOKEN_SALT).get(
            "/answers/999/page.pdf",
        ).status_code, 404)
        self.assertEqual(self.client.get("/scans/999/original.pdf").status_code, 404)

    '''
        Verify that zero and IDs above the signed 64-bit limit return 404 for
        correction GET and POST requests, answer files, and original scans.
    '''
    def test_out_of_range_record_ids_return_not_found(self):
        professor = self.professor_client()
        files = self.professor_client(salt=correction_service.ANSWER_PAGE_TOKEN_SALT)
        for identifier in (0, 2**63, 10**30):
            for client, path in (
                (professor, f"/answers/{identifier}/correct"),
                (files, f"/answers/{identifier}/page.pdf"),
                (files, f"/answers/{identifier}/page.png"),
                (self.client, f"/scans/{identifier}/original.pdf"),
            ):
                with self.subTest(path=path):
                    self.assertEqual(client.get(path).status_code, 404)
            with self.subTest(identifier=identifier, method="POST"):
                response = professor.post(f"/answers/{identifier}/correct", data={"grade": "10"})
                self.assertEqual(response.status_code, 404)

    '''
        Verify that the largest signed 64-bit record ID supports correction
        viewing and saving, answer PDF and PNG access, and original scan downloads.
    '''
    def test_largest_sqlite_record_id_remains_accessible(self):
        identifier = 2**63 - 1
        pdf = self.make_pdf(1)
        with pymupdf.open(stream=pdf, filetype="pdf") as document:
            png = document[0].get_pixmap().tobytes("png")
        with self.session_factory.begin() as session:
            source = ExamCorrectionPdf(id=identifier, exam_id=81001, filename="scan.pdf", pdf_file=pdf)
            source.corrections = [QuestionCorrection(
                id=identifier, sheet_id=1, question_number=1,
                page_pdf_file=pdf, page_png_file=png,
            )]
            session.add(source)
        self.assign_professor()
        professor = self.professor_client()
        files = self.professor_client(salt=correction_service.ANSWER_PAGE_TOKEN_SALT)
        for client, path in (
            (professor, f"/answers/{identifier}/correct"),
            (files, f"/answers/{identifier}/page.pdf"),
            (files, f"/answers/{identifier}/page.png"),
            (self.client, f"/scans/{identifier}/original.pdf"),
        ):
            with self.subTest(path=path):
                self.assertEqual(client.get(path).status_code, 200)
        self.assertEqual(professor.post(
            f"/answers/{identifier}/correct", data={"grade": "10"}
        ).status_code, 303)

    def test_publication_requires_all_grades_synced_and_schedules_future_release(self):
        self.delivered_ids = ["41"]
        self.store_graded_sheet()
        self.app.config["GRADES_CORRECTION_SECRET"] = "test-grades-secret"
        future_local = datetime.now().astimezone() + timedelta(days=1)
        response = self.client.post("/results/publication", data={
            "exam_id": "81001",
            "release_at": future_local.strftime("%Y-%m-%dT%H:%M"),
        })
        self.assertEqual(response.status_code, 303)
        with self.session_factory() as session:
            publication = session.get(ExamPublication, 81001)
            self.assertIsNotNone(publication)
            self.assertGreater(publication.release_at, correction_service.current_utc_time())

        state = self.app.test_client().get(
            "/internal/exams/81001/release-state?sheet_id=41",
            headers={"Authorization": "Bearer test-grades-secret"},
        )
        self.assertEqual(state.status_code, 200)
        self.assertFalse(state.json["published"])
        self.assertFalse(state.json["review_available"])

    def test_publication_rejects_incomplete_answers_and_blocks_edits_after_release(self):
        self.delivered_ids = ["41"]
        self.store_answers_for_distribution(81001, [41])
        future_local = datetime.now().astimezone() + timedelta(days=1)
        response = self.client.post("/results/publication", data={
            "exam_id": "81001",
            "release_at": future_local.strftime("%Y-%m-%dT%H:%M"),
        })
        self.assertEqual(response.status_code, 422)
        self.assertIn("Todos os cadernos entregues", response.text)

        self.store_graded_sheet(exam_id=81002, sheet_id=42)
        with self.session_factory.begin() as session:
            session.add(ExamPublication(
                exam_id=81002,
                release_at=correction_service.current_utc_time() - timedelta(minutes=1),
            ))
        professor = self.professor_client(82001)
        response = professor.post("/answers/5/correct", data={"grade": "50"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("usa o processo de revisão", response.text)
        self.grade_delivery.assert_not_called()
        with self.session_factory() as session:
            answer = session.scalar(select(QuestionCorrection).where(
                QuestionCorrection.exam_id == 81002,
                QuestionCorrection.sheet_id == 42,
                QuestionCorrection.question_number == 1,
            ))
            self.assertEqual(answer.grade, 10.0)

    def test_publication_requires_incomplete_scanned_sheets_to_be_corrected(self):
        self.delivered_ids = ["41", "42"]
        self.store_graded_sheet()
        with self.session_factory.begin() as session:
            source = ExamCorrectionPdf(
                exam_id=81001, filename="incomplete.pdf", pdf_file=b"incomplete",
                needs_review=True,
                review_issues=[{"reason": "missing_page_qr", "details": {"pdf_page": 1}}],
                sheets=[ScannedSheet(sheet_id=42, ready=False, review_issues=[])],
            )
            session.add(source)
            session.flush()
            scan_id = source.id
        future_local = datetime.now().astimezone() + timedelta(days=1)
        data = {"exam_id": "81001", "release_at": future_local.strftime("%Y-%m-%dT%H:%M")}
        self.assertEqual(self.client.post("/results/publication", data=data).status_code, 422)
        self.assertEqual(self.client.post(f"/scans/{scan_id}/confirm-review").status_code, 303)
        self.assertEqual(self.client.post("/results/publication", data=data).status_code, 422)

        with self.session_factory.begin() as session:
            session.add(ExamCorrectionPdf(
                exam_id=81001, filename="rescanned.pdf", pdf_file=b"rescanned",
                corrections=[
                    QuestionCorrection(
                        sheet_id=42, question_number=number, professor_id=82000 + number,
                        page_pdf_file=b"pdf", page_png_file=b"png", evaluated=True,
                        grade=10, grade_percentage=1000 / self.grade_limits["81001"][str(number)],
                        grade_revision=1, synced_grade_revision=1,
                    )
                    for number in range(1, 5)
                ],
            ))
        self.assertEqual(self.client.post("/results/publication", data=data).status_code, 303)

    def test_publication_requires_admin_confirmation_for_unidentified_scan_pages(self):
        self.delivered_ids = ["41"]
        self.store_graded_sheet()
        with self.session_factory.begin() as session:
            source = ExamCorrectionPdf(
                exam_id=81001, filename="unknown.pdf", pdf_file=b"unknown",
                needs_review=True,
                review_issues=[{"reason": "missing_page_qr", "details": {"pdf_page": 1}}],
            )
            session.add(source)
            session.flush()
            scan_id = source.id
        data = {
            "exam_id": "81001",
            "release_at": (datetime.now().astimezone() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
        }
        self.assertEqual(self.client.post("/results/publication", data=data).status_code, 422)
        self.assertIn("Confirmar análise", self.client.get("/scans").text)
        self.assertEqual(self.professor_client().post(f"/scans/{scan_id}/confirm-review").status_code, 403)
        self.assertEqual(self.client.post("/scans/999/confirm-review").status_code, 404)
        self.assertEqual(self.client.post(f"/scans/{scan_id}/confirm-review").status_code, 303)
        with self.session_factory() as session:
            self.assertTrue(session.get(ExamCorrectionPdf, scan_id).unidentified_pages_confirmed)
        self.assertIn("Análise das páginas não identificadas confirmada", self.client.get("/scans?review_confirmed=1").text)
        self.assertEqual(self.upload_pdf(self.make_scan(f"42:7:{q}" for q in range(1, 5))).status_code, 302)
        self.assertEqual(self.client.post("/results/publication", data=data).status_code, 422)
        self.assertEqual(self.client.post("/results/publication", data={
            "exam_id": "81001", "action": "confirm_unknown", "sheet_id": "42",
        }).status_code, 303)
        self.assertEqual(self.client.post("/results/publication", data=data).status_code, 303)

    def test_scan_occurrence_confirmation_checks_presence_and_scope(self):
        self.delivered_ids = ["41", "42"]
        with self.session_factory.begin() as session:
            source = ExamCorrectionPdf(
                exam_id=81001, filename="unknown.pdf", pdf_file=b"unknown",
                needs_review=True,
                review_issues=[{"reason": "missing_page_qr", "details": {"pdf_page": 1}}],
                sheets=[
                    ScannedSheet(sheet_id=sheet_id, ready=False, review_issues=[
                        {"reason": "missing_presence", "details": {"sheet_id": sheet_id}},
                    ]) for sheet_id in (42, 82)
                ],
            )
            session.add(source)
            session.add_all([
                SheetIncident(exam_id=81001, sheet_id=sheet_id, reason="unknown")
                for sheet_id in (3, 42, 82)
            ])
            session.flush()
            scan_id = source.id

        data = {"exam_id": "81001", "scan_id": str(scan_id), "action": "confirm_scan_occurrences"}
        self.assertIn("Confirmar análise e exclusões", self.client.get("/scans").text)
        self.attendance_closing = "2099-01-01T12:00:00+00:00"
        self.assertEqual(self.client.post("/results/publication", data=data).status_code, 422)
        with self.session_factory() as session:
            self.assertFalse(session.get(ExamCorrectionPdf, scan_id).unidentified_pages_confirmed)
            self.assertFalse(session.get(SheetIncident, (81001, 82)).confirmed)

        self.attendance_closing = "2020-01-01T12:00:00+00:00"
        self.assertEqual(self.client.post("/results/publication", data=data).status_code, 303)
        with self.session_factory() as session:
            self.assertTrue(session.get(ExamCorrectionPdf, scan_id).unidentified_pages_confirmed)
            self.assertTrue(session.get(SheetIncident, (81001, 82)).confirmed)
            self.assertFalse(session.get(SheetIncident, (81001, 42)).confirmed)
            self.assertFalse(session.get(SheetIncident, (81001, 3)).confirmed)
        publication = self.client.get("/results/publication?exam_id=81001")
        self.assertIn("Análise das páginas não identificadas confirmada", publication.text)
        self.assertIn("Exclusão confirmada", publication.text)
        self.assertIn("Presença registada entretanto", publication.text)

    def test_publication_date_must_still_be_future_after_acquiring_write_lock(self):
        self.delivered_ids = ["41"]
        self.store_graded_sheet()
        release_value = (datetime.now().astimezone() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
        release_at = correction_service.parse_local_release_time(release_value)
        with patch.object(correction_service, "current_utc_time", side_effect=[
            release_at - timedelta(seconds=1), release_at - timedelta(seconds=1), release_at + timedelta(seconds=1),
        ]):
            response = self.client.post("/results/publication", data={
                "exam_id": "81001", "release_at": release_value,
            })
        self.assertEqual(response.status_code, 422)
        with self.session_factory() as session:
            self.assertIsNone(session.get(ExamPublication, 81001))

    def test_pending_grade_delays_the_whole_exam_and_review_deadline(self):
        self.delivered_ids = ["41"]
        self.store_graded_sheet()
        self.app.config["GRADES_CORRECTION_SECRET"] = "test-grades-secret"
        future_local = datetime.now().astimezone() + timedelta(days=1)
        response = self.client.post("/results/publication", data={
            "exam_id": "81001",
            "release_at": future_local.strftime("%Y-%m-%dT%H:%M"),
        })
        self.assertEqual(response.status_code, 303)
        with self.session_factory() as session:
            release_at = session.get(ExamPublication, 81001).release_at

        self.grade_delivery.side_effect = TimeoutError
        with patch.object(correction_service, "current_utc_time", return_value=release_at - timedelta(minutes=1)):
            response = self.professor_client(82001).post(
                "/answers/1/correct", data={"grade": "50", "comment": "Atualizada"},
                follow_redirects=True,
            )
        self.assertIn("Nota pendente de envio", response.text)

        internal = self.app.test_client()
        headers = {"Authorization": "Bearer test-grades-secret"}
        after_release = release_at + timedelta(hours=2)
        with patch.object(correction_service, "current_utc_time", return_value=after_release):
            for sheet_id in (41, 42):
                state = internal.get(f"/internal/exams/81001/release-state?sheet_id={sheet_id}", headers=headers)
                self.assertFalse(state.json["published"])
            request = internal.post(
                "/internal/exams/81001/sheets/41/review-request",
                headers=headers,
            )
            self.assertEqual(request.status_code, 409)

        def accepted_delivery(outgoing, **kwargs):
            response = io.BytesIO()
            response.status = 204
            response.geturl = lambda: outgoing.full_url
            return response

        self.grade_delivery.side_effect = accepted_delivery
        with patch.object(correction_service, "current_utc_time", return_value=after_release):
            self.assertEqual(self.client.post("/grades/retry").status_code, 303)
            state = internal.get("/internal/exams/81001/release-state?sheet_id=41", headers=headers)
            self.assertTrue(state.json["published"])
            self.assertEqual(state.json["review_deadline"], (after_release + timedelta(days=7)).isoformat() + "Z")
            request = internal.post(
                "/internal/exams/81001/sheets/41/review-request",
                headers=headers,
            )
            self.assertEqual(request.status_code, 201)

    def test_publication_waits_for_every_pending_grade(self):
        self.store_graded_sheet()
        self.app.config["GRADES_CORRECTION_SECRET"] = "test-grades-secret"
        release_at = correction_service.current_utc_time() - timedelta(hours=1)
        with self.session_factory.begin() as session:
            session.add(ExamPublication(
                exam_id=81001, release_at=release_at, last_synced_at=release_at - timedelta(hours=1),
            ))
        internal = self.app.test_client()
        headers = {"Authorization": "Bearer test-grades-secret"}
        state = internal.get("/internal/exams/81001/release-state", headers=headers)
        self.assertEqual(state.json["release_at"], release_at.isoformat() + "Z")

        with self.session_factory.begin() as session:
            for answer_id in (1, 2):
                session.get(QuestionCorrection, answer_id).grade_revision += 1

        def accepted_delivery(outgoing, **kwargs):
            response = io.BytesIO()
            response.status = 204
            response.geturl = lambda: outgoing.full_url
            return response

        def partial_delivery(outgoing, **kwargs):
            if "/questions/2/" in outgoing.full_url:
                raise TimeoutError
            return accepted_delivery(outgoing, **kwargs)

        self.grade_delivery.side_effect = partial_delivery
        first_sync = release_at + timedelta(minutes=10)
        with patch.object(correction_service, "current_utc_time", return_value=first_sync):
            self.client.post("/grades/retry")
            state = internal.get("/internal/exams/81001/release-state", headers=headers)
            self.assertFalse(state.json["published"])

        self.grade_delivery.side_effect = accepted_delivery
        final_sync = release_at + timedelta(minutes=20)
        with patch.object(correction_service, "current_utc_time", return_value=final_sync):
            self.client.post("/grades/retry")
            state = internal.get("/internal/exams/81001/release-state", headers=headers)
            self.assertTrue(state.json["published"])
            self.assertEqual(state.json["release_at"], final_sync.isoformat() + "Z")
            self.assertEqual(state.json["review_deadline"], (final_sync + timedelta(days=7)).isoformat() + "Z")

    def test_review_request_requires_published_complete_sheet_and_is_single_use(self):
        self.store_graded_sheet()
        self.app.config["GRADES_CORRECTION_SECRET"] = "test-grades-secret"
        request_path = "/internal/exams/81001/sheets/41/review-request"
        internal = self.app.test_client()
        headers = {"Authorization": "Bearer test-grades-secret"}

        self.assertEqual(internal.post(request_path).status_code, 403)
        with self.session_factory.begin() as session:
            session.add(ExamPublication(
                exam_id=81001,
                release_at=correction_service.current_utc_time() + timedelta(minutes=1),
            ))
        self.assertEqual(internal.post(request_path, headers=headers).status_code, 409)

        with self.session_factory.begin() as session:
            publication = session.get(ExamPublication, 81001)
            publication.release_at = correction_service.current_utc_time() - timedelta(hours=1)
        created = internal.post(request_path, headers=headers)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json["status"], "requested")
        self.assertEqual(internal.post(request_path, headers=headers).status_code, 409)

        with self.session_factory.begin() as session:
            publication = session.get(ExamPublication, 81001)
            publication.release_at = correction_service.current_utc_time() - timedelta(days=8)
            session.delete(session.get(ReviewRequest, 1))
        expired = internal.post(request_path, headers=headers)
        self.assertEqual(expired.status_code, 409)

    def test_review_request_stays_pending_until_an_eligible_professor_is_available(self):
        self.store_graded_sheet()
        self.professors = [
            {"professor_id": str(identifier), "name": f"Professor {identifier}"}
            for identifier in range(82001, 82005)
        ]
        with self.session_factory.begin() as session:
            request = ReviewRequest(
                exam_id=81001, sheet_id=41, status="requested",
                requested_at=correction_service.current_utc_time(),
            )
            session.add(request)
            session.flush()
            answers = session.scalars(select(QuestionCorrection).where(
                QuestionCorrection.exam_id == 81001,
                QuestionCorrection.sheet_id == 41,
            )).all()
            session.add_all(
                QuestionReview(
                    review_request_id=request.id,
                    question_correction_id=answer.id,
                )
                for answer in answers
            )
            request_id = request.id

        blocked = self.client.get("/reviews")
        self.assertEqual(blocked.status_code, 200)
        self.assertIn("Pendente de atribuição", blocked.text)
        self.assertIn("O pedido continua pendente.", blocked.text)
        self.assertIn("Não há professores elegíveis associados a esta disciplina.", blocked.text)
        self.assertNotIn("N?o foi poss?vel carregar os professores da disciplina.", blocked.text)
        self.assertNotIn('name="reviewer_id" required>', blocked.text)

        self.professors.append({"professor_id": "82005", "name": "Professor 82005"})
        available = self.client.get("/reviews")
        self.assertIn('<option value="82005">Professor 82005</option>', available.text)
        assigned = self.client.post("/reviews", data={
            "review_request_id": str(request_id), "reviewer_id": "82005",
        })
        self.assertEqual(assigned.status_code, 303)
        with self.session_factory() as session:
            request = session.get(ReviewRequest, request_id)
            self.assertEqual((request.status, request.reviewer_id), ("assigned", 82005))

    def test_review_page_distinguishes_unavailable_professor_lookup_from_empty_list(self):
        self.store_graded_sheet()
        with self.session_factory.begin() as session:
            review_request = ReviewRequest(
                exam_id=81001, sheet_id=41, status="requested",
                requested_at=correction_service.current_utc_time(),
            )
            session.add(review_request)
            session.flush()
            answers = session.scalars(select(QuestionCorrection).where(
                QuestionCorrection.exam_id == 81001,
                QuestionCorrection.sheet_id == 41,
            )).all()
            session.add_all(
                QuestionReview(review_request_id=review_request.id, question_correction_id=answer.id)
                for answer in answers
            )

        self.professors = None
        unavailable = self.client.get("/reviews")
        self.assertEqual(unavailable.status_code, 200)
        self.assertIn("O pedido continua pendente.", unavailable.text)
        self.assertIn("N\u00e3o foi poss\u00edvel carregar os professores da disciplina.", unavailable.text)
        self.assertNotIn("N\u00e3o h\u00e1 professores eleg\u00edveis associados a esta disciplina.", unavailable.text)
        self.assertNotIn('name="reviewer_id" required>', unavailable.text)

    def test_reviewers_are_excluded_per_sheet_not_per_exam(self):
        self.store_graded_sheet(sheet_id=41)
        self.store_graded_sheet(sheet_id=42)
        with self.session_factory.begin() as session:
            sheet_42_q1 = session.scalar(select(QuestionCorrection).where(
                QuestionCorrection.exam_id == 81001,
                QuestionCorrection.sheet_id == 42,
                QuestionCorrection.question_number == 1,
            ))
            sheet_42_q1.professor_id = 82005
            requests = []
            for sheet_id in (41, 42):
                review_request = ReviewRequest(
                    exam_id=81001, sheet_id=sheet_id, status="requested",
                    requested_at=correction_service.current_utc_time(),
                )
                session.add(review_request)
                session.flush()
                answers = session.scalars(select(QuestionCorrection).where(
                    QuestionCorrection.exam_id == 81001,
                    QuestionCorrection.sheet_id == sheet_id,
                )).all()
                session.add_all(
                    QuestionReview(
                        review_request_id=review_request.id,
                        question_correction_id=answer.id,
                    )
                    for answer in answers
                )
                requests.append(review_request.id)

        page = self.client.get("/reviews")
        self.assertEqual(page.status_code, 200)
        self.assertIn('<option value="82005">Professor 82005</option>', page.text)
        self.assertIn('<option value="82001">Professor 82001</option>', page.text)

        # A reviewer who corrected the other sheet remains eligible, while a
        # reviewer of the target sheet itself is rejected on submission too.
        rejected = self.client.post("/reviews", data={
            "review_request_id": str(requests[0]), "reviewer_id": "82001",
        })
        self.assertEqual(rejected.status_code, 200)
        with self.session_factory() as session:
            self.assertIsNone(session.get(ReviewRequest, requests[0]).reviewer_id)
        self.assertEqual(self.client.post("/reviews", data={
            "review_request_id": str(requests[0]), "reviewer_id": "82005",
        }).status_code, 303)
        self.assertEqual(self.client.post("/reviews", data={
            "review_request_id": str(requests[1]), "reviewer_id": "82005",
        }).status_code, 200)
        self.assertEqual(self.client.post("/reviews", data={
            "review_request_id": str(requests[1]), "reviewer_id": "82001",
        }).status_code, 303)

    def test_publication_allows_confirmed_missing_sheet_and_later_recovers_only_that_sheet(self):
        self.store_graded_sheet()
        self.delivered_ids = ["41", "42"]
        self.attendance_closing = "2099-01-01T12:00:00+00:00"
        self.app.config["GRADES_CORRECTION_SECRET"] = "test-grades-secret"
        with self.session_factory.begin() as session:
            session.add_all(ProfessorAssignment(exam_id=81001, question_number=q, professor_id=82000 + q)
                            for q in range(1, 5))
        path = "/results/publication"
        data = {"exam_id": "81001", "release_at": (datetime.now().astimezone() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")}
        self.assertEqual(self.client.post(path, data=data).status_code, 422)
        self.attendance_closing = "2020-01-01T12:00:00+00:00"
        self.assertEqual(self.client.post(path, data=data).status_code, 422)
        self.assertEqual(self.client.post(path, data={
            "exam_id": "81001", "action": "finalize_scans",
        }).status_code, 303)
        self.assertIn("Extraviado", self.client.get(path + "?exam_id=81001").text)
        self.assertEqual(self.client.post(path, data=data).status_code, 303)
        with self.session_factory() as session:
            release_at = session.get(ExamPublication, 81001).release_at
        internal = self.app.test_client()
        headers = {"Authorization": "Bearer test-grades-secret"}
        state_path = "/internal/exams/81001/release-state"
        recovered_at = release_at + timedelta(days=2)
        with patch.object(correction_service, "current_utc_time", return_value=recovered_at):
            original = internal.get(state_path + "?sheet_id=41", headers=headers).json
            lost = internal.get(state_path + "?sheet_id=42", headers=headers).json
            self.assertTrue(original["published"] and not original["unavailable"])
            self.assertTrue(lost["published"] and lost["unavailable"])
            self.assertIsNone(lost["review_deadline"])
            self.assertNotIn("lost", str(lost))
            self.assertEqual(self.upload_pdf(self.make_scan([f"42:7:{q}" for q in range(1, 5)])).status_code, 302)
            def confirm(outgoing, **kwargs):
                response = io.BytesIO()
                response.status = 204
                response.geturl = lambda: outgoing.full_url
                return response
            self.grade_delivery.side_effect = confirm
            for question in range(1, 5):
                self.assign_professor(question_number=question)
                self.assertEqual(self.professor_client(82000 + question).post(
                    f"/answers/{4 + question}/correct", data={"grade": "50"},
                ).status_code, 303)
                if question < 4:
                    self.assertTrue(internal.get(state_path + "?sheet_id=42", headers=headers).json["unavailable"])
            recovered = internal.get(state_path + "?sheet_id=42", headers=headers).json
            self.assertFalse(recovered["unavailable"])
            self.assertEqual(recovered["release_at"], recovered_at.isoformat() + "Z")
            self.assertEqual(recovered["review_deadline"], (recovered_at + timedelta(days=7)).isoformat() + "Z")
            self.assertEqual(internal.get(state_path + "?sheet_id=41", headers=headers).json, original)

    def test_admin_assigns_other_reviewers_and_review_replaces_final_grade_only_after_all_questions(self):
        self.store_graded_sheet()
        self.app.config["GRADES_CORRECTION_SECRET"] = "test-grades-secret"
        with self.session_factory.begin() as session:
            session.add(ExamPublication(
                exam_id=81001,
                release_at=correction_service.current_utc_time() - timedelta(hours=1),
            ))
        internal = self.app.test_client()
        created = internal.post(
            "/internal/exams/81001/sheets/41/review-request",
            headers={"Authorization": "Bearer test-grades-secret"},
        )
        self.assertEqual(created.status_code, 201)
        request_id = int(created.json["review_request_id"])

        invalid_assignment = self.client.post("/reviews", data={
            "review_request_id": str(request_id),
            "reviewer_id": "82001",
        })
        self.assertEqual(invalid_assignment.status_code, 200)
        self.assertIn("não tenha participado na correção original", invalid_assignment.text)

        assigned = self.client.post("/reviews", data={
            "review_request_id": str(request_id),
            "reviewer_id": "82005",
        })
        self.assertEqual(assigned.status_code, 303)
        with self.session_factory() as session:
            review_ids = session.scalars(
                select(QuestionReview.id)
                .where(QuestionReview.review_request_id == request_id)
                .order_by(QuestionReview.id)
            ).all()

        wrong_professor = self.professor_client(
            82006, salt=correction_service.REVIEW_GRADE_ANSWER_TOKEN_SALT,
        )
        self.assertEqual(
            wrong_professor.get(f"/review-answers/{review_ids[0]}/correct").status_code,
            404,
        )

        def accepted_review_delivery(outgoing, **kwargs):
            response = io.BytesIO()
            response.status = 204
            response.geturl = lambda: outgoing.full_url
            return response

        self.grade_delivery.side_effect = TimeoutError
        reviewer = self.professor_client(
            82005, salt=correction_service.REVIEW_GRADE_ANSWER_TOKEN_SALT,
        )
        blinded_page = reviewer.get(f"/review-answers/{review_ids[0]}/correct")
        self.assertEqual(blinded_page.status_code, 200)
        self.assertNotIn("Original", blinded_page.text)
        for invalid in ("X" * 1001, "\n".join(["X"] * 11)):
            response = reviewer.post(f"/review-answers/{review_ids[0]}/correct", data={"grade": "50", "comment": invalid})
            self.assertIn("1000 caracteres e 10 linhas", response.text)
            with self.session_factory() as session:
                self.assertIsNone(session.get(QuestionReview, review_ids[0]).grade)
        for index, review_id in enumerate(review_ids, start=1):
            response = reviewer.post(
                f"/review-answers/{review_id}/correct",
                data={"grade": "50", "comment": f"Revisão Q{index}"},
            )
            if index < 4:
                self.assertEqual(response.status_code, 303)
                self.assertIn("/review-answers?saved=1", response.location)
            else:
                self.assertEqual(response.status_code, 200)
                self.assertIn("atualização final está pendente", response.text)

        pdf_path = "/internal/exams/81001/sheets/41/correction.pdf"
        headers = {"Authorization": "Bearer test-grades-secret"}
        with self.session_factory() as session:
            self.assertEqual(session.get(ReviewRequest, request_id).status, "awaiting_sync")
        original_pdf = internal.get(pdf_path + "?version=original", headers=headers)
        reviewed_pdf = internal.get(pdf_path + "?version=review", headers=headers)
        self.assertEqual(original_pdf.status_code, 200)
        self.assertEqual(reviewed_pdf.status_code, 200)
        with pymupdf.open(stream=original_pdf.data) as document:
            self.assertIn("Original", document[0].get_text())
        with pymupdf.open(stream=reviewed_pdf.data) as document:
            self.assertIn("20 pontos", document[0].get_text().replace("\u00a0", " "))
        self.grade_delivery.side_effect = accepted_review_delivery
        self.assertEqual(self.client.post("/grades/retry").status_code, 303)
        self.assertEqual(internal.get(pdf_path + "?version=review", headers=headers).data, reviewed_pdf.data)

        with self.session_factory() as session:
            review_request = session.get(ReviewRequest, request_id)
            reviews = session.scalars(
                select(QuestionReview)
                .where(QuestionReview.review_request_id == request_id)
                .order_by(QuestionReview.id)
            ).all()
            originals = session.scalars(
                select(QuestionCorrection)
                .where(QuestionCorrection.exam_id == 81001, QuestionCorrection.sheet_id == 41)
                .order_by(QuestionCorrection.question_number)
            ).all()
        self.assertEqual(review_request.status, "completed")
        self.assertEqual([row.grade for row in reviews], [20.0, 30.0, 15.0, 35.0])
        self.assertEqual([row.grade for row in originals], [10.0, 10.0, 10.0, 10.0])
        self.assertEqual(self.grade_delivery.call_count, 2)
        final_page = reviewer.get(f"/review-answers/{review_ids[-1]}/correct/success")
        self.assertEqual(final_page.status_code, 200)
        self.assertIn("Revisão concluída", final_page.text)


if __name__ == "__main__":
    unittest.main()
