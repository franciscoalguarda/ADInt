"""T02: failure recovery, duplicate requests and authorization through the portal."""

import json
import re
import unittest
from datetime import datetime, timedelta, timezone

import pymupdf

from integration_tests.service_harness import (
    Browser, PASSWORD, ServiceIntegrationTestCase, decode_corner, rasterize_sheet, read_db,
)


class FailuresAndAccessT02(ServiceIntegrationTestCase):
    def test_failures_recovery_and_access_control(self):
        clock = self.start_services()
        root = self.root
        proxy = self.urls["proxy"]
        users, course = self.register_users("T02")
        admin_id, invigilator_id = users["Admin T02"], users["Vigilante T02"]
        ana, bruno = users["Ana T02"], users["Bruno T02"]
        professor_ids = {users[f"Professor {number} T02"] for number in range(1, 6)}
        admin = Browser(proxy).login(admin_id)
        exam = self.schedule_and_print(admin, course, "2030-01-15", (ana, bruno))
        other_exam = self.schedule_and_print(admin, course, "2030-01-16", (ana,))
        planned = {row["student_id"]: row["id"] for row in read_db(root, "printing",
                   "SELECT student_id, id FROM resolution_sheets WHERE exam_id=?", (exam,))}
        other_sheet = read_db(root, "printing", "SELECT id FROM resolution_sheets WHERE exam_id=?", (other_exam,))[0]["id"]
        sheet_a, sheet_b = planned[ana], planned[bruno]
        scans, qr = {}, {}
        printed = Browser(self.urls["printing"]).request(f"/exams/{exam}/pdf")
        with pymupdf.open(stream=printed, filetype="pdf") as document:
            self.assertEqual(len(document), 10)
            for start in (0, 5):
                cover = decode_corner(document[start])
                sheet = int(cover.split(":")[0])
                self.assertEqual(cover, f"{sheet}:{course}")
                qr[sheet] = cover
                scans[sheet] = rasterize_sheet(document, start, (1, 0, 0) if sheet == sheet_a else (0, 0, 1))
        self.assertEqual(set(scans), {sheet_a, sheet_b})
        foreign_pdf = Browser(self.urls["printing"]).request(f"/exams/{other_exam}/pdf")
        with pymupdf.open(stream=foreign_pdf, filetype="pdf") as document:
            foreign_qr = decode_corner(document[0])
            self.assertEqual(foreign_qr, f"{other_sheet}:{course}")
            foreign_scan = rasterize_sheet(document, 0, (0, 1, 0))

        print("T02: unauthorized requests and attendance conflicts", flush=True)
        Browser(proxy).text("/admin/exams", final_path="/login")
        Browser(proxy).request("/printing/exams", status=404)
        Browser(self.urls["admin"]).request("/exams", status=403)
        direct_admin = Browser(self.urls["admin"])
        for path in ("/internal/exams", f"/internal/exams/{exam}",
                     f"/internal/exams/{exam}/enrollments/{ana}", f"/internal/exams/{exam}/sheets/{sheet_a}"):
            self.assertEqual(json.loads(direct_admin.request(path, status=403)), {"error": "forbidden"})
        direct_admin.request(f"/internal/exams/{exam}/enrollments/{ana}", status=403,
                             headers={"Authorization": f"Bearer {self.environment['CORRECTION_PROXY_SECRET']}"})
        direct_admin.request(f"/internal/exams/{exam}", status=403,
                             headers={"Authorization": f"Bearer {self.environment['EXAM_PRESENCE_PROXY_SECRET']}"})
        Browser(self.urls["correction"]).request("/assignments", status=403)
        Browser(self.urls["exam_presence"]).request("/", status=403)
        Browser(self.urls["grades"]).request("/results", status=403)
        students = {identifier: Browser(proxy).login(identifier, "/my-exams") for identifier in (ana, bruno)}
        students[ana].request("/admin/exams", status=403)
        students[ana].request("/correction/assignments", status=403)
        invigilator = Browser(proxy).login(invigilator_id, "/exam-presence/")

        def presence(civil, code, status):
            return json.loads(invigilator.request("/exam-presence/api/presences", payload={
                "exam_id": str(exam), "civil_id_number": civil, "qr": code,
            }, status=status))

        self.assertEqual(presence("01000001", qr[sheet_a], 409)["error"], "attendance_not_started")
        clock.value = datetime(2030, 1, 15, 11, tzinfo=timezone.utc).timestamp()
        self.assertEqual(presence("01000001", foreign_qr, 422)["error"], "sheet_exam_mismatch")
        self.assertEqual(read_db(root, "exam_presence", "SELECT student_id FROM student_exam_attendance"), [])
        created = presence("01000001", qr[sheet_a], 201)
        self.assertEqual(presence("01000001", qr[sheet_a], 200), created)
        self.assertEqual(presence("01000002", qr[sheet_a], 409)["error"], "sheet_already_assigned")
        self.assertEqual(presence("01000001", qr[sheet_b], 409)["error"], "student_already_has_sheet")
        presence("01000002", qr[sheet_b], 201)
        self.assertEqual({row["student_id"]: row["sheet_id"] for row in read_db(root, "exam_presence",
                         "SELECT student_id, sheet_id FROM student_exam_attendance")}, planned)
        clock.value = datetime(2030, 1, 15, 13, tzinfo=timezone.utc).timestamp()
        self.assertEqual(presence("01000001", qr[sheet_a], 200), created)

        print("T02: duplicate scan, wrong exam and missing page", flush=True)
        self.assertIn("pertence a outro exame", admin.text("/correction/scans/upload", form={"exam_id": exam},
                      upload=("foreign.pdf", foreign_scan, "application/pdf"), status=422))
        self.assertEqual(read_db(root, "correction", "SELECT id FROM exam_correction_pdfs"), [])
        first = self.upload_scan(admin, exam, scans[sheet_a])
        self.assertIn("4 páginas prontas para correção", first)
        repeated = self.upload_scan(admin, exam, scans[sheet_a])
        self.assertIn("Este PDF já estava registado", repeated)
        self.assertEqual(len(read_db(root, "correction", "SELECT id FROM exam_correction_pdfs")), 1)
        self.assertEqual(len(read_db(root, "correction", "SELECT id FROM question_corrections")), 4)
        with pymupdf.open(stream=scans[sheet_b], filetype="pdf") as document:
            # The scan order is cover, Q3, Q1, Q4, Q2. Remove Q4 only.
            document.delete_page(3)
            incomplete = document.tobytes(deflate=True)
        report = self.upload_scan(admin, exam, incomplete)
        self.assertIn(f"Páginas de resposta em falta no caderno {sheet_b} (4)", report)
        source = read_db(root, "correction", "SELECT id, needs_review FROM exam_correction_pdfs WHERE needs_review=1")[0]
        self.assertEqual(admin.request(f'/correction/scans/{source["id"]}/original.pdf'), incomplete)
        self.assertEqual(read_db(root, "correction", "SELECT id FROM question_corrections WHERE sheet_id=?", (sheet_b,)), [])
        self.assert_dashboard(admin, exam, complete=1, incomplete=1, corrected=0)
        release = datetime(2030, 1, 15, 14, tzinfo=timezone.utc)
        release_form = {"exam_id": exam, "release_at": release.astimezone().strftime("%Y-%m-%dT%H:%M")}
        self.assertIn("têm de estar corrigidos e sincronizados", admin.text("/correction/results/publication", form=release_form, status=422))
        self.assertEqual(read_db(root, "correction", "SELECT exam_id FROM exam_publications"), [])
        self.assertIn("4 páginas prontas para correção", self.upload_scan(admin, exam, scans[sheet_b]))
        admin.text("/correction/assignments", form={"exam_id": exam, "action": "distribute"}, final_path="/correction/assignments/success")
        answers_query = "SELECT id, sheet_id, question_number, professor_id FROM question_corrections ORDER BY sheet_id, question_number"
        assignments_query = "SELECT professor_id, question_number FROM professor_assignment WHERE exam_id=? ORDER BY professor_id"
        answers = read_db(root, "correction", answers_query)
        self.assertEqual(len(answers), 8)
        self.assertEqual({row["professor_id"] for row in answers}, professor_ids)

        print("T02: shared question and conflicting professor assignments", flush=True)
        shared_question = next(
            question for question in range(1, 5)
            if len({row["professor_id"] for row in answers if row["question_number"] == question}) > 1
        )
        shared_professors = {
            row["professor_id"] for row in answers if row["question_number"] == shared_question
        }
        same_question_id = min(shared_professors)
        other_question_id = next(
            row["professor_id"] for row in answers if row["question_number"] != shared_question
        )
        admin.text("/correction/assignments", form={
            "exam_id": exam, "question_number": shared_question,
            "professor_id": same_question_id, "action": "rebalance",
        }, final_path="/correction/assignments/success")
        answers = read_db(root, "correction", answers_query)
        self.assertEqual(
            {row["professor_id"] for row in answers if row["question_number"] == shared_question},
            shared_professors,
        )
        assignments = read_db(root, "correction", assignments_query, (exam,))
        self.assertIn("Este professor já está atribuído a outra questão deste exame", admin.text(
            "/correction/assignments", form={
                "exam_id": exam, "question_number": shared_question,
                "professor_id": other_question_id, "action": "rebalance",
            },
        ))
        self.assertEqual(read_db(root, "correction", answers_query), answers)
        self.assertEqual(read_db(root, "correction", assignments_query, (exam,)), assignments)

        professors = {identifier: Browser(proxy).login(identifier) for identifier in professor_ids}

        print("T02: invalid grade, Grades unavailable, retry and stale deliveries", flush=True)
        row = next(row for row in answers if row["sheet_id"] == sheet_a and row["question_number"] == 1)
        owner_id = row["professor_id"]
        owner = professors[owner_id]
        wrong_id = next(identifier for identifier in professor_ids if identifier != owner_id)
        wrong_professor = professors[wrong_id]
        path = f'/correction/answers/{row["id"]}/correct'
        wrong_professor.request(path, status=404)
        wrong_professor.request(f'/correction/answers/{row["id"]}/page.pdf', status=404)
        wrong_professor.request(path, form={"grade": 100}, status=404)
        owner.request(f'/correction/scans/{source["id"]}/original.pdf', status=403)
        self.assertIn("entre 0 e 100", owner.text(path, form={"grade": 101}))
        self.assertEqual(read_db(root, "correction", "SELECT evaluated FROM question_corrections WHERE id=?", (row["id"],))[0]["evaluated"], 0)

        self.stop_service("grades")
        self.assertIn("Nota pendente de envio", owner.text(path, form={"grade": 40, "comment": "T02 primeira nota"}, final_path=path + "/success"))
        local = read_db(root, "correction", "SELECT grade, grade_revision, synced_grade_revision FROM question_corrections WHERE id=?", (row["id"],))[0]
        self.assertEqual(local, {"grade": 2.0, "grade_revision": 1, "synced_grade_revision": 0})
        self.assertEqual(read_db(root, "grades", "SELECT id FROM question_grades"), [])
        dashboard = self.dashboard_row(admin, exam)
        self.assertRegex(dashboard, r'data-metric="corrected_sheet_count">\s*<span[^>]*>Indisponível')
        self.spawn_service("grades")
        self.wait_for_services({"grades"})
        admin.text("/correction/grades/retry", form={}, final_path="/correction/")
        self.assertEqual(read_db(root, "correction", "SELECT synced_grade_revision FROM question_corrections WHERE id=?", (row["id"],))[0]["synced_grade_revision"], 1)
        grade_api = Browser(self.urls["grades"])
        auth = {"Authorization": f"Bearer {self.environment['GRADES_CORRECTION_SECRET']}"}
        grade_path = f"/internal/exams/{exam}/sheets/{sheet_a}/questions/1/grade"
        before = read_db(root, "grades", "SELECT * FROM question_grades")
        self.assertEqual(len(before), 1)
        grade_api.request(grade_path, method="PUT", payload={"grade": 2, "revision": "1"}, headers=auth, status=204)
        self.assertEqual(read_db(root, "grades", "SELECT * FROM question_grades"), before)
        conflict = grade_api.request(grade_path, method="PUT", payload={"grade": 5, "revision": "1"}, headers=auth, status=409)
        self.assertEqual(json.loads(conflict)["error"], "revision_conflict")
        owner.text(path, form={"grade": 60, "comment": "T02 segunda nota"}, final_path=path + "/success")
        updated = read_db(root, "grades", "SELECT * FROM question_grades")
        self.assertEqual((updated[0]["grade"], updated[0]["revision"]), (3.0, 2))
        grade_api.request(grade_path, method="PUT", payload={"grade": 2, "revision": "1"}, headers=auth, status=204)
        self.assertEqual(read_db(root, "grades", "SELECT * FROM question_grades"), updated)
        owner.text(path, form={"grade": 60, "comment": "T02 segunda nota"}, final_path=path + "/success")
        self.assertEqual(read_db(root, "grades", "SELECT * FROM question_grades"), updated)
        grade_api.request(grade_path, method="PUT", payload={"grade": 5, "revision": "3"}, status=403)

        self.assertIn("têm de estar corrigidos e sincronizados", admin.text("/correction/results/publication", form=release_form, status=422))
        expected = {sheet_a: [3, 0, 4, 2], sheet_b: [2, 1, 3, 2]}
        for answer in answers:
            if answer["id"] == row["id"]:
                continue
            sheet, question = answer["sheet_id"], answer["question_number"]
            correction_path = f'/correction/answers/{answer["id"]}/correct'
            professors[answer["professor_id"]].text(correction_path, form={
                "grade": expected[sheet][question - 1] * 20, "comment": f"Original {sheet} Q{question}",
            }, final_path=correction_path + "/success")
        saved_grades = read_db(root, "grades", "SELECT * FROM question_grades ORDER BY id")
        self.assertIn("Este PDF já estava registado", self.upload_scan(admin, exam, scans[sheet_a]))
        self.assertEqual(read_db(root, "grades", "SELECT * FROM question_grades ORDER BY id"), saved_grades)
        self.assertEqual(len(read_db(root, "correction", "SELECT id FROM question_corrections")), 8)
        self.assert_dashboard(admin, exam, complete=2, incomplete=1, corrected=2)

        print("T02: publication, attempted disclosure and invalid review assignment", flush=True)
        admin.text("/correction/results/publication", form=release_form, final_path="/correction/assignments")
        students[ana].request(f"/grades/results/{exam}/review", form={}, status=409)
        students[ana].request(f"/grades/results/{exam}/resolution.pdf", status=409)
        clock.value = (release + timedelta(minutes=1)).timestamp()
        self.assertRegex(students[ana].text("/grades/results"), r">\s*9 pontos")
        self.assertRegex(students[bruno].text("/grades/results"), r">\s*8 pontos")
        students[bruno].request(f"/grades/results/{other_exam}/resolution.pdf", status=404)
        students[ana].request(f"/grades/results/{exam}/resolution.pdf?student_id={bruno}", status=400)
        students[ana].request(f"/grades/results/{exam}/resolution.pdf?sheet_id={sheet_b}", status=400)
        internal_pdf = f"/internal/exams/{exam}/sheets/{sheet_b}/correction.pdf"
        students[ana].request("/correction" + internal_pdf, status=404)
        Browser(self.urls["correction"]).request(internal_pdf, status=403)
        self.assertIn("As notas já foram publicadas", owner.text(path, form={"grade": 100}))
        self.assertEqual(read_db(root, "grades", "SELECT grade FROM question_grades WHERE sheet_id=? AND question_number=1", (sheet_a,))[0]["grade"], 3)
        self.assertIn("O pedido de revisão foi registado", students[ana].text(f"/grades/results/{exam}/review", form={}, final_path="/grades/results"))
        students[ana].request(f"/grades/results/{exam}/review", form={}, status=409)
        request_rows = read_db(root, "correction", "SELECT id, sheet_id, status FROM review_requests")
        self.assertEqual(len(request_rows), 1)
        request_id = request_rows[0]["id"]
        self.assertEqual(request_rows[0]["sheet_id"], sheet_a)
        self.assertIn("não tenha participado na correção original", admin.text("/correction/reviews", form={
            "review_request_id": request_id, "reviewer_id": owner_id,
        }))
        self.assertEqual(read_db(root, "correction", "SELECT status, reviewer_id FROM review_requests")[0], {"status": "requested", "reviewer_id": None})
        eligible = professor_ids - {answer["professor_id"] for answer in answers if answer["sheet_id"] == sheet_a}
        self.assertEqual(len(eligible), 1)
        reviewer_id = eligible.pop()
        self.assertIn("O professor relator foi atribuído", admin.text("/correction/reviews", form={
            "review_request_id": request_id, "reviewer_id": reviewer_id,
        }, final_path="/correction/reviews"))
        questions = read_db(root, "correction", "SELECT r.id, q.question_number FROM question_reviews r JOIN question_corrections q ON r.question_correction_id=q.id ORDER BY q.question_number")
        self.assertEqual(len(questions), 4)
        revised = [4, 1, 4, 3]
        reviewer = professors[reviewer_id]
        for question in questions:
            number = question["question_number"]
            review_path = f'/correction/review-answers/{question["id"]}/correct'
            owner.request(review_path, status=404)
            final_path = review_path + "/success" if number == 4 else "/correction/review-answers"
            reviewer.text(review_path, form={"grade": revised[number - 1] * 20, "comment": f"T02 revisao Q{number}"}, final_path=final_path)
            if number < 4:
                self.assertRegex(students[ana].text("/grades/results"), r">\s*9 pontos")
                if number == 1:
                    self.assertIn("Não é possível alterar a atribuição", admin.text("/correction/reviews", form={
                        "review_request_id": request_id, "reviewer_id": reviewer_id,
                    }))
        self.assertRegex(students[ana].text("/grades/results"), r">\s*12 pontos")
        self.assertRegex(students[bruno].text("/grades/results"), r">\s*8 pontos")
        with pymupdf.open(stream=students[ana].request(f"/grades/results/{exam}/resolution.pdf"), filetype="pdf") as pdf:
            self.assertEqual(len(pdf), 4)
            for number, page in enumerate(pdf, 1):
                self.assertIn(f"Classificação da revisão: {revised[number-1]} pontos", " ".join(page.get_text().split()))
        self.assertEqual(read_db(root, "correction", "SELECT status FROM review_requests")[0]["status"], "completed")
        self.assertEqual([row["grade"] for row in read_db(root, "correction", "SELECT grade FROM question_corrections WHERE sheet_id=? ORDER BY question_number", (sheet_a,))], expected[sheet_a])
        self.assert_dashboard(admin, exam, complete=2, incomplete=1, corrected=2)

        print("T02: Log interruption and audit reconciliation", flush=True)
        before = len(read_db(root, "log", "SELECT event_id FROM log_events"))
        self.stop_service("log")
        self.assert_dashboard(admin, exam, complete=2, incomplete=1, corrected=2)
        self.assertEqual(len(read_db(root, "log", "SELECT event_id FROM log_events")), before)
        self.spawn_service("log")
        self.wait_for_services({"log"})
        self.assert_dashboard(admin, exam, complete=2, incomplete=1, corrected=2)
        events = [json.loads(line) for line in (root / "events.log").read_text(encoding="utf-8").splitlines()]
        rows = read_db(root, "log", "SELECT * FROM log_events ORDER BY event_id")
        self.assertGreater(len(rows), before)
        self.assertEqual(events, [{
            "event_id": str(item["event_id"]), "client": item["client"], "server": item["server"],
            "endpoint": {"method": item["method"], "path": item["path"]}, "user_id": item["user_id"],
            "resource": {"type": item["resource_type"], "id": item["resource_id"]} if item["resource_id"] else None,
        } for item in rows])
        for actor in (owner_id, admin_id):
            self.assertTrue(any(event["client"] == "correction" and event["server"] == "grades"
                                and event["endpoint"] == {"method": "PUT", "path": grade_path}
                                and event["user_id"] == str(actor) for event in events), actor)
        self.assertTrue(any(event["client"] == "browser" and event["server"] == "proxy"
                            and event["endpoint"]["path"] == "/correction" + internal_pdf
                            and event["user_id"] == str(ana) for event in events))
        event_text = json.dumps(events)
        for secret in (PASSWORD, "01000001", "01000002", self.environment["GRADES_CORRECTION_SECRET"]):
            self.assertNotIn(secret, event_text)
        print(f"T02: passed with {len(events)} persisted audit events", flush=True)

    def schedule_and_print(self, admin, course, day, students):
        admin.text("/admin/exams/schedule", form={"course_id": course, "date": f"{day}T10:00",
                   "enrollment_deadline": f"{day}T09:00", "time_mode": "duration", "duration_minutes": 120,
                   "attendance_tolerance_minutes": 30, "max_grade": 20}, final_path="/admin/exams/success")
        exam = read_db(self.root, "admin", "SELECT id FROM exams ORDER BY id DESC LIMIT 1")[0]["id"]
        contents = "student_id\n" + "".join(f"{student}\n" for student in students)
        admin.text(f"/admin/exams/{exam}/enroll", upload=("students.csv", contents.encode(), "text/csv"), final_path="/admin/enrollments/success")
        admin.text(f"/admin/exams/{exam}/order-printing", form={}, final_path="/admin/exams/printing/success")
        return exam

    def upload_scan(self, admin, exam, contents):
        return admin.text("/correction/scans/upload", form={"exam_id": exam}, upload=("scan.pdf", contents, "application/pdf"),
                          final_path="/correction/scans/success")

    def dashboard_row(self, admin, exam):
        html = admin.text("/admin/dashboard")
        row = re.search(rf'<tr data-exam-id="{exam}">.*?</tr>', html, re.DOTALL)
        self.assertIsNotNone(row)
        return row[0]

    def assert_dashboard(self, admin, exam, *, complete, incomplete, corrected):
        row = self.dashboard_row(admin, exam)
        for metric, value in {"enrolled_count": 2, "present_count": 2, "complete_pdf_count": complete,
                              "missing_pages_pdf_count": incomplete, "corrected_sheet_count": corrected}.items():
            self.assertRegex(row, rf'data-metric="{metric}">\s*{value}\s*</td>')


if __name__ == "__main__":
    unittest.main()
