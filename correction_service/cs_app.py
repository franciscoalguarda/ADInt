import csv
import json
import math
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http import HTTPStatus
from http.client import HTTPException as HTTPClientError
from io import BytesIO, StringIO
from itertools import islice
from pathlib import Path
from secrets import compare_digest
from tempfile import gettempdir
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import cv2
import numpy as np
import pymupdf
from flask import Flask, abort, g, jsonify, redirect, render_template, request, send_file, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from sqlalchemy import create_engine, event, func, inspect, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import selectinload, sessionmaker, undefer
from werkzeug.utils import secure_filename

if __package__:
    from .correction_data import (
        MAX_GRADE_REVISION, Base, ExamCorrectionPdf, ExamPublication, ProfessorAssignment, QuestionCorrection,
        QuestionReview, ReviewRequest, ScannedSheet,
    )
    from .distribution import distribute_answers
else:
    from correction_data import (
        MAX_GRADE_REVISION, Base, ExamCorrectionPdf, ExamPublication, ProfessorAssignment, QuestionCorrection,
        QuestionReview, ReviewRequest, ScannedSheet,
    )
    from distribution import distribute_answers


QUESTION_NUMBERS = range(1, 5)
SCAN_PREVIEW_LIMIT = 3
PAGE_QR_PATTERN = re.compile(r"([1-9][0-9]{0,18}):([1-9][0-9]{0,18})(?::([1-4]))?")
PENDING_ANSWERS_TOKEN_SALT = "correction.pending-answers"
CORRECTED_ANSWERS_TOKEN_SALT = "correction.corrected-answers"
ANSWER_PAGE_TOKEN_SALT = "correction.answer-page"
GRADE_ANSWER_TOKEN_SALT = "correction.grade-answer"
REVIEW_ANSWERS_TOKEN_SALT = "correction.review-answers"
REVIEW_ANSWER_PAGE_TOKEN_SALT = "correction.review-answer-page"
REVIEW_GRADE_ANSWER_TOKEN_SALT = "correction.review-grade-answer"
ADMIN_TOKEN_SALT = "correction.administrator"
PROXY_TOKEN_MAX_AGE = 60
GRADE_RETRY_SECONDS = 15
PROFESSOR_TOKEN_SALTS = {
    "pending_answers": PENDING_ANSWERS_TOKEN_SALT,
    "corrected_answers": CORRECTED_ANSWERS_TOKEN_SALT,
    "answer_page": ANSWER_PAGE_TOKEN_SALT,
    "correct_answer": GRADE_ANSWER_TOKEN_SALT,
    "answer_correction_success": GRADE_ANSWER_TOKEN_SALT,
    "list_review_answers": REVIEW_ANSWERS_TOKEN_SALT,
    "review_answer_page": REVIEW_ANSWER_PAGE_TOKEN_SALT,
    "correct_review_answer": REVIEW_GRADE_ANSWER_TOKEN_SALT,
    "review_answer_success": REVIEW_GRADE_ANSWER_TOKEN_SALT,
}
SCAN_REVIEW_INSTRUCTIONS = {
    "missing_page_qr": "Volta a digitalizar a página {pdf_page} com os quatro cantos visíveis.",
    "conflicting_page_qr": "Compara a página {pdf_page} com a folha em papel e digitaliza essa folha isoladamente.",
    "invalid_page_qr": "Confirma que a página {pdf_page} pertence a um caderno impresso pelo sistema e volta a digitalizá-la.",
    "scan_course_mismatch": "Confirma a disciplina da página {pdf_page} e separa as páginas de exames diferentes.",
    "duplicate_scan_page": "Compara as páginas {first_pdf_page} e {pdf_page} do PDF e mantém apenas a página correta.",
    "missing_answer_pages": "Junta ao caderno {sheet_id} as páginas das questões em falta e volta a carregar esse caderno.",
}


class ScanPageError(ValueError):
    def __init__(self, reason, *, status=200, **details):
        super().__init__(reason)
        self.status = status
        self.details = details

    def as_issue(self):
        return {"reason": str(self), "details": self.details}


class CorrectionPdfError(ValueError):
    pass


def student_resolution_fontfile():
    candidates = []
    if windows_dir := os.environ.get("WINDIR"):
        candidates.append(Path(windows_dir) / "Fonts" / "arial.ttf")
    candidates.extend((
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
    ))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise CorrectionPdfError("unicode_font_unavailable")


def build_student_correction_pdf(answers, review_overrides=None):
    output = pymupdf.open()
    try:
        fontfile = student_resolution_fontfile()
        for answer in answers:
            review = (review_overrides or {}).get(answer.question_number)
            grade_value = review[0] if review is not None else answer.grade
            comment_value = review[1] if review is not None else answer.comment
            try:
                source = pymupdf.open(stream=answer.page_pdf_file, filetype="pdf")
            except pymupdf.FileDataError as error:
                raise CorrectionPdfError("invalid_answer_page") from error
            with source:
                if source.page_count != 1:
                    raise CorrectionPdfError("invalid_answer_page")
                original_page = source[0]
                original_width = original_page.rect.width
                page = output.new_page(
                    width=original_width + 240,
                    height=original_page.rect.height,
                )
                page.show_pdf_page(
                    pymupdf.Rect(0, 0, original_width, original_page.rect.height),
                    source,
                    0,
                )
                panel = pymupdf.Rect(
                    original_width + 12,
                    16,
                    original_width + 228,
                    page.rect.height - 16,
                )
                page.draw_rect(panel, color=(0.7, 0.75, 0.8), fill=(0.97, 0.98, 0.99))
                grade = format(grade_value, ".15g").replace(".", ",")
                comment = comment_value.strip() or "Sem comentário."
                grade_label = "Classificação da revisão" if review is not None else "Classificação"
                text = (
                    f"Questão {answer.question_number}\n"
                    f"{grade_label}: {grade} pontos\n\n"
                    f"Comentário\n{comment}"
                )
                remaining = page.insert_textbox(
                    pymupdf.Rect(
                        panel.x0 + 10, panel.y0 + 10, panel.x1 - 10, panel.y1 - 10,
                    ),
                    text,
                    fontname="ADIntUnicode",
                    fontfile=fontfile,
                    fontsize=10,
                    lineheight=1.2,
                    color=(0.1, 0.13, 0.16),
                )
                if remaining < 0:
                    raise CorrectionPdfError("comment_does_not_fit")
        return output.tobytes(deflate=True)
    finally:
        output.close()


def read_page_qr_codes(page, detector):
    pixmap = page.get_pixmap(
        matrix=pymupdf.Matrix(2, 2), colorspace=pymupdf.csGRAY, alpha=False
    )
    height, width = pixmap.height, pixmap.width
    grayscale = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(height, width)
    tile_width, tile_height = max(1, width // 2), max(1, height // 2)
    regions = [(0, 0, width, height)]
    # Overlapping tiles find repeated codes that whole-page detection can miss.
    regions.extend(
        (x, y, tile_width, tile_height)
        for y in sorted({0, (height - tile_height) // 2, height - tile_height})
        for x in sorted({0, (width - tile_width) // 2, width - tile_width})
    )
    payloads = set()
    boxes = []
    for x, y, region_width, region_height in regions:
        region = grayscale[y:y + region_height, x:x + region_width]
        _, decoded, points, _ = detector.detectAndDecodeMulti(region)
        if points is None:
            payload, points, _ = detector.detectAndDecode(region)
            decoded = (payload,)
        payloads.update(payload for payload in decoded if payload)
        if points is None:
            continue
        for qr_points in points.reshape(-1, 4, 2):
            left, right = qr_points[:, 0].min() + x, qr_points[:, 0].max() + x
            top, bottom = qr_points[:, 1].min() + y, qr_points[:, 1].max() + y
            center_x, center_y = (left + right) / 2, (top + bottom) / 2
            if any(old_left <= center_x <= old_right and old_top <= center_y <= old_bottom
                   for old_left, old_top, old_right, old_bottom in boxes):
                continue
            boxes.append((left, top, right, bottom))

    scale_x, scale_y = width / page.rect.width, height / page.rect.height
    masks = []
    for left, top, right, bottom in boxes:
        half_side = max(right - left, bottom - top) * 0.55
        center_x, center_y = (left + right) / 2, (top + bottom) / 2
        masks.append(pymupdf.Rect(
            page.rect.x0 + (center_x - half_side) / scale_x,
            page.rect.y0 + (center_y - half_side) / scale_y,
            page.rect.x0 + (center_x + half_side) / scale_x,
            page.rect.y0 + (center_y + half_side) / scale_y,
        ))
    return payloads, masks


def identify_page(payloads, pdf_page):
    if not payloads:
        raise ScanPageError("missing_page_qr", pdf_page=pdf_page)
    if len(payloads) != 1:
        raise ScanPageError("conflicting_page_qr", pdf_page=pdf_page)
    match = PAGE_QR_PATTERN.fullmatch(next(iter(payloads)))
    if match is None or max(int(match[1]), int(match[2])) > 2**63 - 1:
        raise ScanPageError("invalid_page_qr", pdf_page=pdf_page)
    return int(match[1]), int(match[2]), int(match[3]) if match[3] else None


def group_scan_pages(document):
    detector = cv2.QRCodeDetector()
    sheets = {}
    page_issues = []
    scan_course_id = None
    for page in document:
        if page.rotation:
            page.remove_rotation()
        payloads, masks = read_page_qr_codes(page, detector)
        try:
            sheet_id, course_id, question = identify_page(payloads, page.number + 1)
        except ScanPageError as error:
            page_issues.append(error.as_issue())
            continue
        if scan_course_id is None:
            scan_course_id = course_id
        elif course_id != scan_course_id:
            raise ScanPageError("scan_course_mismatch", pdf_page=page.number + 1)
        if sheet_id not in sheets:
            sheets[sheet_id] = (ScannedSheet(sheet_id=sheet_id, review_issues=[]), {})
        sheet, sheet_pages = sheets[sheet_id]
        if question in sheet_pages:
            sheet.review_issues.append({
                "reason": "duplicate_scan_page",
                "details": {
                    "sheet_id": sheet_id, "question_number": question,
                    "first_pdf_page": sheet_pages[question][0] + 1, "pdf_page": page.number + 1,
                },
            })
        else:
            sheet_pages[question] = (page.number, masks)
    return sheets, scan_course_id, page_issues


def validate_scan_sheet(admin_url, exam_id, sheet_id, qr_course_id):
    lookup = Request(
        f"{admin_url.rstrip('/')}/internal/exams/{exam_id}/sheets/{sheet_id}",
        headers={"Accept": "application/json"},
    )
    try:
        try:
            response = urlopen(lookup, timeout=6)
        except HTTPError as error:
            response = error
        with response:
            status = response.status
            payload = json.load(response) if (
                status in (200, 404, 422) and response.geturl() == lookup.full_url
            ) else None
    except (OSError, ValueError, HTTPClientError):
        status, payload = 503, None

    expected_errors = {
        "exam_not_found": 404,
        "sheet_not_found": 404,
        "sheet_exam_mismatch": 422,
        "sheet_course_mismatch": 422,
    }
    if isinstance(payload, dict):
        if status == 200 and payload.get("exam_id") == str(exam_id) and payload.get("sheet_id") == str(sheet_id):
            course_id = payload.get("course_id")
            if isinstance(course_id, str) and re.fullmatch(r"[1-9][0-9]{0,18}", course_id) and int(course_id) <= 2**63 - 1:
                if course_id != str(qr_course_id):
                    raise ScanPageError("sheet_course_mismatch", status=422, sheet_id=sheet_id)
                return
        else:
            code = payload.get("error")
            if isinstance(code, str) and expected_errors.get(code) == status:
                raise ScanPageError(code, status=status, exam_id=exam_id, sheet_id=sheet_id)
    raise ScanPageError("scan_validation_unavailable", status=503, sheet_id=sheet_id)


def anonymize_page(page, masks):
    for mask in masks:
        page.draw_rect(mask, color=None, fill=(0.5, 0.5, 0.5), overlay=True)
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), colorspace=pymupdf.csRGB, alpha=False)
    png = pixmap.tobytes("png")
    # Flatten the result so removing PDF overlays cannot recover a QR code.
    with pymupdf.open() as masked:
        output_page = masked.new_page(width=page.rect.width, height=page.rect.height)
        output_page.insert_image(output_page.rect, stream=png)
        return masked.tobytes(garbage=4, deflate=True), png


def process_pdf(contents, admin_url, exam_id):
    """Return scan findings and anonymized answers for the sheets ready for correction."""
    try:
        document = pymupdf.open(stream=contents, filetype="pdf")
    except (RuntimeError, ValueError) as error:
        raise ValueError("unreadable_pdf") from error

    answers = []
    sheet_results = []
    with document:
        if document.needs_pass:
            raise ValueError("protected_pdf")
        if not document.page_count:
            raise ValueError("empty_pdf")
        sheets, course_id, page_issues = group_scan_pages(document)
        if not sheets:
            exams = load_exam_options(admin_url)
            if exams is None:
                raise ScanPageError("exam_list_unavailable", status=503)
            if str(exam_id) not in exams:
                raise ScanPageError("exam_not_found", status=404, exam_id=exam_id)
        for sheet_id in sorted(sheets):
            validate_scan_sheet(admin_url, exam_id, sheet_id, course_id)

        for sheet_id, (sheet, sheet_pages) in sorted(sheets.items()):
            missing = [question for question in QUESTION_NUMBERS if question not in sheet_pages]
            if missing and not page_issues:
                sheet.review_issues.append({
                    "reason": "missing_answer_pages", "details": {"sheet_id": sheet_id, "questions": missing},
                })
            # An unidentified page may belong to any sheet in this scan.
            sheet.ready = not (page_issues or sheet.review_issues)
            sheet_results.append(sheet)
            if not sheet.ready:
                continue
            for question in QUESTION_NUMBERS:
                page_index, masks = sheet_pages[question]
                pdf, png = anonymize_page(document[page_index], masks)
                answers.append(QuestionCorrection(
                    sheet_id=sheet_id, question_number=question,
                    page_pdf_file=pdf, page_png_file=png,
                ))
    return answers, sheet_results, page_issues


def positive_identifier(value, reason):
    try:
        identifier = int(str(value).strip())
    except (TypeError, ValueError) as error:
        raise ValueError(reason) from error
    if not 0 < identifier <= 2**63 - 1:
        raise ValueError(reason)
    return identifier


def load_exam_options(admin_url):
    try:
        catalog_request = Request(
            f"{admin_url.rstrip('/')}/internal/exams", headers={"Accept": "application/json"},
        )
        with urlopen(catalog_request, timeout=3) as response:
            if response.status != 200:
                return None
            rows = json.load(response)
        if not isinstance(rows, list):
            return None

        exams = {}
        for row in rows:
            if not isinstance(row, dict):
                return None
            exam_id = row.get("exam_id")
            course_id = row.get("course_id")
            course_name = row.get("course_name")
            exam_date = row.get("exam_date")
            if str(positive_identifier(exam_id, "invalid_exam_id")) != exam_id or exam_id in exams:
                return None
            if str(positive_identifier(course_id, "invalid_course_id")) != course_id:
                return None
            if not isinstance(course_name, str) or not course_name.strip() or not isinstance(exam_date, str):
                return None
            starts_at = datetime.fromisoformat(exam_date)
            if starts_at.utcoffset() is None:
                return None
            exams[exam_id] = {"course_id": course_id, "label": f"{course_name} · {starts_at:%d/%m/%Y} às {starts_at:%H:%M}"}
        return exams
    except HTTPError as error:
        error.close()
        return None
    except (OSError, ValueError, HTTPClientError):
        return None


def load_question_max_grade(admin_url, exam_id, question_number):
    """Read the grading scale for the assigned exam, using the question number as its key."""
    lookup = Request(
        f"{admin_url.rstrip('/')}/internal/exams/{exam_id}", headers={"Accept": "application/json"},
    )
    try:
        with urlopen(lookup, timeout=3) as response:
            if response.status != 200 or response.geturl() != lookup.full_url:
                return None
            exam = json.load(response, parse_float=Decimal, parse_int=Decimal)
    except HTTPError as error:
        error.close()
        return None
    except (OSError, ValueError, InvalidOperation, HTTPClientError):
        return None

    if not isinstance(exam, dict) or exam.get("exam_id") != str(exam_id):
        return None
    limits = exam.get("question_max_grades")
    if not isinstance(limits, dict) or set(limits) != {str(number) for number in QUESTION_NUMBERS}:
        return None
    total = exam.get("max_grade")
    for value in (total, *limits.values()):
        if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
            return None
        if Decimal(str(float(value))) != value:
            return None
    if sum(limits.values()) != total:
        return None
    return limits[str(question_number)]


def parse_grade_values(grade_text, limit):
    try:
        submitted = Decimal(grade_text)
    except (InvalidOperation, ValueError):
        return None
    if not submitted.is_finite() or submitted < 0 or submitted > 100:
        return None
    percentage = float(submitted)
    grade = float(submitted * limit / Decimal(100))
    if not math.isfinite(percentage) or not math.isfinite(grade):
        return None
    return percentage, grade


def apply_answer_grade(answer, grade_text, comment, limit):
    """Validate and convert the submitted percentage before saving the correction."""
    parsed_grade = parse_grade_values(grade_text, limit)
    if parsed_grade is None:
        return get_error_message("invalid_grade")
    percentage, grade = parsed_grade
    previous_percentage = answer.grade_percentage
    if previous_percentage is None and answer.evaluated:
        previous_percentage = float(Decimal(str(answer.grade)) * Decimal(100) / limit)
    if percentage != previous_percentage or grade != answer.grade:
        if answer.grade_revision >= MAX_GRADE_REVISION:
            return get_error_message("grade_revision_exhausted")
        answer.grade_revision += 1
    answer.grade = grade
    answer.grade_percentage = percentage
    answer.comment = comment.strip()
    answer.evaluated = True
    return None


def service_secret(secret, url, key_name):
    if secret or urlsplit(url).hostname not in {"127.0.0.1", "localhost", "::1"}:
        return secret

    workspace = os.path.normcase(str(Path(__file__).resolve().parents[1]))
    workspace_id = sha256(workspace.encode()).hexdigest()[:24]
    secret_file = Path(gettempdir()) / f"adint-{workspace_id}" / key_name
    try:
        return secret_file.read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeError):
        return None


def correction_proxy_secret(app):
    return service_secret(app.config["CORRECTION_PROXY_SECRET"], app.config["PROXY_URL"], "correction-proxy.key")


def send_grade(app, answer):
    grades_url = app.config["GRADES_URL"]
    try:
        secret = service_secret(app.config["GRADES_CORRECTION_SECRET"], grades_url, "grades-correction.key")
        if not secret:
            return HTTPStatus.SERVICE_UNAVAILABLE
        path = f"/internal/exams/{answer.exam_id}/sheets/{answer.sheet_id}/questions/{answer.question_number}/grade"
        delivery = Request(
            f"{grades_url.rstrip('/')}{path}",
            data=json.dumps({"grade": answer.grade, "revision": str(answer.grade_revision)}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        delivery.add_unredirected_header("Authorization", f"Bearer {secret}")
        with urlopen(delivery, timeout=3) as response:
            if response.geturl() != delivery.full_url:
                return HTTPStatus.BAD_GATEWAY
            return response.status
    except HTTPError as error:
        error.close()
        return error.code
    except (OSError, ValueError, HTTPClientError):
        return HTTPStatus.SERVICE_UNAVAILABLE


def current_utc_time():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_local_release_time(value):
    try:
        local_time = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if local_time.tzinfo is None:
        local_time = local_time.astimezone()
    return local_time.astimezone(timezone.utc).replace(tzinfo=None)


def format_local_release_time(value):
    if value is None:
        return ""
    return value.replace(tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%dT%H:%M")


def send_review_grades(app, review_request_id):
    session_factory = app.extensions["correction_session_factory"]
    with session_factory() as session:
        review_request = session.get(ReviewRequest, review_request_id)
        if review_request is None or review_request.status not in ("awaiting_sync", "completed"):
            return HTTPStatus.CONFLICT
        rows = session.execute(
            select(QuestionReview, QuestionCorrection.question_number)
            .join(QuestionCorrection, QuestionReview.question_correction_id == QuestionCorrection.id)
            .where(QuestionReview.review_request_id == review_request_id)
            .order_by(QuestionCorrection.question_number)
        ).all()
        if len(rows) != 4 or any(review.grade is None for review, _ in rows):
            return HTTPStatus.CONFLICT
        exam_id = review_request.exam_id
        sheet_id = review_request.sheet_id
        grades = [
            {"question_number": question_number, "grade": review.grade}
            for review, question_number in rows
        ]

    try:
        secret = service_secret(
            app.config["GRADES_CORRECTION_SECRET"], app.config["GRADES_URL"], "grades-correction.key",
        )
        if not secret:
            return HTTPStatus.SERVICE_UNAVAILABLE
        url = (
            f"{app.config['GRADES_URL'].rstrip('/')}/internal/exams/{exam_id}/"
            f"sheets/{sheet_id}/review"
        )
        delivery = Request(
            url,
            data=json.dumps({"grades": grades}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        delivery.add_unredirected_header("Authorization", f"Bearer {secret}")
        with urlopen(delivery, timeout=3) as response:
            if response.geturl() != delivery.full_url:
                return HTTPStatus.BAD_GATEWAY
            status = response.status
    except HTTPError as error:
        error.close()
        return error.code
    except (OSError, ValueError, HTTPClientError):
        return HTTPStatus.SERVICE_UNAVAILABLE

    if status != HTTPStatus.NO_CONTENT:
        return status
    try:
        with session_factory.begin() as session:
            request_row = session.get(ReviewRequest, review_request_id)
            if request_row is not None and request_row.status == "awaiting_sync":
                request_row.status = "completed"
                request_row.completed_at = current_utc_time()
    except OperationalError:
        app.logger.warning("Could not record review delivery for request %d", review_request_id)
        return HTTPStatus.SERVICE_UNAVAILABLE
    return status


def load_professor_options(app, course_id):
    secret = correction_proxy_secret(app)
    if not secret:
        return None
    proxy_url = app.config["PROXY_URL"].rstrip("/")
    lookup = Request(
        f"{proxy_url}/internal/user/professors?course_id={course_id}", headers={"Accept": "application/json"},
    )
    lookup.add_unredirected_header("Authorization", f"Bearer {secret}")
    try:
        with urlopen(lookup, timeout=6) as response:
            if response.status != 200 or response.geturl() != lookup.full_url:
                return None
            professors = json.load(response)
    except HTTPError as error:
        error.close()
        return None
    except (OSError, ValueError, HTTPClientError):
        return None
    if not isinstance(professors, list) or any(
        not isinstance(row, dict) or row.keys() != {"professor_id", "name"} for row in professors
    ):
        return None
    return professors


def get_record_or_404(session, model, identifier):
    if not 0 < identifier <= 2**63 - 1:
        abort(404)
    record = session.get(model, identifier)
    if record is None:
        abort(404)
    return record


def begin_sqlite_write(session):
    # Keep read-before-write checks valid until commit.
    if session.bind.dialect.name == "sqlite":
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")


def get_error_message(reason, **details):
    messages = {
        "invalid_exam_id": "O identificador do exame deve ser um inteiro positivo de 64 bits.",
        "exam_not_scheduled": "Seleciona um exame agendado na lista.",
        "exam_list_unavailable": "Não foi possível carregar os exames agendados. Tenta novamente.",
        "professor_list_unavailable": "Não foi possível carregar os professores da disciplina. Tenta novamente.",
        "invalid_professor_id": "O identificador do professor deve ser um inteiro positivo de 64 bits.",
        "professor_not_eligible": "Seleciona um professor associado à disciplina do exame.",
        "invalid_question_number": "O número da questão deve ser um inteiro positivo de 64 bits.",
        "invalid_question_range": "O número da questão deve estar entre 1 e 4.",
        "assignment_changed": "A atribuição desta questão mudou. Tenta novamente.",
        "same_assignment": "Este professor já está atribuído à questão.",
        "professor_already_assigned": "Este professor já está atribuído a outra questão deste exame.",
        "assignment_locked": "Esta questão já tem respostas corrigidas. A atribuição está bloqueada.",
        "no_eligible_professors": "Ainda não há professores associados a esta disciplina.",
        "no_exam_answers": "Carrega a digitalização deste exame antes de atribuir professores.",
        "missing_pdf": "Seleciona um ficheiro PDF.",
        "invalid_pdf_extension": "Só são aceites ficheiros PDF.",
        "empty_upload": "O ficheiro PDF está vazio.",
        "unreadable_pdf": "O ficheiro carregado não é um PDF legível.",
        "protected_pdf": "Carrega um PDF sem proteção por palavra-passe.",
        "empty_pdf": "O PDF não contém páginas.",
        "missing_page_qr": "A página {pdf_page} do PDF não tem um código QR legível.",
        "conflicting_page_qr": "A página {pdf_page} do PDF tem códigos QR contraditórios.",
        "invalid_page_qr": "O código QR da página {pdf_page} do PDF tem um identificador de caderno, disciplina ou questão inválido.",
        "scan_course_mismatch": "A página {pdf_page} do PDF tem uma disciplina diferente das restantes páginas.",
        "exam_not_found": "O exame {exam_id} não está agendado.",
        "sheet_not_found": "Não foi encontrado o caderno {sheet_id} no serviço de impressão.",
        "sheet_exam_mismatch": "O caderno {sheet_id} pertence a outro exame.",
        "sheet_course_mismatch": "A disciplina do caderno {sheet_id} não coincide com a do exame selecionado.",
        "scan_validation_unavailable": "Não foi possível confirmar o caderno {sheet_id}. Tenta novamente.",
        "duplicate_scan_page": "O caderno {sheet_id} contém {label} mais do que uma vez.",
        "missing_answer_pages": "Páginas de resposta em falta no caderno {sheet_id} ({questions}).",
        "pdf_processing_failed": "Ocorreu um erro ao processar o PDF. Verifica o ficheiro e tenta novamente.",
        "invalid_grade": "A percentagem deve ser um número finito entre 0 e 100.",
        "grade_limit_unavailable": "Não foi possível confirmar a cotação desta pergunta. Tenta novamente.",
        "grade_revision_exhausted": "A nota atingiu o limite de revisões.",
        "publication_date_invalid": "Indica uma data e hora futuras válidas para a publicação.",
        "publication_locked": "A publicação já ocorreu e não pode ser alterada.",
        "publication_scan_locked": "Cancela primeiro a publicação agendada antes de carregar novas digitalizações.",
        "publication_requires_complete_grades": "Só podes agendar a publicação depois de todas as respostas estarem corrigidas e sincronizadas.",
        "publication_unidentified_pages": "Confirma a análise das páginas não identificadas antes de agendar a publicação.",
        "review_assignment_invalid": "Atribui cada questão a um professor elegível diferente do corretor original.",
        "review_already_started": "Não é possível alterar a atribuição depois de começar a revisão.",
        "review_not_available": "A revisão já não está disponível ou não pode ser pedida.",
        "review_assignment_required": "A revisão ainda não foi atribuída.",
        "review_grade_locked": "A revisão já está concluída.",
        "published_grade_locked": "As notas já foram publicadas; usa o processo de revisão.",
    }
    return messages.get(reason, "Ocorreu um erro ao concluir a operação.").format(**details)


def describe_scan_issue(issue):
    reason = issue["reason"]
    details = dict(issue["details"])
    if "questions" in details:
        details["questions"] = ", ".join(map(str, details["questions"]))
    if reason == "duplicate_scan_page":
        question = details["question_number"]
        details["label"] = "a capa" if question is None else f"a página de resposta {question}"
    return {
        "message": get_error_message(reason, **details),
        "instruction": SCAN_REVIEW_INSTRUCTIONS[reason].format(**details),
    }


def scan_issues(source):
    yield from source.review_issues
    for sheet in source.sheets:
        yield from sheet.review_issues


def scan_summary(source):
    issue_count = len(source.review_issues) + sum(len(sheet.review_issues) for sheet in source.sheets)
    return {
        "issue_count": issue_count,
        "preview": [describe_scan_issue(issue) for issue in islice(scan_issues(source), SCAN_PREVIEW_LIMIT)],
        "ready_sheets": sum(sheet.ready for sheet in source.sheets),
    }


def create_app(database_url=None):
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=0, x_prefix=1)
    database_path = Path(__file__).resolve().with_name("corrections.sqlite")
    app.config.update(
        DATABASE_URL=database_url or os.environ.get(
            "CORRECTION_DATABASE_URL", f"sqlite:///{database_path.as_posix()}"
        ),
        ADMIN_URL=os.environ.get("CORRECTION_ADMIN_URL", "http://127.0.0.1:5002"),
        PROXY_URL=os.environ.get("CORRECTION_PROXY_URL", "http://127.0.0.1:5000"),
        CORRECTION_PROXY_SECRET=os.environ.get("CORRECTION_PROXY_SECRET"),
        GRADES_URL=os.environ.get("CORRECTION_GRADES_URL", "http://127.0.0.1:5006"),
        GRADES_CORRECTION_SECRET=os.environ.get("GRADES_CORRECTION_SECRET"),
        MAX_CONTENT_LENGTH=50 * 1024 * 1024,
    )
    engine = create_engine(
        app.config["DATABASE_URL"],
        connect_args={"check_same_thread": False}
        if app.config["DATABASE_URL"].startswith("sqlite") else {},
    )
    if engine.dialect.name == "sqlite":
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        correction_columns = {
            column["name"] for column in inspect(connection).get_columns("question_corrections")
        }
        if "grade_percentage" not in correction_columns:
            connection.exec_driver_sql(
                "ALTER TABLE question_corrections ADD COLUMN grade_percentage FLOAT"
            )
        publication_columns = {
            column["name"] for column in inspect(connection).get_columns("exam_publications")
        }
        if "last_synced_at" not in publication_columns:
            connection.exec_driver_sql(
                "ALTER TABLE exam_publications ADD COLUMN last_synced_at DATETIME"
            )
        scan_columns = {
            column["name"] for column in inspect(connection).get_columns("exam_correction_pdfs")
        }
        if "unidentified_pages_confirmed" not in scan_columns:
            connection.exec_driver_sql(
                "ALTER TABLE exam_correction_pdfs ADD COLUMN unidentified_pages_confirmed BOOLEAN NOT NULL DEFAULT 0"
            )
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    app.extensions["correction_engine"] = engine
    app.extensions["correction_session_factory"] = Session
    pending_grade_revision = QuestionCorrection.grade_revision > QuestionCorrection.synced_grade_revision

    @app.before_request
    def authorize_proxy_request():
        if request.endpoint is None:
            return
        if request.endpoint in {
            "student_correction_pdf", "student_release_state", "create_student_review_request",
        }:
            secret = service_secret(
                app.config["GRADES_CORRECTION_SECRET"],
                app.config["GRADES_URL"],
                "grades-correction.key",
            )
            if not secret:
                abort(503)
            authorization = request.headers.get("Authorization", "")
            if not compare_digest(
                authorization.encode(), f"Bearer {secret}".encode(),
            ):
                abort(403)
            return
        salt = PROFESSOR_TOKEN_SALTS.get(request.endpoint)
        if salt is None:
            authenticated_proxy_id(ADMIN_TOKEN_SALT)
        else:
            g.professor_id = authenticated_proxy_id(salt)

    def get_correction_summary():
        with Session() as session:
            pdf_count = session.scalar(select(func.count()).select_from(ExamCorrectionPdf))
            page_count = session.scalar(select(func.count()).select_from(QuestionCorrection))
            corrected_count = session.scalar(
                select(func.count()).select_from(QuestionCorrection)
                .where(QuestionCorrection.evaluated.is_(True))
            )
            pending_grade_count = session.scalar(
                select(func.count()).select_from(QuestionCorrection).where(pending_grade_revision)
            )
            pending_review_count = session.scalar(
                select(func.count()).select_from(ReviewRequest)
                .where(ReviewRequest.status == "awaiting_sync")
            )
        return {
            "pdf_count": pdf_count,
            "page_count": page_count,
            "corrected_count": corrected_count,
            "pending_count": page_count - corrected_count,
            "pending_grade_count": pending_grade_count,
            "pending_review_count": pending_review_count,
            "completion_percent": round(corrected_count * 100 / page_count) if page_count else 0,
        }

    @app.get("/")
    def index():
        return render_template(
            "index.html", grade_retry_finished=request.args.get("grades_retried") == "1", **get_correction_summary(),
        )

    def sync_grade(answer):
        status = send_grade(app, answer)
        if status != HTTPStatus.NO_CONTENT:
            return status
        try:
            with Session.begin() as session:
                result = session.execute(update(QuestionCorrection).where(
                    QuestionCorrection.id == answer.id,
                    QuestionCorrection.synced_grade_revision < answer.grade_revision,
                ).values(synced_grade_revision=answer.grade_revision))
                if result.rowcount:
                    session.execute(update(ExamPublication).where(
                        ExamPublication.exam_id == answer.exam_id,
                    ).values(last_synced_at=current_utc_time()))
        except OperationalError:
            app.logger.warning("Could not record grade delivery for answer %d", answer.id)
            return HTTPStatus.SERVICE_UNAVAILABLE
        return status

    @app.post("/grades/retry")
    def retry_grades():
        with Session() as session:
            pending = session.execute(select(
                QuestionCorrection.id, QuestionCorrection.exam_id, QuestionCorrection.sheet_id,
                QuestionCorrection.question_number, QuestionCorrection.grade, QuestionCorrection.grade_revision,
            ).where(pending_grade_revision).order_by(QuestionCorrection.id)).all()
            pending_reviews = session.scalars(
                select(ReviewRequest.id)
                .where(ReviewRequest.status == "awaiting_sync")
                .order_by(ReviewRequest.id)
            ).all()

        deadline = monotonic() + GRADE_RETRY_SECONDS
        for answer in pending:
            if monotonic() >= deadline:
                break
            status = sync_grade(answer)
            if status >= 500 or status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
                break
        for review_request_id in pending_reviews:
            if monotonic() >= deadline:
                break
            status = send_review_grades(app, review_request_id)
            if status >= 500 or status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
                break
        return redirect(url_for("index", grades_retried=1), code=303)

    @app.route("/assignments", methods=["GET", "POST"])
    def assignments():
        exams = load_exam_options(app.config["ADMIN_URL"])
        if exams is None:
            return render_assignments(exams)
        error_message = None
        automatic = request.form.get("action") == "distribute"
        selected_exam = (request.form if request.method == "POST" else request.args).get("exam_id")
        if request.method == "POST":
            try:
                exam_id = positive_identifier(selected_exam, "invalid_exam_id")
                if str(exam_id) not in exams:
                    raise ValueError("exam_not_scheduled")
                selected_exam = str(exam_id)
                if not automatic:
                    professor_id = positive_identifier(request.form.get("professor_id"), "invalid_professor_id")
                    question = positive_identifier(request.form.get("question_number"), "invalid_question_number")
                    if question not in QUESTION_NUMBERS:
                        raise ValueError("invalid_question_range")
            except ValueError as error:
                error_message = get_error_message(str(error))
        elif selected_exam and selected_exam not in exams:
            error_message = get_error_message("exam_not_scheduled")

        professors = load_professor_options(app, exams[selected_exam]["course_id"]) if selected_exam in exams else []
        if request.method == "GET" or error_message or professors is None:
            return render_assignments(exams, selected_exam=selected_exam, professors=professors, error=error_message)
        if automatic:
            if not professors:
                return render_assignments(
                    exams, selected_exam=selected_exam, professors=professors,
                    error=get_error_message("no_eligible_professors"), status=422,
                )
            with Session.begin() as session:
                begin_sqlite_write(session)
                rows = session.execute(
                    correction_query(QuestionCorrection, assigned_professor)
                    .where(ExamCorrectionPdf.exam_id == exam_id)
                    .order_by(QuestionCorrection.question_number, QuestionCorrection.sheet_id, QuestionCorrection.id)
                ).all()
                reservations = session.execute(
                    select(ProfessorAssignment.professor_id, ProfessorAssignment.question_number)
                    .where(ProfessorAssignment.exam_id == exam_id)
                ).all()
                count = distribute_answers(
                    rows, [int(professor["professor_id"]) for professor in professors], reservations,
                )
            if not rows:
                return render_assignments(
                    exams, selected_exam=selected_exam, professors=professors,
                    error=get_error_message("no_exam_answers"), status=409,
                )
            return redirect(url_for("assignments_success", exam_id=exam_id, distributed=count))

        if not any(professor["professor_id"] == str(professor_id) for professor in professors):
            return render_assignments(
                exams, selected_exam=selected_exam, professors=professors,
                error=get_error_message("professor_not_eligible"), status=422,
            )

        try:
            with Session.begin() as session:
                begin_sqlite_write(session)
                assignment = session.scalar(select(ProfessorAssignment).where(
                    ProfessorAssignment.exam_id == exam_id,
                    ProfessorAssignment.question_number == question,
                ))
                if assignment is not None and assignment.professor_id == professor_id:
                    raise ValueError("same_assignment")
                corrected_answer = session.scalar(select(QuestionCorrection.id).join(
                    ExamCorrectionPdf,
                    QuestionCorrection.exam_correction_pdf_id == ExamCorrectionPdf.id,
                ).where(
                    ExamCorrectionPdf.exam_id == exam_id,
                    QuestionCorrection.question_number == question,
                    QuestionCorrection.evaluated.is_(True),
                ).limit(1))
                if corrected_answer is not None:
                    raise ValueError("assignment_locked")
                other_assignment = session.scalar(select(ProfessorAssignment.id).where(
                    ProfessorAssignment.exam_id == exam_id,
                    ProfessorAssignment.professor_id == professor_id,
                    ProfessorAssignment.question_number != question,
                ).limit(1))
                other_answer = session.scalar(correction_query(QuestionCorrection.id).where(
                    ExamCorrectionPdf.exam_id == exam_id,
                    assigned_professor == professor_id,
                    QuestionCorrection.question_number != question,
                ).limit(1))
                if other_assignment is not None or other_answer is not None:
                    raise ValueError("professor_already_assigned")
                if assignment is None:
                    session.add(ProfessorAssignment(
                        exam_id=exam_id, question_number=question, professor_id=professor_id
                    ))
                else:
                    assignment.professor_id = professor_id
        except ValueError as error:
            error_message = get_error_message(str(error))
        except IntegrityError:
            error_message = get_error_message("assignment_changed")
        else:
            return redirect(url_for("assignments_success"))
        return render_assignments(exams, selected_exam=selected_exam, professors=professors, error=error_message)

    @app.post("/results/publication")
    def schedule_results_publication():
        exams = load_exam_options(app.config["ADMIN_URL"])
        if exams is None:
            return render_assignments(exams, error=get_error_message("exam_list_unavailable"), status=503)
        try:
            exam_id = positive_identifier(request.form.get("exam_id"), "invalid_exam_id")
            if str(exam_id) not in exams:
                raise ValueError("exam_not_scheduled")
        except ValueError as error:
            return render_assignments(
                exams, error=get_error_message(str(error)), status=400,
            )

        release_value = request.form.get("release_at", "").strip()
        release_at = parse_local_release_time(release_value) if release_value else None
        if release_value and (release_at is None or release_at <= current_utc_time()):
            return render_assignments(
                exams, selected_exam=str(exam_id),
                error=get_error_message("publication_date_invalid"), status=422,
            )

        session_factory = app.extensions["correction_session_factory"]
        try:
            with session_factory.begin() as session:
                begin_sqlite_write(session)
                now = current_utc_time()
                if release_at is not None and release_at <= now:
                    raise ValueError("publication_date_invalid")
                existing = session.get(ExamPublication, exam_id)
                if existing is not None and existing.release_at <= now:
                    raise ValueError("publication_locked")
                if release_at is not None:
                    scans = session.scalars(
                        select(ExamCorrectionPdf).where(ExamCorrectionPdf.exam_id == exam_id)
                    ).all()
                    if any(scan.review_issues and not scan.unidentified_pages_confirmed for scan in scans):
                        raise ValueError("publication_unidentified_pages")
                    rows = session.execute(
                        select(
                            QuestionCorrection.sheet_id,
                            QuestionCorrection.question_number,
                            QuestionCorrection.evaluated,
                            QuestionCorrection.grade_revision,
                            QuestionCorrection.synced_grade_revision,
                        )
                        .join(
                            ExamCorrectionPdf,
                            QuestionCorrection.exam_correction_pdf_id == ExamCorrectionPdf.id,
                        )
                        .where(ExamCorrectionPdf.exam_id == exam_id)
                    ).all()
                    questions_by_sheet = defaultdict(dict)
                    for sheet_id, question_number, evaluated, revision, synced_revision in rows:
                        questions_by_sheet[sheet_id][question_number] = (
                            evaluated and revision > 0 and synced_revision >= revision
                        )
                    scanned_sheet_ids = set(session.scalars(
                        select(ScannedSheet.sheet_id)
                        .join(
                            ExamCorrectionPdf,
                            ScannedSheet.exam_correction_pdf_id == ExamCorrectionPdf.id,
                        )
                        .where(ExamCorrectionPdf.exam_id == exam_id)
                    ))
                    if not questions_by_sheet or any(
                        set(questions) != set(QUESTION_NUMBERS) or not all(questions.values())
                        for questions in questions_by_sheet.values()
                    ) or not scanned_sheet_ids.issubset(questions_by_sheet):
                        raise ValueError("publication_requires_complete_grades")
                    if existing is None:
                        session.add(ExamPublication(exam_id=exam_id, release_at=release_at))
                    else:
                        existing.release_at = release_at
                elif existing is not None:
                    session.delete(existing)
        except ValueError as error:
            return render_assignments(
                exams, selected_exam=str(exam_id), error=get_error_message(str(error)), status=422,
            )

        return redirect(url_for("assignments", exam_id=exam_id, publication_updated=1), code=303)

    def render_assignments(exams, selected_exam=None, professors=(), error=None, success=None, status=200,
                           distributed=None):
        if exams is None:
            error = get_error_message("exam_list_unavailable")
            status = 503
        elif professors is None:
            error = error or get_error_message("professor_list_unavailable")
            status = 503
        workloads = defaultdict(dict)
        unassigned_count = 0
        with Session() as session:
            rows = session.scalars(select(ProfessorAssignment).order_by(
                ProfessorAssignment.exam_id, ProfessorAssignment.question_number
            )).all()
            if selected_exam in (exams or {}):
                counts = session.execute(
                    correction_query(assigned_professor, QuestionCorrection.question_number, func.count())
                    .where(
                        ExamCorrectionPdf.exam_id == int(selected_exam),
                        assigned_professor.is_not(None) | QuestionCorrection.evaluated.is_(False),
                    )
                    .group_by(assigned_professor, QuestionCorrection.question_number)
                    .order_by(assigned_professor, QuestionCorrection.question_number)
                )
                for professor_id, question, count in counts:
                    if professor_id is None:
                        unassigned_count += count
                    else:
                        workloads[professor_id][question] = count
        if distributed:
            success = f"Respostas atribuídas: {distributed}."
        elif distributed == 0:
            if unassigned_count:
                error = error or "Faltam professores disponíveis para as questões por atribuir."
            else:
                success = "Todas as respostas já têm professor."
        publication_at = None
        if selected_exam in (exams or {}):
            with Session() as session:
                publication = session.get(ExamPublication, int(selected_exam))
                if publication is not None:
                    publication_at = format_local_release_time(publication.release_at)
        if request.args.get("publication_updated") == "1":
            success = "A data de publicação foi atualizada."
        return render_template(
            "assignments.html", assignments=rows, exams=exams, selected_exam=selected_exam,
            professors=professors, workloads=workloads, unassigned_count=unassigned_count,
            professor_names={int(professor["professor_id"]): professor["name"] for professor in professors or ()},
            error=error, success=success, publication_at=publication_at,
        ), status

    @app.route("/reviews", methods=["GET", "POST"])
    def reviews():
        exams = load_exam_options(app.config["ADMIN_URL"])
        if exams is None:
            return render_template("reviews.html", review_requests=[], error=get_error_message(
                "exam_list_unavailable",
            )), 503

        error_message = None
        if request.method == "POST":
            try:
                request_id = positive_identifier(
                    request.form.get("review_request_id"), "invalid_review_request",
                )
            except ValueError:
                request_id = None
                error_message = "O pedido de revisão indicado não é válido."
            if request_id is not None:
                with Session() as session:
                    review_request = session.get(ReviewRequest, request_id)
                    items = session.execute(
                        select(QuestionReview, QuestionCorrection, assigned_professor)
                        .join(
                            QuestionCorrection,
                            QuestionReview.question_correction_id == QuestionCorrection.id,
                        )
                        .outerjoin(ProfessorAssignment, (
                            (ProfessorAssignment.exam_id == QuestionCorrection.exam_id)
                            & (ProfessorAssignment.question_number == QuestionCorrection.question_number)
                        ))
                        .where(QuestionReview.review_request_id == request_id)
                        .order_by(QuestionCorrection.question_number)
                    ).all()
                if (
                    review_request is None
                    or review_request.status not in ("requested", "assigned")
                    or any(review.grade is not None for review, _, _ in items)
                    or len(items) != 4
                ):
                    error_message = get_error_message("review_already_started")
                else:
                    exam = exams.get(str(review_request.exam_id))
                    professors = (
                        load_professor_options(app, exam["course_id"])
                        if exam is not None else None
                    )
                    if professors is None:
                        error_message = get_error_message("professor_list_unavailable")
                    else:
                        eligible_ids = {row["professor_id"] for row in professors}
                        selected_reviewers = {}
                        for review, answer, original_professor_id in items:
                            try:
                                professor_id = positive_identifier(
                                    request.form.get(f"reviewer_{answer.question_number}"),
                                    "invalid_professor_id",
                                )
                            except ValueError:
                                error_message = get_error_message("review_assignment_invalid")
                                break
                            if (
                                str(professor_id) not in eligible_ids
                                or professor_id == original_professor_id
                            ):
                                error_message = get_error_message("review_assignment_invalid")
                                break
                            selected_reviewers[review.id] = professor_id
                        if error_message is None:
                            try:
                                with Session.begin() as session:
                                    begin_sqlite_write(session)
                                    current_request = session.get(ReviewRequest, request_id)
                                    current_items = session.execute(
                                        select(QuestionReview, QuestionCorrection, assigned_professor)
                                        .join(
                                            QuestionCorrection,
                                            QuestionReview.question_correction_id == QuestionCorrection.id,
                                        )
                                        .outerjoin(ProfessorAssignment, (
                                            (ProfessorAssignment.exam_id == QuestionCorrection.exam_id)
                                            & (ProfessorAssignment.question_number == QuestionCorrection.question_number)
                                        ))
                                        .where(QuestionReview.review_request_id == request_id)
                                    ).all()
                                    if (
                                        current_request is None
                                        or current_request.status not in ("requested", "assigned")
                                        or any(review.grade is not None for review, _, _ in current_items)
                                    ):
                                        raise ValueError("review_already_started")
                                    for review, answer, original_professor_id in current_items:
                                        professor_id = selected_reviewers.get(review.id)
                                        if professor_id is None or professor_id == original_professor_id:
                                            raise ValueError("review_assignment_invalid")
                                        review.reviewer_id = professor_id
                                    current_request.status = "assigned"
                            except ValueError as error:
                                error_message = get_error_message(str(error))
                            else:
                                return redirect(url_for("reviews", assigned=1), code=303)

        with Session() as session:
            review_requests = session.scalars(
                select(ReviewRequest).order_by(ReviewRequest.requested_at.desc())
            ).all()
            request_rows = []
            professors_by_course = {}
            for review_request in review_requests:
                exam = exams.get(str(review_request.exam_id))
                professors = []
                if exam is not None:
                    course_id = exam["course_id"]
                    if course_id not in professors_by_course:
                        professors_by_course[course_id] = load_professor_options(app, course_id)
                    professors = professors_by_course[course_id] or []
                items = session.execute(
                    select(QuestionReview, QuestionCorrection, assigned_professor)
                    .join(
                        QuestionCorrection,
                        QuestionReview.question_correction_id == QuestionCorrection.id,
                    )
                    .outerjoin(ProfessorAssignment, (
                        (ProfessorAssignment.exam_id == QuestionCorrection.exam_id)
                        & (ProfessorAssignment.question_number == QuestionCorrection.question_number)
                    ))
                    .where(QuestionReview.review_request_id == review_request.id)
                    .order_by(QuestionCorrection.question_number)
                ).all()
                request_rows.append({
                    "id": review_request.id,
                    "exam_id": review_request.exam_id,
                    "sheet_id": review_request.sheet_id,
                    "student_id": review_request.student_id,
                    "status": review_request.status,
                    "requested_at": review_request.requested_at.strftime("%d/%m/%Y %H:%M UTC"),
                    "assignable": review_request.status in ("requested", "assigned")
                    and not any(review.grade is not None for review, _, _ in items),
                    "questions": [
                        {
                            "number": answer.question_number,
                            "reviewer_id": review.reviewer_id,
                            "original_professor_id": original_professor_id,
                            "eligible_professors": [
                                professor for professor in professors
                                if professor["professor_id"] != str(original_professor_id)
                            ],
                        }
                        for review, answer, original_professor_id in items
                    ],
                })
        return render_template(
            "reviews.html",
            review_requests=request_rows,
            error=error_message,
            success="Os revisores foram atribuídos." if request.args.get("assigned") == "1" else None,
        )

    @app.get("/assignments/success")
    def assignments_success():
        exams = load_exam_options(app.config["ADMIN_URL"])
        count = request.args.get("distributed", type=int)
        selected_exam = request.args.get("exam_id")
        if count is not None and count >= 0 and selected_exam in (exams or {}):
            professors = load_professor_options(app, exams[selected_exam]["course_id"])
            return render_assignments(exams, selected_exam=selected_exam, professors=professors, distributed=count)
        return render_assignments(exams, success="Atribuição do professor guardada com sucesso.")

    def save_scan(exam_id, filename, contents):
        digest = sha256(contents).hexdigest()
        existing_scan_query = select(ExamCorrectionPdf.id).where(
            ExamCorrectionPdf.exam_id == exam_id, ExamCorrectionPdf.pdf_sha256 == digest,
        )
        with Session() as session:
            existing_scan_id = session.scalar(existing_scan_query)
        if existing_scan_id is not None:
            return existing_scan_id, True

        answers, sheets, page_issues = process_pdf(contents, app.config["ADMIN_URL"], exam_id)
        with Session.begin() as session:
            begin_sqlite_write(session)
            if session.get(ExamPublication, exam_id) is not None:
                raise ValueError("publication_scan_locked")
            existing_scan_id = session.scalar(existing_scan_query)
            if existing_scan_id is not None:
                return existing_scan_id, True

            sheet_ids = {answer.sheet_id for answer in answers}
            existing_answers = {
                (sheet_id, question_number)
                for sheet_id, question_number in session.execute(
                    select(QuestionCorrection.sheet_id, QuestionCorrection.question_number).where(
                        QuestionCorrection.exam_id == exam_id, QuestionCorrection.sheet_id.in_(sheet_ids),
                    )
                )
            }
            new_answers = [
                answer for answer in answers
                if (answer.sheet_id, answer.question_number) not in existing_answers
            ]
            source = ExamCorrectionPdf(
                exam_id=exam_id, filename=secure_filename(filename) or "scan.pdf",
                pdf_file=contents, pdf_sha256=digest, corrections=new_answers,
                sheets=sheets, review_issues=page_issues,
                needs_review=bool(page_issues or any(not sheet.ready for sheet in sheets)),
            )
            session.add(source)
        return source.id, False

    @app.route("/scans/upload", methods=["GET", "POST"])
    def upload_scan():
        error_message = None
        review = None
        status = 200
        if request.method == "POST":
            try:
                exam_id = positive_identifier(request.form.get("exam_id"), "invalid_exam_id")
                with Session() as session:
                    if session.get(ExamPublication, exam_id) is not None:
                        raise ValueError("publication_scan_locked")
                upload = request.files.get("file")
                if upload is None or not upload.filename:
                    raise ValueError("missing_pdf")
                if not upload.filename.lower().endswith(".pdf"):
                    raise ValueError("invalid_pdf_extension")
                contents = upload.read()
                if not contents:
                    raise ValueError("empty_upload")
                scan_id, repeated = save_scan(exam_id, upload.filename, contents)
            except ScanPageError as error:
                reason = str(error)
                if reason in SCAN_REVIEW_INSTRUCTIONS:
                    review = describe_scan_issue(error.as_issue())
                else:
                    error_message = get_error_message(reason, **error.details)
                status = error.status
            except ValueError as error:
                error_message = get_error_message(str(error))
            except RuntimeError:
                error_message = get_error_message("pdf_processing_failed")
            else:
                return redirect(url_for("scans_success", scan_id=scan_id, repeated=1 if repeated else None))
        return render_template("uploadScan.html", error=error_message, review=review), status

    assigned_professor = func.coalesce(QuestionCorrection.professor_id, ProfessorAssignment.professor_id)

    def correction_query(*columns):
        return select(*columns).select_from(QuestionCorrection).join(
            ExamCorrectionPdf, QuestionCorrection.exam_correction_pdf_id == ExamCorrectionPdf.id
        ).outerjoin(ProfessorAssignment, (
            (ProfessorAssignment.exam_id == ExamCorrectionPdf.exam_id)
            & (ProfessorAssignment.question_number == QuestionCorrection.question_number)
        ))

    def correction_rows(evaluated=None, professor_id=None):
        query = correction_query(QuestionCorrection, ExamCorrectionPdf, assigned_professor).order_by(
            ExamCorrectionPdf.id,
            QuestionCorrection.sheet_id,
            QuestionCorrection.question_number,
        )
        if evaluated is not None:
            query = query.where(QuestionCorrection.evaluated.is_(evaluated))
        if professor_id is not None:
            query = query.where(assigned_professor == professor_id)
        with Session() as session:
            return session.execute(query).all()

    def authenticated_proxy_id(salt):
        secret = correction_proxy_secret(app)
        if not secret:
            abort(503)
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            abort(403)

        signer = URLSafeTimedSerializer(secret, salt=salt)
        try:
            signed_id = signer.loads(token, max_age=PROXY_TOKEN_MAX_AGE)
            return positive_identifier(signed_id, "invalid_proxy_user_id")
        except (BadData, ValueError):
            abort(403)

    @app.get("/answers")
    def pending_answers():
        return render_professor_answers(False)

    @app.get("/answers/corrected")
    def corrected_answers():
        return render_professor_answers(True)

    def render_professor_answers(corrected):
        return render_template(
            "answers.html", rows=correction_rows(corrected, professor_id=g.professor_id), corrected=corrected,
            professor_portal=True,
        )

    @app.get("/scans")
    def scans():
        return render_scans()

    @app.post("/scans/<int:scan_id>/confirm-review")
    def confirm_scan_review(scan_id):
        with Session.begin() as session:
            begin_sqlite_write(session)
            source = get_record_or_404(session, ExamCorrectionPdf, scan_id)
            if not source.review_issues:
                abort(409)
            source.unidentified_pages_confirmed = True
        return redirect(url_for("scans", review_confirmed=1), code=303)

    def render_scans(scan_id=None, repeated=False):
        with Session() as session:
            sources = session.scalars(
                select(ExamCorrectionPdf).options(selectinload(ExamCorrectionPdf.sheets)).order_by(ExamCorrectionPdf.id)
            ).all()
            confirmed_scan = None
            ready_count = 0
            reused_count = 0
            if scan_id is not None:
                confirmed_scan = get_record_or_404(session, ExamCorrectionPdf, scan_id)
                ready_count = session.scalar(select(func.count()).select_from(QuestionCorrection).where(
                    QuestionCorrection.exam_correction_pdf_id == confirmed_scan.id
                ))
                reused_count = len(QUESTION_NUMBERS) * sum(sheet.ready for sheet in confirmed_scan.sheets) - ready_count
        return render_template(
            "scans.html", sources=sources, rows=correction_rows(), confirmed_scan=confirmed_scan,
            ready_count=ready_count, reused_count=reused_count, repeated=repeated, scan_summary=scan_summary,
            success="Análise das páginas não identificadas confirmada."
            if request.args.get("review_confirmed") == "1" else None,
        )

    @app.get("/scans/success")
    def scans_success():
        scan_id = request.args.get("scan_id", type=int)
        if scan_id is None:
            abort(404)
        return render_scans(scan_id, repeated=request.args.get("repeated") == "1")

    @app.route("/answers/<int:answer_id>/correct", methods=["GET", "POST"])
    def correct_answer(answer_id):
        return handle_answer_correction(answer_id)

    @app.get("/answers/<int:answer_id>/correct/success")
    def answer_correction_success(answer_id):
        return handle_answer_correction(answer_id, saved=True)

    def handle_answer_correction(answer_id, *, saved=False):
        if not 0 < answer_id <= 2**63 - 1:
            abort(404)

        query = correction_query(QuestionCorrection, ExamCorrectionPdf, assigned_professor).where(
            QuestionCorrection.id == answer_id, assigned_professor == g.professor_id,
        )
        with Session() as session:
            row = session.execute(query).one_or_none()
        if row is None:
            abort(404)
        answer, source, owner_id = row
        if saved and not answer.evaluated:
            abort(404)

        # Never hold the SQLite write lock while waiting for the Admin Service.
        limit = load_question_max_grade(app.config["ADMIN_URL"], answer.exam_id, answer.question_number)
        grade_percentage = None
        if answer.evaluated and limit is not None:
            if answer.grade_percentage is not None:
                grade_percentage = format(answer.grade_percentage, ".15g")
            else:
                grade_percentage = format(
                    Decimal(str(answer.grade)) * Decimal(100) / limit, ".15g",
                )
        error_message = None
        if limit is None:
            error_message = get_error_message("grade_limit_unavailable")
        elif request.method == "POST":
            with Session() as session:
                publication = session.get(ExamPublication, answer.exam_id)
            if publication is not None and publication.release_at <= current_utc_time():
                error_message = get_error_message("published_grade_locked")
        if request.method == "POST" and error_message is None:
            with Session.begin() as session:
                begin_sqlite_write(session)
                # The assignment may have changed during the lookup.
                row = session.execute(query.where(
                    QuestionCorrection.exam_id == answer.exam_id,
                    QuestionCorrection.question_number == answer.question_number,
                )).one_or_none()
                if row is None:
                    abort(404)
                answer, source, owner_id = row
                publication = session.get(ExamPublication, answer.exam_id)
                if publication is not None and publication.release_at <= current_utc_time():
                    error_message = get_error_message("published_grade_locked")
                else:
                    error_message = apply_answer_grade(
                        answer, request.form.get("grade", ""), request.form.get("comment", ""), limit,
                    )

        if request.method == "POST" and error_message is None:
            if answer.grade_revision > answer.synced_grade_revision:
                sync_grade(answer)
            return redirect(url_for("answer_correction_success", answer_id=answer_id), code=303)
        return render_template(
            "correctAnswer.html", answer=answer, source=source,
            maximum=format(limit.normalize(), "f") if limit is not None else None,
            grade_percentage=grade_percentage,
            owner_id=owner_id, error=error_message, professor_portal=True,
            success="Correção guardada com sucesso." if saved else None,
        ), 503 if limit is None else 200

    def review_record_query(review_id):
        return select(
            QuestionReview, ReviewRequest, QuestionCorrection, ExamCorrectionPdf,
        ).join(
            ReviewRequest, QuestionReview.review_request_id == ReviewRequest.id,
        ).join(
            QuestionCorrection, QuestionReview.question_correction_id == QuestionCorrection.id,
        ).join(
            ExamCorrectionPdf, QuestionCorrection.exam_correction_pdf_id == ExamCorrectionPdf.id,
        ).where(QuestionReview.id == review_id)

    @app.get("/review-answers")
    def list_review_answers():
        with Session() as session:
            rows = session.execute(
                select(QuestionReview, ReviewRequest, QuestionCorrection)
                .join(ReviewRequest, QuestionReview.review_request_id == ReviewRequest.id)
                .join(QuestionCorrection, QuestionReview.question_correction_id == QuestionCorrection.id)
                .where(
                    QuestionReview.reviewer_id == g.professor_id,
                    ReviewRequest.status.in_(("assigned", "in_progress", "awaiting_sync")),
                )
                .order_by(ReviewRequest.requested_at, ReviewRequest.exam_id, ReviewRequest.sheet_id,
                          QuestionCorrection.question_number)
            ).all()
        return render_template(
            "reviewAnswers.html",
            rows=rows,
            saved=request.args.get("saved") == "1",
            professor_portal=True,
        )

    @app.route("/review-answers/<int:review_id>/correct", methods=["GET", "POST"])
    def correct_review_answer(review_id):
        return handle_review_correction(review_id)

    @app.get("/review-answers/<int:review_id>/correct/success")
    def review_answer_success(review_id):
        return handle_review_correction(review_id, saved=True)

    def handle_review_correction(review_id, *, saved=False):
        if not 0 < review_id <= 2**63 - 1:
            abort(404)
        with Session() as session:
            row = session.execute(review_record_query(review_id)).one_or_none()
        if row is None:
            abort(404)
        review, review_request, answer, source = row
        if review.reviewer_id != g.professor_id:
            abort(404)
        if saved and (
            review_request.status != "completed"
            or review.grade is None
        ):
            abort(404)

        limit = load_question_max_grade(app.config["ADMIN_URL"], answer.exam_id, answer.question_number)
        error_message = None
        if limit is None:
            error_message = get_error_message("grade_limit_unavailable")
        elif request.method == "POST":
            with Session.begin() as session:
                begin_sqlite_write(session)
                current = session.execute(review_record_query(review_id)).one_or_none()
                if current is None:
                    abort(404)
                review, review_request, answer, source = current
                if (
                    review.reviewer_id != g.professor_id
                    or review_request.status not in ("assigned", "in_progress")
                ):
                    error_message = get_error_message("review_grade_locked")
                else:
                    parsed_grade = parse_grade_values(request.form.get("grade", ""), limit)
                    if parsed_grade is None:
                        error_message = get_error_message("invalid_grade")
                    else:
                        percentage, grade = parsed_grade
                        review.grade = grade
                        review.grade_percentage = percentage
                        review.comment = request.form.get("comment", "").strip()
                        review_request.status = "in_progress"
                        review_rows = session.scalars(
                            select(QuestionReview).where(
                                QuestionReview.review_request_id == review_request.id,
                            )
                        ).all()
                        if len(review_rows) == 4 and all(item.grade is not None for item in review_rows):
                            review_request.status = "awaiting_sync"

        if request.method == "POST" and error_message is None:
            if review_request.status == "awaiting_sync":
                sync_status = send_review_grades(app, review_request.id)
                if sync_status != HTTPStatus.NO_CONTENT:
                    app.logger.warning(
                        "Could not synchronize review request %d (HTTP %d)",
                        review_request.id, sync_status,
                    )
                    error_message = "A revisão foi guardada, mas a atualização final está pendente. O administrador pode tentar novamente."
                else:
                    return redirect(
                        url_for("review_answer_success", review_id=review_id), code=303,
                    )
            else:
                return redirect(url_for("list_review_answers", saved=1), code=303)

        grade_percentage = (
            format(review.grade_percentage, ".15g") if review.grade_percentage is not None else ""
        )
        locked = review_request.status in ("awaiting_sync", "completed")
        return render_template(
            "reviewAnswer.html",
            review=review,
            review_request=review_request,
            answer=answer,
            source=source,
            maximum=format(limit.normalize(), "f") if limit is not None else None,
            grade_percentage=grade_percentage,
            error=error_message,
            success="Revisão concluída e publicada." if saved else None,
            locked=locked,
            professor_portal=True,
        ), 503 if limit is None else 200

    @app.get("/answers/<int:answer_id>/page.<any(pdf,png):extension>")
    def answer_page(answer_id, extension):
        if not 0 < answer_id <= 2**63 - 1:
            abort(404)
        page_file = QuestionCorrection.page_pdf_file if extension == "pdf" else QuestionCorrection.page_png_file
        with Session() as session:
            query = correction_query(QuestionCorrection).options(undefer(page_file)).where(
                QuestionCorrection.id == answer_id, assigned_professor == g.professor_id,
            )
            answer = session.scalar(query)
            if answer is None:
                abort(404)
            contents = getattr(answer, page_file.key)
        return send_file(BytesIO(contents), mimetype="application/pdf" if extension == "pdf" else "image/png",
                         download_name=f"answer-{answer_id}.{extension}")

    @app.get("/review-answers/<int:review_id>/page.<any(pdf,png):extension>")
    def review_answer_page(review_id, extension):
            if not 0 < review_id <= 2**63 - 1:
                abort(404)
            page_file = QuestionCorrection.page_pdf_file if extension == "pdf" else QuestionCorrection.page_png_file
            with Session() as session:
                query = select(QuestionCorrection).join(
                    QuestionReview, QuestionReview.question_correction_id == QuestionCorrection.id,
                ).options(undefer(page_file)).where(
                    QuestionReview.id == review_id,
                    QuestionReview.reviewer_id == g.professor_id,
                )
                answer = session.scalar(query)
                if answer is None:
                    abort(404)
                contents = getattr(answer, page_file.key)
            return send_file(
                BytesIO(contents),
                mimetype="application/pdf" if extension == "pdf" else "image/png",
                download_name=f"review-answer-{review_id}.{extension}",
            )

    @app.get("/scans/<int:scan_id>/original.pdf")
    def original_pdf(scan_id):
        with Session() as session:
            source = get_record_or_404(session, ExamCorrectionPdf, scan_id)
            contents, filename = source.pdf_file, source.filename
        return send_file(BytesIO(contents), mimetype="application/pdf",
                         download_name=filename, as_attachment=True)

    def review_answers_ready(session, exam_id, sheet_id):
        rows = session.execute(
            correction_query(QuestionCorrection, assigned_professor)
            .where(
                QuestionCorrection.exam_id == exam_id,
                QuestionCorrection.sheet_id == sheet_id,
            )
            .order_by(QuestionCorrection.question_number)
        ).all()
        return (
            [answer.question_number for answer, _ in rows] == [1, 2, 3, 4]
            and all(
                owner_id is not None
                and answer.evaluated
                and answer.grade is not None
                and answer.synced_grade_revision >= answer.grade_revision
                for answer, owner_id in rows
            )
        )

    def effective_publication_time(session, publication, now):
        if publication is None:
            return None
        pending = select(QuestionCorrection.id).where(
            QuestionCorrection.exam_id == ExamPublication.exam_id,
            pending_grade_revision,
        ).exists()
        row = session.execute(select(
            ExamPublication.release_at, ExamPublication.last_synced_at,
        ).where(
            ExamPublication.exam_id == publication.exam_id,
            ExamPublication.release_at <= now,
            ~pending,
        )).one_or_none()
        if row is None:
            return None
        published_at = max(row.release_at, row.last_synced_at or row.release_at)
        return published_at if published_at <= now else None

    @app.get("/internal/exams/<int:exam_id>/release-state")
    def student_release_state(exam_id):
        if not 0 < exam_id <= 2**63 - 1 or set(request.args) - {"sheet_id"}:
            return jsonify(error="invalid_request"), 400
        sheet_id = None
        if "sheet_id" in request.args:
            try:
                sheet_id = positive_identifier(request.args["sheet_id"], "invalid_sheet_id")
            except ValueError:
                return jsonify(error="invalid_request"), 400

        now = current_utc_time()
        with Session() as session:
            publication = session.get(ExamPublication, exam_id)
            published_at = effective_publication_time(session, publication, now)
            review_request = None
            review_ready = False
            if sheet_id is not None:
                review_request = session.scalar(select(ReviewRequest).where(
                    ReviewRequest.exam_id == exam_id,
                    ReviewRequest.sheet_id == sheet_id,
                ))
                review_ready = review_answers_ready(session, exam_id, sheet_id)

        release_at = published_at or (publication.release_at if publication is not None else None)
        deadline = published_at + timedelta(days=7) if published_at is not None else None
        published = published_at is not None
        return jsonify(
            published=published,
            release_at=release_at.isoformat() + "Z" if release_at is not None else None,
            review_deadline=deadline.isoformat() + "Z" if deadline is not None else None,
            review_open=bool(published and deadline is not None and now <= deadline),
            review_available=bool(
                published and deadline is not None and now <= deadline
                and review_ready and review_request is None
            ),
            review_status=review_request.status if review_request is not None else None,
            reviewed=bool(review_request is not None and review_request.status == "completed"),
        )

    @app.post("/internal/exams/<int:exam_id>/sheets/<int:sheet_id>/review-request")
    def create_student_review_request(exam_id, sheet_id):
        if not all(0 < identifier <= 2**63 - 1 for identifier in (exam_id, sheet_id)):
            return jsonify(error="invalid_request"), 400
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or payload.keys() != {"student_id"}:
            return jsonify(error="invalid_request"), 400
        try:
            student_id = positive_identifier(payload["student_id"], "invalid_student_id")
        except ValueError:
            return jsonify(error="invalid_request"), 400

        session_factory = app.extensions["correction_session_factory"]
        now = current_utc_time()
        try:
            with session_factory.begin() as session:
                begin_sqlite_write(session)
                publication = session.get(ExamPublication, exam_id)
                published_at = effective_publication_time(session, publication, now)
                if (
                    published_at is None
                    or now > published_at + timedelta(days=7)
                    or not review_answers_ready(session, exam_id, sheet_id)
                ):
                    return jsonify(error="review_not_available"), 409
                if session.scalar(select(ReviewRequest.id).where(
                    ReviewRequest.exam_id == exam_id,
                    ReviewRequest.sheet_id == sheet_id,
                )) is not None:
                    return jsonify(error="review_already_requested"), 409

                review_request = ReviewRequest(
                    exam_id=exam_id,
                    sheet_id=sheet_id,
                    student_id=student_id,
                    status="requested",
                    requested_at=now,
                )
                session.add(review_request)
                session.flush()
                answers = session.scalars(
                    select(QuestionCorrection).where(
                        QuestionCorrection.exam_id == exam_id,
                        QuestionCorrection.sheet_id == sheet_id,
                    ).order_by(QuestionCorrection.question_number)
                ).all()
                session.add_all(
                    QuestionReview(
                        review_request_id=review_request.id,
                        question_correction_id=answer.id,
                    )
                    for answer in answers
                )
                review_request_id = review_request.id
        except IntegrityError:
            return jsonify(error="review_already_requested"), 409

        return jsonify(review_request_id=str(review_request_id), status="requested"), 201

    @app.get(
        "/internal/exams/<int(signed=True):exam_id>/sheets/"
        "<int(signed=True):sheet_id>/correction.pdf"
    )
    def student_correction_pdf(exam_id, sheet_id):
        if not 0 < exam_id <= 2**63 - 1 or not 0 < sheet_id <= 2**63 - 1:
            abort(400)
        with Session() as session:
            answers = session.scalars(
                select(QuestionCorrection)
                .options(undefer(QuestionCorrection.page_pdf_file))
                .where(
                    QuestionCorrection.exam_id == exam_id,
                    QuestionCorrection.sheet_id == sheet_id,
                )
                .order_by(QuestionCorrection.question_number)
            ).all()
            review_request = session.scalar(select(ReviewRequest).where(
                ReviewRequest.exam_id == exam_id,
                ReviewRequest.sheet_id == sheet_id,
            ))
            review_overrides = {}
            if review_request is not None and review_request.status == "completed":
                review_rows = session.execute(
                    select(QuestionCorrection.question_number, QuestionReview.grade, QuestionReview.comment)
                    .join(
                        QuestionReview,
                        QuestionReview.question_correction_id == QuestionCorrection.id,
                    )
                    .where(QuestionReview.review_request_id == review_request.id)
                ).all()
                review_overrides = {
                    question_number: (grade, comment)
                    for question_number, grade, comment in review_rows
                }
        if [answer.question_number for answer in answers] != [1, 2, 3, 4]:
            abort(404)
        if any(
            not answer.evaluated
            or answer.grade is None
            or answer.synced_grade_revision < answer.grade_revision
            for answer in answers
        ):
            abort(409)
        try:
            contents = build_student_correction_pdf(answers, review_overrides)
        except CorrectionPdfError as error:
            app.logger.warning(
                "Could not build the student resolution for exam %d, sheet %d: %s",
                exam_id, sheet_id, error,
            )
            abort(422 if str(error) == "comment_does_not_fit" else 503)
        response = send_file(
            BytesIO(contents),
            mimetype="application/pdf",
            download_name=f"resolucao-{exam_id}-{sheet_id}.pdf",
            as_attachment=False,
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/scans/<int:scan_id>/validation.csv")
    def scan_validation_csv(scan_id):
        report = StringIO(newline="")
        writer = csv.writer(report)
        writer.writerow(("caderno", "estado", "pagina_pdf", "problema", "instrucao"))
        with Session() as session:
            source = get_record_or_404(session, ExamCorrectionPdf, scan_id)
            for issue in scan_issues(source):
                details = issue["details"]
                review = describe_scan_issue(issue)
                writer.writerow((details.get("sheet_id"), "A rever", details.get("pdf_page"),
                                 review["message"], review["instruction"]))
            # A page without an identifiable QR can hold otherwise complete sheets.
            for sheet in source.sheets:
                if not sheet.review_issues:
                    writer.writerow((sheet.sheet_id, "Validado" if sheet.ready else "A rever", "", "", ""))
        return send_file(BytesIO(report.getvalue().encode("utf-8-sig")), mimetype="text/csv",
                         download_name=f"validacao-digitalizacao-{scan_id}.csv", as_attachment=True)

    @app.errorhandler(HTTPException)
    def http_error(error):
        response = error.get_response()
        messages = {
            403: "É necessária uma autorização válida do Proxy.",
            404: "A página ou o registo pedido não foi encontrado.",
            405: "Método de pedido não permitido.",
            413: "O ficheiro excede o limite de 50 MB.",
            503: "Falta configurar a ligação autenticada ao Proxy.",
        }
        response.set_data(render_template(
            "error.html", message=messages.get(error.code, "Ocorreu um erro ao processar o pedido."),
        ))
        return response

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5004, debug=True)
