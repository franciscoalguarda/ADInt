import io
import os
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch
from xmlrpc.client import dumps, loads

import pymupdf

if __package__:
    from .ps_app import create_app as create_printing_app
    from .printing_data import PrintedExam
else:
    from ps_app import create_app as create_printing_app
    from printing_data import PrintedExam


TEST_COURSE = {"course_id": "7", "course_name": "Algorithms"}


class AdminPrintingIntegrationTests(unittest.TestCase):
    """Exercise both services through the real XML-RPC encoder and Flask endpoint."""

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"LOG_SERVICE_SECRET": ""}))
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        with patch.dict(os.environ, {
            "ADMIN_DATABASE_URL": "sqlite:///:memory:",
        }):
            from admin_service import as_app
        as_app.app.extensions["admin_engine"].dispose()
        self.admin_module = as_app
        self.admin_app = as_app.create_app(database_url=f"sqlite:///{(self.root / 'admin.sqlite').as_posix()}")
        self.admin_app.testing = True
        self.admin_app.config["ADMIN_PROXY_SECRET"] = "test-admin-proxy-secret"
        self.addCleanup(self.admin_app.extensions["admin_engine"].dispose)
        self.printing_app = create_printing_app(
            database_url=f"sqlite:///{(self.root / 'printing.sqlite').as_posix()}",
            output_dir=self.root / "output",
        )
        self.printing_app.testing = True
        self.addCleanup(self.printing_app.extensions["printing_engine"].dispose)
        self.client = self.admin_app.test_client()
        self.client.environ_base["HTTP_AUTHORIZATION"] = "Bearer test-admin-proxy-secret"
        printing_client = self.printing_app.test_client()

        class PrintingProxy:
            def __init__(self):
                self.calls = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def print_exam(self, *args):
                return self.call("print_exam", args)

            def get_exam_pdf(self, *args):
                return self.call("get_exam_pdf", args)

            def call(self, method, args):
                self.calls.append((method, args))
                response = printing_client.post(
                    "/RPC2", data=dumps(args, methodname=method), content_type="text/xml",
                )
                if response.status_code != 200:
                    raise AssertionError(f"XML-RPC endpoint returned {response.status_code}")
                return loads(response.data)[0][0]

        self.proxy = PrintingProxy()
        rpc_patch = patch.object(as_app, "ServerProxy", return_value=self.proxy)
        rpc_patch.start()
        self.addCleanup(rpc_patch.stop)
        self.enterContext(patch.object(as_app, "load_course_catalog", return_value={7: "Algorithms"}))
        self.enterContext(patch.object(as_app, "load_student_eligibility", side_effect=(
            lambda course_id, student_ids: dict.fromkeys(student_ids, "eligible")
        )))
        self.exam_date = date.today() + timedelta(days=7)
        self.assertEqual(self.client.post("/exams/schedule", data={
            "course_id": "7", "date": f"{self.exam_date.isoformat()}T10:00",
            "enrollment_deadline": f"{self.exam_date.isoformat()}T09:00",
            "time_mode": "duration", "duration_minutes": "120", "attendance_tolerance_minutes": "30",
        }).status_code, 302)

    def enroll(self, student_ids):
        contents = "student_id\n" + "".join(f"{identifier}\n" for identifier in student_ids)
        return self.client.post("/exams/1/enroll", data={
            "file": (io.BytesIO(contents.encode()), "students.csv"),
        })

    def snapshot(self):
        with self.printing_app.extensions["printing_session_factory"]() as session:
            exam = session.get(PrintedExam, 1)
            return exam.pdf_file, {sheet.student_id: sheet.id for sheet in exam.sheets}

    def test_pdf_is_available_to_admin_after_printing_through_xmlrpc(self):
        listing = self.client.get("/exams", headers={"X-Forwarded-Prefix": "/admin"})
        self.assertIn(b'href="/admin/exams/1/printed.pdf"', listing.data)
        response = self.client.get("/exams/1/printed.pdf")
        self.assertEqual(response.status_code, 404)
        self.assertIn("ainda não foi impresso".encode(), response.data)
        self.assertEqual(self.enroll([10]).status_code, 302)
        self.assertEqual(self.client.post("/exams/1/order-printing").status_code, 302)
        response = self.client.get("/exams/1/printed.pdf")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/pdf")
        self.assertEqual(response.data, self.snapshot()[0])
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(self.proxy.calls[-1], ("get_exam_pdf", ("1",)))

    '''
        Verify through real XML-RPC serialization that enrollment alone leaves
        the PDF unchanged, repeated orders reuse it, and a later explicit order
        adds students while preserving existing QR IDs and rendered pages.
        Repeated CSV IDs and existing enrollments must not add extra sheets.
    '''
    def test_new_students_update_pdf_only_after_another_printing_order(self):
        self.assertEqual(self.enroll([10, 20]).status_code, 302)
        self.assertEqual(self.proxy.calls, [])
        self.assertEqual(self.printing_app.test_client().get("/exams/1/pdf").status_code, 404)
        self.assertEqual(self.client.post("/exams/1/order-printing").status_code, 302)
        original_pdf, original_ids = self.snapshot()
        with pymupdf.open(stream=original_pdf, filetype="pdf") as document:
            self.assertEqual(document.page_count, 10)
            original_page_images = [page.get_pixmap().tobytes("png") for page in document]
        self.assertEqual(self.client.post("/exams/1/order-printing").status_code, 302)
        self.assertEqual(self.snapshot(), (original_pdf, original_ids))
        calls = len(self.proxy.calls)
        enrollment = self.enroll([10, 30, 30, 20, 40])
        self.assertEqual(enrollment.status_code, 302)
        self.assertEqual(enrollment.headers["Location"], "/enrollments/success?count=2")
        repeated = self.enroll([10, 20, 30, 40])
        self.assertEqual(repeated.status_code, 302)
        self.assertEqual(repeated.headers["Location"], "/enrollments/success?count=0")
        self.assertEqual(len(self.proxy.calls), calls)
        self.assertEqual(self.snapshot(), (original_pdf, original_ids))
        self.assertEqual((self.root / "output" / "exam_1.pdf").read_bytes(), original_pdf)
        # Viewing and saving use the stored PDF until another printing order is sent.
        self.assertEqual(self.printing_app.test_client().get("/exams/1/pdf").data, original_pdf)
        self.assertEqual(self.printing_app.test_client().post("/exams/1/pdf/save").status_code, 302)
        self.assertEqual((self.root / "output" / "exam_1.pdf").read_bytes(), original_pdf)
        self.assertEqual(self.client.post("/exams/1/order-printing").status_code, 302)
        updated_pdf, updated_ids = self.snapshot()
        self.assertEqual(set(updated_ids), {10, 20, 30, 40})
        self.assertEqual({student: updated_ids[student] for student in original_ids}, original_ids)
        with pymupdf.open(stream=updated_pdf, filetype="pdf") as document:
            self.assertEqual(document.page_count, 20)
            for index, image in enumerate(original_page_images):
                self.assertEqual(document[index].get_pixmap().tobytes("png"), image)
        self.assertEqual(self.printing_app.test_client().get("/exams/1/pdf").data, updated_pdf)
        self.assertEqual((self.root / "output" / "exam_1.pdf").read_bytes(), updated_pdf)

    '''
        Verify that enrollment succeeds while printing is offline without RPC
        calls or warnings, and the next explicit order expands the PDF with stable IDs.
    '''
    def test_enrollment_while_printing_is_offline_keeps_pdf_until_explicit_order(self):
        self.assertEqual(self.enroll([10, 20]).status_code, 302)
        self.client.post("/exams/1/order-printing")
        original_pdf, original_ids = self.snapshot()
        with patch.object(self.admin_module, "ServerProxy", side_effect=OSError("service offline")) as unavailable_proxy:
            response = self.enroll([30, 40])
            unavailable_proxy.assert_not_called()
        self.assertEqual(response.status_code, 302)
        confirmation = self.client.get(response.headers["Location"])
        self.assertIn(b"2 alunos inscritos com sucesso.", confirmation.data)
        self.assertNotIn("atualização automática do PDF".encode(), confirmation.data)
        self.assertNotIn(b'class="message notice"', confirmation.data)
        self.assertNotIn(b'class="message error"', confirmation.data)
        self.assertEqual(self.snapshot(), (original_pdf, original_ids))
        self.assertEqual(self.client.post("/exams/1/order-printing").status_code, 302)
        updated_pdf, updated_ids = self.snapshot()
        with pymupdf.open(stream=updated_pdf, filetype="pdf") as document:
            self.assertEqual(document.page_count, 20)
        self.assertEqual({student: updated_ids[student] for student in original_ids}, original_ids)

    '''
        Verify that an externally created PDF survives an Admin restart and
        later enrollment unchanged until an explicit order adds the new student's pages.
    '''
    def test_pdf_created_outside_admin_requires_a_new_order_after_admin_restart(self):
        self.assertEqual(self.enroll([10, 20]).status_code, 302)
        self.proxy.print_exam("1", self.exam_date.isoformat(), TEST_COURSE, ["10", "20"])
        original_pdf, original_ids = self.snapshot()
        restarted = self.admin_module.create_app(database_url=self.admin_app.config["DATABASE_URL"])
        restarted.testing = True
        restarted.config["ADMIN_PROXY_SECRET"] = self.admin_app.config["ADMIN_PROXY_SECRET"]
        client = restarted.test_client()
        client.environ_base["HTTP_AUTHORIZATION"] = self.client.environ_base["HTTP_AUTHORIZATION"]
        try:
            response = client.post("/exams/1/enroll", data={
                "file": (io.BytesIO(b"student_id\n30\n"), "students.csv"),
            })
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.snapshot(), (original_pdf, original_ids))
            self.assertEqual(client.post("/exams/1/order-printing").status_code, 302)
        finally:
            restarted.extensions["admin_engine"].dispose()
        updated_pdf, updated_ids = self.snapshot()
        with pymupdf.open(stream=updated_pdf, filetype="pdf") as document:
            self.assertEqual(document.page_count, 15)
        self.assertEqual({student: updated_ids[student] for student in original_ids}, original_ids)

    '''
        Verify that late enrollment is blocked while Admin and direct XML-RPC
        can reprint the same PDF without changing its bytes or sheet identifiers.
    '''
    def test_past_exam_can_be_reprinted_while_enrollment_stays_closed(self):
        self.enroll([10, 20])
        self.client.post("/exams/1/order-printing")
        original = self.snapshot()
        calls = len(self.proxy.calls)
        now = datetime.combine(self.exam_date + timedelta(days=1), time())
        with patch.object(self.admin_module, "exam_now", return_value=now):
            with patch(f"{create_printing_app.__module__}.date", wraps=date) as printing_date:
                printing_date.today.return_value = self.exam_date + timedelta(days=1)
                enrollment_response = self.enroll([30])
                self.assertEqual(len(self.proxy.calls), calls)
                response = self.client.post("/exams/1/order-printing")
                self.assertEqual(len(self.proxy.calls), calls + 1)
                self.assertEqual(self.snapshot(), original)
                self.proxy.print_exam("1", self.exam_date.isoformat(), TEST_COURSE, ["10", "20"])
        self.assertEqual(response.status_code, 302)
        self.assertEqual(enrollment_response.status_code, 409)
        self.assertIn("O prazo de inscrição deste exame terminou.".encode(), enrollment_response.data)
        self.assertEqual(len(self.proxy.calls), calls + 2)
        self.assertEqual(self.snapshot(), original)
        self.assertEqual((self.root / "output" / "exam_1.pdf").read_bytes(), original[0])


if __name__ == "__main__":
    unittest.main()
