import csv
import json
import math
import os
import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http import HTTPStatus
from http.client import HTTPException as HTTPClientError
from io import BytesIO, StringIO
from itertools import islice
from pathlib import Path
from tempfile import gettempdir
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import cv2
import numpy as np
import pymupdf
from flask import Flask, abort, g, redirect, render_template, request, send_file, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from sqlalchemy import create_engine, event, func, inspect, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import selectinload, sessionmaker, undefer
from werkzeug.utils import secure_filename

if __package__:
    from .correction_data import (
        MAX_GRADE_REVISION, Base, ExamCorrectionPdf, ProfessorAssignment, QuestionCorrection, ScannedSheet,
    )
    from .distribution import distribute_answers
else:
    from correction_data import (
        MAX_GRADE_REVISION, Base, ExamCorrectionPdf, ProfessorAssignment, QuestionCorrection, ScannedSheet,
    )
    from distribution import distribute_answers


QUESTION_NUMBERS = range(1, 5)
SCAN_PREVIEW_LIMIT = 3
PAGE_QR_PATTERN = re.compile(r"([1-9][0-9]{0,18}):([1-9][0-9]{0,18})(?::([1-4]))?")
PENDING_ANSWERS_TOKEN_SALT = "correction.pending-answers"
CORRECTED_ANSWERS_TOKEN_SALT = "correction.corrected-answers"
ANSWER_PAGE_TOKEN_SALT = "correction.answer-page"
GRADE_ANSWER_TOKEN_SALT = "correction.grade-answer"
ADMIN_TOKEN_SALT = "correction.administrator"
PROXY_TOKEN_MAX_AGE = 60
GRADE_RETRY_SECONDS = 15
PROFESSOR_TOKEN_SALTS = {
    "pending_answers": PENDING_ANSWERS_TOKEN_SALT,
    "corrected_answers": CORRECTED_ANSWERS_TOKEN_SALT,
    "answer_page": ANSWER_PAGE_TOKEN_SALT,
    "correct_answer": GRADE_ANSWER_TOKEN_SALT,
    "answer_correction_success": GRADE_ANSWER_TOKEN_SALT,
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


def apply_answer_grade(answer, grade_text, comment, limit):
    """Validate and convert the submitted percentage before saving the correction."""
    try:
        submitted = Decimal(grade_text)
    except (InvalidOperation, ValueError):
        return get_error_message("invalid_grade")
    if not submitted.is_finite() or submitted < 0 or submitted > 100:
        return get_error_message("invalid_grade")
    percentage = float(submitted)
    grade = float(submitted * limit / Decimal(100))
    if not math.isfinite(percentage) or not math.isfinite(grade):
        return get_error_message("invalid_grade")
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
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    app.extensions["correction_engine"] = engine
    app.extensions["correction_session_factory"] = Session
    pending_grade_revision = QuestionCorrection.grade_revision > QuestionCorrection.synced_grade_revision

    @app.before_request
    def authorize_proxy_request():
        if request.endpoint is None:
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
        return {
            "pdf_count": pdf_count,
            "page_count": page_count,
            "corrected_count": corrected_count,
            "pending_count": page_count - corrected_count,
            "pending_grade_count": pending_grade_count,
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
                session.execute(update(QuestionCorrection).where(
                    QuestionCorrection.id == answer.id,
                    QuestionCorrection.synced_grade_revision < answer.grade_revision,
                ).values(synced_grade_revision=answer.grade_revision))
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

        deadline = monotonic() + GRADE_RETRY_SECONDS
        for answer in pending:
            if monotonic() >= deadline:
                break
            status = sync_grade(answer)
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
        return render_template(
            "assignments.html", assignments=rows, exams=exams, selected_exam=selected_exam,
            professors=professors, workloads=workloads, unassigned_count=unassigned_count,
            professor_names={int(professor["professor_id"]): professor["name"] for professor in professors or ()},
            error=error, success=success,
        ), status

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

    @app.get("/scans/<int:scan_id>/original.pdf")
    def original_pdf(scan_id):
        with Session() as session:
            source = get_record_or_404(session, ExamCorrectionPdf, scan_id)
            contents, filename = source.pdf_file, source.filename
        return send_file(BytesIO(contents), mimetype="application/pdf",
                         download_name=filename, as_attachment=True)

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
