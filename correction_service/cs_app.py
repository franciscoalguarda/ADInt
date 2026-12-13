import json
import math
import os
import re
from collections import defaultdict
from datetime import datetime
from hashlib import sha256
from http.client import HTTPException as HTTPClientError
from io import BytesIO
from pathlib import Path
from tempfile import gettempdir
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import cv2
import numpy as np
import pymupdf
from flask import Flask, abort, redirect, render_template, request, send_file, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker, undefer
from werkzeug.utils import secure_filename

if __package__:
    from .correction_data import Base, ExamCorrectionPdf, ProfessorAssignment, QuestionCorrection
    from .distribution import distribute_answers
else:
    from correction_data import Base, ExamCorrectionPdf, ProfessorAssignment, QuestionCorrection
    from distribution import distribute_answers


QUESTION_NUMBERS = range(1, 5)
PAGE_QR_PATTERN = re.compile(r"([1-9][0-9]{0,18}):([1-9][0-9]{0,18})(?::([1-4]))?")
PENDING_ANSWERS_TOKEN_SALT = "correction.pending-answers"
CORRECTED_ANSWERS_TOKEN_SALT = "correction.corrected-answers"
ANSWER_PAGE_TOKEN_SALT = "correction.answer-page"
GRADE_ANSWER_TOKEN_SALT = "correction.grade-answer"
PROFESSOR_TOKEN_MAX_AGE = 60


class ScanPageError(ValueError):
    def __init__(self, reason, **details):
        super().__init__(reason)
        self.details = details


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
    scan_course_id = None
    for page in document:
        if page.rotation:
            page.remove_rotation()
        payloads, masks = read_page_qr_codes(page, detector)
        sheet_id, course_id, question = identify_page(payloads, page.number + 1)
        if scan_course_id is None:
            scan_course_id = course_id
        elif course_id != scan_course_id:
            raise ScanPageError("scan_course_mismatch", pdf_page=page.number + 1)
        sheet_pages = sheets.setdefault(sheet_id, {})
        if question in sheet_pages:
            label = "a capa" if question is None else f"a página de resposta {question}"
            raise ScanPageError("duplicate_scan_page", sheet_id=sheet_id, label=label)
        sheet_pages[question] = (page.number, masks)

    for sheet_id, sheet_pages in sorted(sheets.items()):
        missing = [str(question) for question in QUESTION_NUMBERS if question not in sheet_pages]
        if missing:
            raise ScanPageError("missing_answer_pages", sheet_id=sheet_id, questions=", ".join(missing))
    return sheets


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


def process_pdf(contents):
    """Validate the page QR codes and return the anonymized answers in question order."""
    try:
        document = pymupdf.open(stream=contents, filetype="pdf")
    except (RuntimeError, ValueError) as error:
        raise ValueError("unreadable_pdf") from error

    answers = []
    with document:
        if document.needs_pass:
            raise ValueError("protected_pdf")
        if not document.page_count:
            raise ValueError("empty_pdf")
        sheets = group_scan_pages(document)
        for sheet_id, sheet_pages in sorted(sheets.items()):
            for question in QUESTION_NUMBERS:
                page_index, masks = sheet_pages[question]
                pdf, png = anonymize_page(document[page_index], masks)
                answers.append(QuestionCorrection(
                    sheet_id=sheet_id, question_number=question,
                    page_pdf_file=pdf, page_png_file=png,
                ))
    return answers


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


def correction_proxy_secret(app):
    secret = app.config["CORRECTION_PROXY_SECRET"]
    if secret or urlsplit(app.config["PROXY_URL"]).hostname not in {"127.0.0.1", "localhost", "::1"}:
        return secret

    workspace = os.path.normcase(str(Path(__file__).resolve().parents[1]))
    workspace_id = sha256(workspace.encode()).hexdigest()[:24]
    secret_file = Path(gettempdir()) / f"adint-{workspace_id}" / "correction-proxy.key"
    try:
        return secret_file.read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeError):
        return None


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
    # Serialize assignment changes and grading so their checks remain valid until commit.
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
        "missing_assignment": "Atribui um professor a esta questão antes de corrigir a resposta.",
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
        "duplicate_scan_page": "O caderno {sheet_id} contém {label} mais do que uma vez.",
        "missing_answer_pages": "Páginas de resposta em falta no caderno {sheet_id} ({questions}).",
        "pdf_processing_failed": "Ocorreu um erro ao processar o PDF. Verifica o ficheiro e tenta novamente.",
        "invalid_grade": "A nota deve ser um número finito maior ou igual a zero.",
    }
    return messages.get(reason, "Ocorreu um erro ao concluir a operação.").format(**details)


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
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    app.extensions["correction_engine"] = engine
    app.extensions["correction_session_factory"] = Session

    def get_correction_summary():
        with Session() as session:
            pdf_count = session.scalar(select(func.count()).select_from(ExamCorrectionPdf))
            page_count = session.scalar(select(func.count()).select_from(QuestionCorrection))
            corrected_count = session.scalar(
                select(func.count()).select_from(QuestionCorrection)
                .where(QuestionCorrection.evaluated.is_(True))
            )
        return {
            "pdf_count": pdf_count,
            "page_count": page_count,
            "corrected_count": corrected_count,
            "pending_count": page_count - corrected_count,
            "completion_percent": round(corrected_count * 100 / page_count) if page_count else 0,
        }

    @app.get("/")
    def index():
        return render_template("index.html", **get_correction_summary())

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

    @app.route("/scans/upload", methods=["GET", "POST"])
    def upload_scan():
        error_message = None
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
                answers = process_pdf(contents)
                # Store the complete batch only after every page has been processed.
                with Session.begin() as session:
                    source = ExamCorrectionPdf(
                        exam_id=exam_id, filename=secure_filename(upload.filename) or "scan.pdf",
                        pdf_file=contents, corrections=answers,
                    )
                    session.add(source)
            except ScanPageError as error:
                error_message = get_error_message(str(error), **error.details)
            except ValueError as error:
                error_message = get_error_message(str(error))
            except RuntimeError:
                error_message = get_error_message("pdf_processing_failed")
            else:
                return redirect(url_for("scans_success", count=len(answers)))
        return render_template("uploadScan.html", error=error_message)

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

    @app.get("/answers")
    def pending_answers():
        return render_template("answers.html", rows=correction_rows(False), corrected=False)

    def authenticated_professor_id(salt):
        secret = correction_proxy_secret(app)
        if not secret:
            abort(503)
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            abort(403)

        signer = URLSafeTimedSerializer(secret, salt=salt)
        try:
            signed_id = signer.loads(token, max_age=PROFESSOR_TOKEN_MAX_AGE)
            return positive_identifier(signed_id, "invalid_professor_id")
        except (BadData, ValueError):
            abort(403)

    @app.get("/internal/professors/answers")
    def professor_pending_answers():
        return render_professor_answers(False, PENDING_ANSWERS_TOKEN_SALT)

    @app.get("/internal/professors/answers/corrected")
    def professor_corrected_answers():
        return render_professor_answers(True, CORRECTED_ANSWERS_TOKEN_SALT)

    def render_professor_answers(corrected, salt):
        professor_id = authenticated_professor_id(salt)
        return render_template(
            "answers.html", rows=correction_rows(corrected, professor_id=professor_id), corrected=corrected,
            professor_portal=True,
        )

    @app.get("/answers/corrected")
    def corrected_answers():
        return render_template("answers.html", rows=correction_rows(True), corrected=True)

    @app.get("/answers/corrected/success")
    def corrected_answers_success():
        return render_template(
            "answers.html", rows=correction_rows(True), corrected=True,
            success="Correção guardada com sucesso.",
        )

    @app.get("/scans")
    def scans():
        return render_scans()

    def render_scans(success=None):
        with Session() as session:
            sources = session.scalars(select(ExamCorrectionPdf).order_by(ExamCorrectionPdf.id)).all()
        return render_template("scans.html", sources=sources, rows=correction_rows(), success=success)

    @app.get("/scans/success")
    def scans_success():
        count = request.args.get("count", type=int)
        success = "PDF carregado com sucesso."
        if count == 1:
            success = "PDF carregado com sucesso. 1 página pronta para correção."
        elif count is not None and count > 1:
            success = f"PDF carregado com sucesso. {count} páginas prontas para correção."
        return render_scans(success=success)

    @app.route("/answers/<int:answer_id>/correct", methods=["GET", "POST"])
    def correct_answer(answer_id):
        return handle_answer_correction(answer_id)

    @app.route("/internal/professors/answers/<int:answer_id>/correct", methods=["GET", "POST"])
    def professor_correct_answer(answer_id):
        professor_id = authenticated_professor_id(GRADE_ANSWER_TOKEN_SALT)
        return handle_answer_correction(answer_id, professor_id=professor_id)

    @app.get("/internal/professors/answers/<int:answer_id>/correct/success")
    def professor_correction_success(answer_id):
        professor_id = authenticated_professor_id(GRADE_ANSWER_TOKEN_SALT)
        return handle_answer_correction(answer_id, professor_id=professor_id, saved=True)

    def handle_answer_correction(answer_id, *, professor_id=None, saved=False):
        if not 0 < answer_id <= 2**63 - 1:
            abort(404)

        error_message = None
        with Session.begin() as session:
            if request.method == "POST":
                begin_sqlite_write(session)
            query = correction_query(QuestionCorrection, ExamCorrectionPdf, assigned_professor).where(
                QuestionCorrection.id == answer_id
            )
            if professor_id is not None:
                query = query.where(assigned_professor == professor_id)
            row = session.execute(query).one_or_none()
            if row is None:
                abort(404)
            answer, source, owner_id = row
            if saved and not answer.evaluated:
                abort(404)
            if owner_id is None:
                error_message = get_error_message("missing_assignment")
            elif request.method == "POST":
                try:
                    grade = float(request.form.get("grade", ""))
                    if not math.isfinite(grade) or grade < 0:
                        raise ValueError
                except (TypeError, ValueError):
                    error_message = get_error_message("invalid_grade")
                else:
                    answer.grade = grade
                    answer.comment = request.form.get("comment", "").strip()
                    answer.evaluated = True
                    if professor_id is not None:
                        confirmation = url_for("professor_correction_success", answer_id=answer.id)
                        return redirect(confirmation.removeprefix(request.script_root), code=303)
                    return redirect(url_for("corrected_answers_success"))
        return render_template(
            "correctAnswer.html", answer=answer, source=source,
            owner_id=owner_id, error=error_message, professor_portal=professor_id is not None,
            success="Correção guardada com sucesso." if saved else None,
        ), 409 if owner_id is None else 200

    @app.get("/answers/<int:answer_id>/page.<extension>")
    def answer_page(answer_id, extension):
        return send_answer_page(answer_id, extension)

    @app.get("/internal/professors/answers/<int:answer_id>/page.<any(pdf,png):extension>")
    def professor_answer_page(answer_id, extension):
        professor_id = authenticated_professor_id(ANSWER_PAGE_TOKEN_SALT)
        return send_answer_page(answer_id, extension, professor_id=professor_id)

    def send_answer_page(answer_id, extension, *, professor_id=None):
        if extension not in ("pdf", "png") or not 0 < answer_id <= 2**63 - 1:
            abort(404)
        page_file = QuestionCorrection.page_pdf_file if extension == "pdf" else QuestionCorrection.page_png_file
        with Session() as session:
            if professor_id is None:
                answer = get_record_or_404(session, QuestionCorrection, answer_id)
            else:
                query = correction_query(QuestionCorrection).options(undefer(page_file)).where(
                    QuestionCorrection.id == answer_id, assigned_professor == professor_id,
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
