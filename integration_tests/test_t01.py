"""T01: two exchanged exam sheets, from enrollment to reviewed results.

Run from the repository root with ``python -m unittest integration_tests.test_t01 -v``.
Each service runs in a separate process with its own temporary database.
"""

import json
import re
import unittest
from datetime import datetime, timedelta, timezone

import pymupdf

from integration_tests.service_harness import (
    Browser, PASSWORD, ServiceIntegrationTestCase, decode_corner, rasterize_sheet, read_db,
)


class SwappedSheetsT01(ServiceIntegrationTestCase):
    def test_full_exam_with_swapped_sheets_and_reviews(self):
        self.run_scenario(self.start_services(automatic_secrets=True))

    def run_scenario(self, clock):
        root = self.root
        proxy = self.urls["proxy"]
        print("T01: creating users, scheduling and ordering print", flush=True)
        users, course = self.register_users("T01")
        ana, bruno = users["Ana T01"], users["Bruno T01"]
        professor_ids = {users[f"Professor {number} T01"] for number in range(1, 6)}
        admin_id, invigilator_id = users["Admin T01"], users["Vigilante T01"]
        admin = Browser(proxy).login(admin_id)
        admin.text("/admin/exams/schedule", form={"course_id": course, "date": "2030-01-15T10:00",
                   "enrollment_deadline": "2030-01-15T09:00", "time_mode": "duration", "duration_minutes": 120,
                   "attendance_tolerance_minutes": 30, "max_grade": 20}, final_path="/admin/exams/success")
        exam = read_db(root, "admin", "SELECT id FROM exams")[0]["id"]
        admin.text(f"/admin/exams/{exam}/enroll", upload=("students.csv", f"student_id\n{ana}\n{bruno}\n".encode(), "text/csv"),
                   final_path="/admin/enrollments/success")
        admin.request(f"/admin/exams/{exam}/printed.pdf", status=404)
        admin.text(f"/admin/exams/{exam}/order-printing", form={}, final_path="/admin/exams/printing/success")
        Browser(proxy).login(ana, "/my-exams").request(f"/admin/exams/{exam}/printed.pdf", status=403)
        planned = {row["student_id"]: row["id"] for row in read_db(root, "printing", "SELECT id, student_id FROM resolution_sheets")}
        self.assertEqual(set(planned), {ana, bruno})
        delivered = {ana: planned[bruno], bruno: planned[ana]}
        expected = {delivered[ana]: [3, 0, 4, 2], delivered[bruno]: [2, 1, 3, 2]}
        colors = {planned[ana]: (1, 0, 0), planned[bruno]: (0, 0, 1)}
        printed = admin.request(f"/admin/exams/{exam}/printed.pdf")
        self.assertEqual(printed, Browser(self.urls["printing"]).request(f"/exams/{exam}/pdf"))
        scans, qr = {}, {}
        with pymupdf.open(stream=printed, filetype="pdf") as document:
            self.assertEqual(len(document), 10)
            for start in (0, 5):
                cover = decode_corner(document[start])
                sheet = int(cover.split(":")[0])
                self.assertEqual(cover, f"{sheet}:{course}")
                qr[sheet] = cover
                scans[sheet] = rasterize_sheet(document, start, colors[sheet])
        self.assertEqual(set(qr), set(planned.values()))

        print("T01: registering exchanged sheets and uploading scans", flush=True)
        clock.value = datetime(2030, 1, 15, 11, tzinfo=timezone.utc).timestamp()
        invigilator = Browser(proxy).login(invigilator_id, "/exam-presence/")
        for student, civil in ((ana, "01000001"), (bruno, "01000002")):
            data = json.loads(invigilator.request("/exam-presence/api/presences", payload={
                "exam_id": str(exam), "civil_id_number": civil, "qr": qr[delivered[student]],
            }, status=201))
            self.assertEqual((data["student_id"], data["sheet_id"]), (str(student), str(delivered[student])))
        self.assertEqual({row["student_id"]: row["sheet_id"] for row in read_db(root, "exam_presence", "SELECT student_id, sheet_id FROM student_exam_attendance")}, delivered)
        clock.value = datetime(2030, 1, 15, 13, tzinfo=timezone.utc).timestamp()
        for sheet, scan in scans.items():
            admin.text("/correction/scans/upload", form={"exam_id": exam},
                       upload=(f"sheet-{sheet}.pdf", scan, "application/pdf"), final_path="/correction/scans/success")
        admin.text("/correction/assignments", form={"exam_id": exam, "action": "distribute"}, final_path="/correction/assignments/success")
        answers = read_db(root, "correction", "SELECT id, sheet_id, question_number, professor_id FROM question_corrections ORDER BY sheet_id, question_number")
        self.assertEqual(len(answers), 8)
        self.assertEqual({row["professor_id"] for row in answers}, professor_ids)
        for professor in professor_ids:
            self.assertEqual(len({row["question_number"] for row in answers if row["professor_id"] == professor}), 1)
        for sheet in delivered.values():
            self.assertEqual(len({row["professor_id"] for row in answers if row["sheet_id"] == sheet}), 4)

        print("T01: correcting and checking all eight answers", flush=True)
        professors = {identifier: Browser(proxy).login(identifier) for identifier in professor_ids}
        for identifier, professor in professors.items():
            rows = [row for row in answers if row["professor_id"] == identifier]
            pending = professor.text("/correction/answers")
            self.assertEqual({int(value) for value in re.findall(r'/correction/answers/(\d+)/correct"', pending)}, {row["id"] for row in rows})
            for row in rows:
                answer, sheet, question = row["id"], row["sheet_id"], row["question_number"]
                path = f"/correction/answers/{answer}"
                with pymupdf.open(stream=professor.request(path + "/page.pdf"), filetype="pdf") as page:
                    self.assertEqual(decode_corner(page[0]), "")
                    self.assert_marker(page[0], colors[sheet])
                professor.text(path + "/correct")
                professor.text(path + "/correct", form={"grade": expected[sheet][question - 1] * 20,
                               "comment": f"Original {sheet} Q{question}"}, final_path=path + "/correct/success")
            corrected = professor.text("/correction/answers/corrected")
            self.assertEqual({int(value) for value in re.findall(r'/correction/answers/(\d+)/correct"', corrected)}, {row["id"] for row in rows})

        print("T01: scheduling publication and comparing both students' results", flush=True)
        students = {student: Browser(proxy).login(student, "/my-exams") for student in delivered}
        release = datetime(2030, 1, 15, 14, tzinfo=timezone.utc)
        admin.text("/correction/results/publication", form={"exam_id": exam, "release_at": release.astimezone().strftime("%Y-%m-%dT%H:%M")},
                   final_path="/correction/assignments")
        for student in students.values():
            self.assertIn("Resultados ainda não publicados", student.text("/grades/results"))
            student.request(f"/grades/results/{exam}/resolution.pdf", status=409)
        clock.value = (release + timedelta(minutes=1)).timestamp()
        for student, browser in students.items():
            self.assert_result(browser, exam, delivered[student], expected[delivered[student]], colors[delivered[student]])
            browser.text(f"/grades/results/{exam}/review", form={}, final_path="/grades/results")

        print("T01: assigning the eligible reviewer for each sheet", flush=True)
        review_requests = read_db(root, "correction", "SELECT id, sheet_id FROM review_requests ORDER BY sheet_id")
        self.assertEqual(len(review_requests), 2)
        revised = {delivered[ana]: [4, 1, 4, 3], delivered[bruno]: [3, 2, 4, 2]}
        for review in review_requests:
            sheet, review_id = review["sheet_id"], review["id"]
            eligible = professor_ids - {row["professor_id"] for row in answers if row["sheet_id"] == sheet}
            self.assertEqual(len(eligible), 1)
            reviewer = eligible.pop()
            sections = admin.text("/correction/reviews").split("<section>")
            section = next(section for section in sections if f'name="review_request_id" value="{review_id}"' in section)
            self.assertEqual({int(value) for value in re.findall(r'<option value="(\d+)"', section)}, {reviewer})
            admin.text("/correction/reviews", form={"review_request_id": review_id, "reviewer_id": reviewer}, final_path="/correction/reviews")
            rows = read_db(root, "correction", "SELECT r.id, q.question_number FROM question_reviews r JOIN question_corrections q ON r.question_correction_id=q.id WHERE r.review_request_id=? ORDER BY q.question_number", (review_id,))
            professor = professors[reviewer]
            listing = professor.text("/correction/review-answers")
            self.assertEqual({int(value) for value in re.findall(r'/correction/review-answers/(\d+)/correct"', listing)}, {row["id"] for row in rows})
            student = students[next(student for student, delivered_sheet in delivered.items() if delivered_sheet == sheet)]
            for row in rows:
                question = row["question_number"]
                path = f'/correction/review-answers/{row["id"]}/correct'
                self.assertNotIn(f"Original {sheet}", professor.text(path))
                final_path = path + "/success" if question == 4 else "/correction/review-answers"
                professor.text(path, form={"grade": revised[sheet][question-1] * 20, "comment": f"Revisao {sheet} Q{question}"}, final_path=final_path)
                if question < 4:
                    self.assert_result(student, exam, sheet, expected[sheet], colors[sheet])
            self.assert_result(student, exam, sheet, revised[sheet], colors[sheet], reviewed=True)

        self.assertEqual([row["status"] for row in read_db(root, "correction", "SELECT status FROM review_requests")], ["completed", "completed"])
        for student, browser in students.items():
            sheet = delivered[student]
            self.assert_result(browser, exam, sheet, revised[sheet], colors[sheet], reviewed=True)
        original_rows = read_db(root, "correction", "SELECT sheet_id, question_number, grade FROM question_corrections")
        revised_rows = read_db(root, "grades", "SELECT sheet_id, question_number, grade, reviewed FROM question_grades")
        self.assertEqual(len(original_rows), 8)
        self.assertEqual(len(revised_rows), 8)
        for row in original_rows:
            self.assertEqual(row["grade"], expected[row["sheet_id"]][row["question_number"]-1])
        for row in revised_rows:
            self.assertEqual((row["grade"], row["reviewed"]), (revised[row["sheet_id"]][row["question_number"]-1], 1))
        print("T01: checking dashboard and persisted audit events", flush=True)
        dashboard = admin.text("/admin/dashboard")
        for metric, value in {"enrolled_count": 2, "present_count": 2, "complete_pdf_count": 2,
                              "missing_pages_pdf_count": 0, "corrected_sheet_count": 2}.items():
            self.assertRegex(dashboard, rf'data-metric="{metric}">\s*{value}\s*</td>')
        records = [json.loads(line) for line in (root / "events.log").read_text(encoding="utf-8").splitlines()]
        log_rows = read_db(root, "log", "SELECT * FROM log_events ORDER BY event_id")
        self.assertEqual(records, [{
            "event_id": str(row["event_id"]), "client": row["client"], "server": row["server"],
            "endpoint": {"method": row["method"], "path": row["path"]}, "user_id": row["user_id"],
            "resource": {"type": row["resource_type"], "id": row["resource_id"]} if row["resource_id"] else None,
        } for row in log_rows])
        for client, server, actor in (("admin", "printing", admin_id), ("exam_presence", "admin", invigilator_id),
                                      ("proxy", "user", invigilator_id), ("admin", "printing", invigilator_id),
                                      ("grades", "correction", ana), ("grades", "correction", bruno)):
            self.assertTrue(any(event["client"] == client and event["server"] == server and event["user_id"] == str(actor) for event in records), (client, server, actor))
        for professor in professor_ids:
            self.assertTrue(any(event["client"] == "correction" and event["server"] == "grades" and event["user_id"] == str(professor) for event in records))
        for row in answers:
            self.assertTrue(any(event["client"] == "correction" and event["server"] == "grades"
                                and event["endpoint"] == {"method": "PUT", "path": f'/internal/exams/{exam}/sheets/{row["sheet_id"]}/questions/{row["question_number"]}/grade'}
                                and event["user_id"] == str(row["professor_id"]) for event in records))
        self.assertNotIn(PASSWORD, json.dumps(records))
        self.assertNotIn("01000001", json.dumps(records))
        self.assertNotIn("01000002", json.dumps(records))
        print(f"T01: passed with {len(records)} audit events", flush=True)

    def assert_marker(self, page, color):
        pixel = page.get_pixmap(clip=pymupdf.Rect(215, 215, 225, 225), alpha=False).pixel(5, 5)
        self.assertTrue(all(abs(actual - expected * 255) < 40 for actual, expected in zip(pixel, color)), pixel)

    def assert_result(self, browser, exam, sheet, grades, color, *, reviewed=False):
        html = browser.text("/grades/results")
        self.assertRegex(html, rf">\s*{sum(grades)} pontos")
        self.assertEqual("Nota de revisão" in html, reviewed)
        pdf = browser.request(f"/grades/results/{exam}/resolution.pdf")
        with pymupdf.open(stream=pdf, filetype="pdf") as document:
            self.assertEqual(len(document), 4)
            for index, page in enumerate(document, start=1):
                self.assert_marker(page, color)
                label = "Classificação da revisão" if reviewed else "Classificação"
                text = " ".join(page.get_text().split())
                self.assertIn(f"{label}: {grades[index-1]} pontos", text)
                comment = "Revisao" if reviewed else "Original"
                self.assertIn(f"{comment} {sheet} Q{index}", text)


if __name__ == "__main__":
    unittest.main()
