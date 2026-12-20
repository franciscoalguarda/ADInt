import csv
import io
import json
import os
import re
import sys
from base64 import b64encode
from datetime import datetime, timedelta, timezone
from decimal import Decimal, Inexact, localcontext
from hashlib import sha256
from http.client import HTTPException as HTTPClientError
from pathlib import Path
from tempfile import gettempdir
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.parsers.expat import ExpatError
from xmlrpc.client import Binary, Fault, ProtocolError, ResponseError, SafeTransport, ServerProxy, Transport
from zoneinfo import ZoneInfo

from flask import Flask, abort, current_app, jsonify, redirect, render_template, request, send_file, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
from secrets import compare_digest
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from log_service.log_client import attach_actor, current_actor, record_event
from log_service.local_credentials import load_log_secret

if __package__:
    from .admin_data import QUESTION_GRADE_FIELDS, Base, Enrollment, Exam
else:
    from admin_data import QUESTION_GRADE_FIELDS, Base, Enrollment, Exam


MAX_IDENTIFIER = 2**63 - 1
DEFAULT_MAX_GRADE = Decimal("20")
EXAM_TIME_ZONE = ZoneInfo("Europe/Lisbon")
STUDENT_EXAMS_TOKEN_SALT = "admin.student-exams"
STUDENT_EXAMS_TOKEN_MAX_AGE = 60
IDENTIFIER_PATTERN = re.compile(r"[1-9][0-9]{0,18}")
ENROLLMENT_ELIGIBILITY_ERRORS = {
    "unknown_user": "A conta não existe.",
    "missing_role": "A conta não tem o papel de aluno.",
    "missing_course": "O aluno não está associado à disciplina do exame.",
}


class TimeoutTransport(Transport):
    # Store the timeout used for HTTP connections to the Printing Service.
    def __init__(self, timeout):
        super().__init__()
        self.timeout = timeout

    # Apply the configured timeout to the HTTP connection.
    def make_connection(self, host):
        connection = super().make_connection(host)
        connection.timeout = self.timeout
        return connection


class TimeoutSafeTransport(SafeTransport):
    # Store the timeout used for HTTPS connections to the Printing Service.
    def __init__(self, timeout):
        super().__init__()
        self.timeout = timeout

    # Apply the configured timeout to the HTTPS connection.
    def make_connection(self, host):
        connection = super().make_connection(host)
        connection.timeout = self.timeout
        return connection


def printing_connection(timeout):
    rpc_url = current_app.config["PRINTING_RPC_URL"]
    transport_type = TimeoutSafeTransport if urlsplit(rpc_url).scheme == "https" else TimeoutTransport
    return ServerProxy(rpc_url, transport=transport_type(timeout))


def printing_rpc_path():
    return urlsplit(current_app.config["PRINTING_RPC_URL"]).path or "/RPC2"


def record_service_event(server, method, path, *, resource=None):
    record_event(current_app, "admin", server, method, path,
                 user_id=current_actor(current_app), resource=resource, opener=urlopen)


def parse_wire_id(value):
    if isinstance(value, str) and IDENTIFIER_PATTERN.fullmatch(value):
        identifier = int(value)
        if identifier <= MAX_IDENTIFIER:
            return identifier
    return None


def serialize_exam(exam):
    return {
        "exam_id": str(exam.id),
        "exam_date": exam.date.replace(tzinfo=EXAM_TIME_ZONE).isoformat(),
        "course_id": str(exam.course_id),
        "course_name": exam.course,
    }


def serialize_exam_schedule(exam):
    return dict(serialize_exam(exam), end_date=exam.end_date.replace(tzinfo=EXAM_TIME_ZONE).isoformat(),
                close_attendance_date=exam.close_attendance_date.replace(tzinfo=EXAM_TIME_ZONE).isoformat())


def get_admin_proxy_secret():
    return get_internal_service_secret(
        current_app.config["ADMIN_PROXY_SECRET"],
        current_app.config["PROXY_URL"],
        "admin-proxy.key",
    )


def get_internal_service_secret(configured_secret, service_url, key_name):
    if configured_secret:
        return configured_secret
    if urlsplit(service_url).hostname not in {"127.0.0.1", "localhost", "::1"}:
        return None

    workspace = os.path.normcase(str(Path(__file__).resolve().parents[1]))
    workspace_id = sha256(workspace.encode()).hexdigest()[:24]
    secret_file = Path(gettempdir()) / f"adint-{workspace_id}" / key_name
    try:
        return secret_file.read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeError):
        return None


def request_internal_stats(source, service_url, path, key_name, expected_fields, *, token_salt=None, grouped=False):
    secret = get_internal_service_secret(
        current_app.config[key_name], service_url, {
            "EXAM_PRESENCE_PROXY_SECRET": "exam-presence-proxy.key",
            "CORRECTION_PROXY_SECRET": "correction-proxy.key",
            "GRADES_CORRECTION_SECRET": "grades-correction.key",
        }[key_name],
    )
    if not secret:
        current_app.logger.warning("E01 statistics unavailable: %s credentials are not configured.", source)
        return None

    authorization = secret
    if token_salt is not None:
        authorization = URLSafeTimedSerializer(secret, salt=token_salt).dumps("1")
    outgoing = Request(
        f"{service_url.rstrip('/')}{path}",
        headers={"Accept": "application/json"},
    )
    outgoing.add_unredirected_header("Authorization", f"Bearer {authorization}")
    record_service_event(source.lower().replace(" ", "_"), "GET", path)
    try:
        with urlopen(outgoing, timeout=5) as response:
            if response.status != 200 or response.geturl() != outgoing.full_url:
                raise ValueError("unexpected statistics response")
            payload = json.load(response)
    except HTTPError as error:
        error.close()
        current_app.logger.warning("E01 statistics unavailable from %s (HTTP %s).", source, error.code)
        return None
    except (OSError, ValueError, TypeError, HTTPClientError):
        current_app.logger.warning("E01 statistics unavailable from %s.", source)
        return None

    def valid_counts(counts):
        return (isinstance(counts, dict) and counts.keys() == set(expected_fields)
                and all(type(counts[field]) is int and counts[field] >= 0 for field in expected_fields))

    valid = (isinstance(payload, dict) and all(parse_wire_id(identifier) is not None and valid_counts(counts)
             for identifier, counts in payload.items())) if grouped else valid_counts(payload)
    if not valid:
        current_app.logger.warning("E01 statistics response from %s was invalid.", source)
        return None
    return payload


def load_exam_statistics(exam_id):
    if type(exam_id) is not int or not 0 < exam_id <= MAX_IDENTIFIER:
        raise ValueError("invalid_exam_id")

    session_factory = current_app.extensions["admin_session_factory"]
    with session_factory() as session:
        if session.get(Exam, exam_id) is None:
            raise ValueError("exam_not_found")
        enrolled_count = session.scalar(
            select(func.count()).select_from(Enrollment).where(Enrollment.exam_id == exam_id)
        )

    return combine_exam_statistics(exam_id, enrolled_count, *load_remote_statistics(exam_id))


def load_remote_statistics(exam_id=None):
    base = "/internal/exams" if exam_id is None else f"/internal/exams/{exam_id}"
    grouped = exam_id is None
    exam_presence_url = current_app.config["EXAM_PRESENCE_URL"]
    correction_url = current_app.config["CORRECTION_URL"]
    grades_url = current_app.config["GRADES_URL"]
    presence = request_internal_stats(
        "Exam Presence",
        exam_presence_url,
        f"{base}/presence-stats",
        "EXAM_PRESENCE_PROXY_SECRET",
        ("present_count",), grouped=grouped,
    )
    correction = request_internal_stats(
        "Correction",
        correction_url,
        f"{base}/scan-stats",
        "CORRECTION_PROXY_SECRET",
        ("complete_pdf_count", "missing_pages_pdf_count"),
        token_salt="correction.administrator", grouped=grouped,
    )
    grades = request_internal_stats(
        "Grades",
        grades_url,
        f"{base}/grade-stats",
        "GRADES_CORRECTION_SECRET",
        ("corrected_sheet_count",), grouped=grouped,
    )
    return presence, correction, grades


def combine_exam_statistics(exam_id, enrolled_count, presence, correction, grades):
    unavailable_sources = [
        source for source, result in (
            ("exam_presence", presence),
            ("correction", correction),
            ("grades", grades),
        ) if result is None
    ]
    return {
        "exam_id": str(exam_id),
        "enrolled_count": enrolled_count,
        "present_count": presence["present_count"] if presence else None,
        "complete_pdf_count": correction["complete_pdf_count"] if correction else None,
        "missing_pages_pdf_count": correction["missing_pages_pdf_count"] if correction else None,
        "corrected_sheet_count": grades["corrected_sheet_count"] if grades else None,
        "unavailable_sources": unavailable_sources,
    }


def load_dashboard_statistics(exams):
    if not exams:
        return []
    session_factory = current_app.extensions["admin_session_factory"]
    with session_factory() as session:
        enrolled = dict(session.execute(select(Enrollment.exam_id, func.count()).group_by(Enrollment.exam_id)).all())
    presence, correction, grades = load_remote_statistics()

    def counts(source, exam_id, empty):
        return None if source is None else source.get(str(exam_id), empty)

    return [{"exam": exam, "statistics": combine_exam_statistics(
        exam.id, enrolled.get(exam.id, 0),
        counts(presence, exam.id, {"present_count": 0}),
        counts(correction, exam.id, {"complete_pdf_count": 0, "missing_pages_pdf_count": 0}),
        counts(grades, exam.id, {"corrected_sheet_count": 0}),
    )} for exam in exams]


def request_proxy_json(path, error_code, *, payload=None, timeout=5, resource=None):
    proxy_url = current_app.config["PROXY_URL"].rstrip("/")
    secret = get_admin_proxy_secret()
    if not secret:
        raise ValueError(error_code)
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    try:
        request_to_proxy = Request(f"{proxy_url}{path}", data=data, headers=headers)
        request_to_proxy.add_unredirected_header("Authorization", f"Bearer {secret}")
        attach_actor(current_app, request_to_proxy)
        record_service_event("proxy", request_to_proxy.get_method(), path, resource=resource)
        with urlopen(request_to_proxy, timeout=timeout) as response:
            if response.status != 200 or response.geturl() != request_to_proxy.full_url:
                raise ValueError(error_code)
            return json.load(response)
    except HTTPError as error:
        error.close()
        raise ValueError(error_code) from error
    except (OSError, ValueError, HTTPClientError) as error:
        raise ValueError(error_code) from error


def load_course_catalog():
    rows = request_proxy_json("/internal/user/courses", "course_catalog_unavailable")
    if not isinstance(rows, list):
        raise ValueError("course_catalog_unavailable")
    courses = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("course_catalog_unavailable")
        course_id = parse_wire_id(row.get("course_id"))
        name = row.get("course_name")
        if course_id is None or course_id in courses or not isinstance(name, str) or not name.strip():
            raise ValueError("course_catalog_unavailable")
        courses[course_id] = name
    return courses


def load_course_student_ids(course_id):
    rows = request_proxy_json(f"/internal/user/students?course_id={course_id}", "course_students_unavailable")
    if not isinstance(rows, list):
        raise ValueError("course_students_unavailable")
    student_ids = [parse_wire_id(value) for value in rows]
    if None in student_ids or len(student_ids) != len(set(student_ids)):
        raise ValueError("course_students_unavailable")
    return student_ids


def load_student_eligibility(course_id, student_ids):
    rows = request_proxy_json("/internal/user/eligibility", "eligibility_unavailable", payload={
        "course_id": str(course_id), "role": "Student", "user_ids": [str(student_id) for student_id in student_ids],
    }, timeout=8, resource={"type": "course", "id": str(course_id)})
    if not isinstance(rows, list) or len(rows) != len(student_ids):
        raise ValueError("eligibility_unavailable")

    statuses = {}
    valid_statuses = ("eligible", *ENROLLMENT_ELIGIBILITY_ERRORS)
    for student_id, row in zip(student_ids, rows):
        if (
            not isinstance(row, dict)
            or row.keys() != {"user_id", "status"}
            or row["user_id"] != str(student_id)
            or row["status"] not in valid_statuses
        ):
            raise ValueError("eligibility_unavailable")
        statuses[student_id] = row["status"]
    return statuses


# Convert an error code into a message and fill in any additional details.
def get_error_message(reason, **details):
    messages = {
        "missing_course": "A disciplina é obrigatória.",
        "invalid_course": "Seleciona uma disciplina do catálogo.",
        "course_catalog_unavailable": "O catálogo de disciplinas está indisponível. Tenta novamente.",
        "invalid_exam_date": "Indica uma data e hora válidas para o exame.",
        "invalid_exam_times": "Indica uma duração positiva e uma tolerância não negativa, ou datas válidas em que o fim seja posterior ao início e o fecho das presenças igual ou posterior ao fim.",
        "past_exam_date": "Escolhe uma data e hora futuras para o exame.",
        "invalid_enrollment_deadline": "Indica uma data e hora válidas para o fecho das inscrições.",
        "enrollment_deadline_not_before_exam": "O prazo de inscrição tem de ser anterior ao início do exame.",
        "ambiguous_exam_time": "Escolhe uma hora válida e inequívoca na hora de Portugal continental.",
        "invalid_max_grade": "Indica uma classificação máxima válida e superior a zero.",
        "invalid_question_grade": "Indica uma cotação válida e superior a zero para cada uma das quatro perguntas.",
        "grade_total_mismatch": "A soma das quatro cotações tem de ser igual à classificação máxima do exame.",
        "grade_precision": "Reduz o número de algarismos das cotações para as guardar sem arredondamento.",
        "missing_file": "Seleciona um ficheiro CSV.",
        "invalid_csv_extension": "Só são aceites ficheiros CSV.",
        "invalid_csv_encoding": "O ficheiro CSV deve estar codificado em UTF-8.",
        "invalid_csv_headers": "O CSV deve conter uma coluna student_id ou student_identifier.",
        "duplicate_csv_headers": "Os nomes das colunas do CSV devem ser únicos.",
        "ambiguous_csv_headers": "Usa apenas uma coluna de identificadores, student_id ou student_identifier.",
        "invalid_csv_row": "Número de campos inválido na linha {line_number} do CSV.",
        "missing_student_id": "Falta o identificador do aluno na linha {line_number} do CSV.",
        "invalid_student_id": "Identificador de aluno inválido na linha {line_number} do CSV.",
        "invalid_student_id_range": "Os identificadores dos alunos devem ser inteiros positivos de 64 bits (linha {line_number} do CSV).",
        "empty_csv": "O ficheiro CSV não contém identificadores de alunos.",
        "invalid_csv": "Formato CSV inválido.",
        "eligibility_unavailable": "Não foi possível verificar a elegibilidade dos alunos. Tenta novamente.",
        "course_students_unavailable": "Não foi possível obter os alunos da disciplina. Tenta novamente.",
        "enrollment_changed": "Um ou mais alunos já estão inscritos neste exame.",
        "no_students": "Inscreve alunos antes de pedir a impressão dos cadernos.",
        "printing_unavailable": "O serviço de impressão está indisponível. Tenta novamente.",
        "printing_failed": "O serviço de impressão não conseguiu concluir o pedido. Tenta novamente.",
        "printing_rejected": "O serviço de impressão recusou o pedido.",
        "enrollment_closed": "O prazo de inscrição deste exame terminou.",
        "printing_changed": "As inscrições mudaram durante a atualização do PDF. Pede novamente a impressão.",
    }
    return messages.get(reason, "Ocorreu um erro ao concluir a operação.").format(**details)


# Retrieve an exam or return HTTP 404 if its identifier is invalid or not found.
def get_exam_or_404(session, exam_id):
    if not 0 < exam_id <= MAX_IDENTIFIER:
        abort(404)
    exam = session.get(Exam, exam_id)
    if exam is None:
        abort(404)
    return exam


# Reserve the SQLite write lock before checking and adding enrollments.
def begin_sqlite_write(session):
    if session.bind.dialect.name == "sqlite":
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")


def read_enrollment_rows(upload, error_details):
    if upload is None or not upload.filename:
        raise ValueError("missing_file")
    if not upload.filename.lower().endswith(".csv"):
        raise ValueError("invalid_csv_extension")
    try:
        contents = upload.read().decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("invalid_csv_encoding") from error

    reader = csv.DictReader(io.StringIO(contents), strict=True)
    headers = [header.strip().lower() for header in (reader.fieldnames or [])]
    if len(headers) != len(set(headers)):
        raise ValueError("duplicate_csv_headers")
    if {"student_id", "student_identifier"}.issubset(headers):
        raise ValueError("ambiguous_csv_headers")
    identifier_header = next(
        (header for header in ("student_id", "student_identifier") if header in headers), None,
    )
    if identifier_header is None:
        raise ValueError("invalid_csv_headers")

    student_rows = []
    for row in reader:
        line_number = reader.line_num
        error_details["line_number"] = line_number
        if None in row or None in row.values():
            raise ValueError("invalid_csv_row")
        normalized_row = {(key or "").strip().lower(): value for key, value in row.items()}
        raw_id = (normalized_row.get(identifier_header) or "").strip()
        if not raw_id:
            if not any((value or "").strip() for value in row.values()):
                continue
            raise ValueError("missing_student_id")
        try:
            student_id = int(raw_id)
        except ValueError as error:
            raise ValueError("invalid_student_id") from error
        if not 0 < student_id <= MAX_IDENTIFIER:
            raise ValueError("invalid_student_id_range")
        student_rows.append((line_number, student_id))

    if not student_rows:
        raise ValueError("empty_csv")
    return student_rows


def save_enrollments(exam_id, student_ids):
    session_factory = current_app.extensions["admin_session_factory"]
    with session_factory.begin() as session:
        begin_sqlite_write(session)
        exam = get_exam_or_404(session, exam_id)
        if exam_now() >= exam.enrollment_deadline:
            raise ValueError("enrollment_closed")
        existing_ids = set(session.scalars(
            select(Enrollment.student_id).where(Enrollment.exam_id == exam_id)
        ))
        new_ids = [student_id for student_id in student_ids if student_id not in existing_ids]
        session.add_all(Enrollment(exam_id=exam_id, student_id=student_id) for student_id in new_ids)
    return len(new_ids)


def exam_now():
    # Scheduling fields in SQLite represent local time in this fixed time zone.
    return datetime.now(EXAM_TIME_ZONE).replace(tzinfo=None)


def parse_exam_datetime(value, reason):
    try:
        local_time = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(reason) from error
    if local_time.tzinfo is not None or local_time.isoformat(timespec="minutes") != value:
        raise ValueError(reason)

    first_offset = local_time.replace(tzinfo=EXAM_TIME_ZONE, fold=0).utcoffset()
    second_offset = local_time.replace(tzinfo=EXAM_TIME_ZONE, fold=1).utcoffset()
    if first_offset != second_offset:
        raise ValueError("ambiguous_exam_time")
    return local_time


def parse_exam_times(form, starts_at):
    try:
        mode = form.get("time_mode")
        if mode == "duration":
            duration = int(form.get("duration_minutes", ""))
            tolerance = int(form.get("attendance_tolerance_minutes", ""))
            if duration <= 0 or tolerance < 0:
                raise ValueError
            start_utc = starts_at.replace(tzinfo=EXAM_TIME_ZONE).astimezone(timezone.utc)
            end_utc = start_utc + timedelta(minutes=duration)
            end = end_utc.astimezone(EXAM_TIME_ZONE).replace(tzinfo=None)
            closing = (end_utc + timedelta(minutes=tolerance)).astimezone(EXAM_TIME_ZONE).replace(tzinfo=None)
            end = parse_exam_datetime(end.isoformat(timespec="minutes"), "invalid_exam_times")
            closing = parse_exam_datetime(closing.isoformat(timespec="minutes"), "invalid_exam_times")
        elif mode == "dates":
            end = parse_exam_datetime(form.get("end_date", ""), "invalid_exam_times")
            closing = parse_exam_datetime(form.get("close_attendance_date", ""), "invalid_exam_times")
        else:
            raise ValueError
        if not starts_at < end <= closing:
            raise ValueError
    except (ValueError, OverflowError) as error:
        raise ValueError("invalid_exam_times") from error
    return end, closing


def parse_positive_grade(form, field, error):
    values = form.getlist(field)
    if len(values) != 1:
        raise ValueError(error)
    value = values[0].strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError(error)
    grade = Decimal(value)
    if grade <= 0:
        raise ValueError(error)
    return grade


def parse_exam_grades(form):
    """A maximum alone requests equal shares. Custom shares must cover Q1–Q4."""
    fields = {key for key in form if key.startswith("question_") and key.endswith("_max_grade")}
    if fields and fields != set(QUESTION_GRADE_FIELDS):
        raise ValueError("invalid_question_grade")
    if not fields and "max_grade" not in form:
        maximum = DEFAULT_MAX_GRADE
    else:
        maximum = parse_positive_grade(form, "max_grade", "invalid_max_grade")

    # Compare decimal values before converting to the Float format used for grades.
    with localcontext() as context:
        context.clear_flags()
        if fields:
            grades = [parse_positive_grade(form, field, "invalid_question_grade") for field in QUESTION_GRADE_FIELDS]
        else:
            grades = [maximum / len(QUESTION_GRADE_FIELDS)] * len(QUESTION_GRADE_FIELDS)
        total = sum(grades)
        if context.flags[Inexact]:
            raise ValueError("grade_precision")
        if total != maximum:
            raise ValueError("grade_total_mismatch")
    # Reject a value if reading back the stored number would change the agreed scale.
    if any(Decimal(str(float(value))) != value for value in (maximum, *grades)):
        raise ValueError("grade_precision")
    return {field: float(grade) for field, grade in zip(QUESTION_GRADE_FIELDS, grades)}


def create_app(database_url=None, printing_rpc_url=None):
    """Configure the Flask app, its database, and the Admin Service routes."""
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=0, x_prefix=1)

    # Allow deployments and tests to override local defaults without sharing databases.
    database_path = Path(__file__).resolve().parent / "admin.sqlite"
    app.config["DATABASE_URL"] = database_url or os.environ.get(
        "ADMIN_DATABASE_URL", f"sqlite:///{database_path.as_posix()}"
    )
    app.config["PRINTING_RPC_URL"] = printing_rpc_url or os.environ.get(
        "ADMIN_PRINTING_RPC_URL", "http://127.0.0.1:5003"
    )
    app.config["PRINTING_RPC_TIMEOUT"] = 30
    app.config["PRINTING_LOOKUP_TIMEOUT"] = 5
    app.config["PROXY_URL"] = os.environ.get("ADMIN_PROXY_URL", "http://127.0.0.1:5000")
    app.config["ADMIN_PROXY_SECRET"] = os.environ.get("ADMIN_PROXY_SECRET")
    app.config["EXAM_PRESENCE_URL"] = os.environ.get(
        "ADMIN_EXAM_PRESENCE_URL", "http://127.0.0.1:5005"
    )
    app.config["EXAM_PRESENCE_PROXY_SECRET"] = os.environ.get("EXAM_PRESENCE_PROXY_SECRET")
    app.config["CORRECTION_URL"] = os.environ.get(
        "ADMIN_CORRECTION_URL", "http://127.0.0.1:5004"
    )
    app.config["CORRECTION_PROXY_SECRET"] = os.environ.get("CORRECTION_PROXY_SECRET")
    app.config["GRADES_URL"] = os.environ.get("ADMIN_GRADES_URL", "http://127.0.0.1:5006")
    app.config["GRADES_CORRECTION_SECRET"] = os.environ.get("GRADES_CORRECTION_SECRET")
    app.config["LOG_SERVICE_URL"] = os.environ.get(
        "LOG_SERVICE_URL", "http://127.0.0.1:5007"
    )
    app.config["LOG_SERVICE_SECRET"] = load_log_secret()

    # Create the service's own database and expose a session factory to each request.
    engine = create_engine(
        app.config["DATABASE_URL"],
        connect_args={"check_same_thread": False}
        if app.config["DATABASE_URL"].startswith("sqlite")
        else {},
    )
    if engine.dialect.name == "sqlite":
        # Enable foreign key checks for every new SQLite connection.
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    app.extensions["admin_session_factory"] = sessionmaker(
        bind=engine, expire_on_commit=False
    )
    app.extensions["admin_engine"] = engine

    @app.before_request
    def require_proxy_authorization_for_web_pages():
        internal_callers = {
            "list_internal_exams": ("EXAM_PRESENCE", "CORRECTION"),
            "get_internal_exam": ("CORRECTION",),
            "get_internal_enrollment": ("EXAM_PRESENCE",),
            "validate_internal_sheet": ("EXAM_PRESENCE", "CORRECTION"),
        }.get(request.endpoint)
        if internal_callers is not None:
            secrets = [get_internal_service_secret(
                app.config[f"{service}_PROXY_SECRET"], app.config[f"{service}_URL"],
                f"{service.lower().replace('_', '-')}-proxy.key",
            ) for service in internal_callers]
            authorization = request.headers.get("Authorization", "")
            if not any(secrets):
                return jsonify(error="service_unavailable"), 503
            if not any(secret and compare_digest(authorization.encode(), f"Bearer {secret}".encode()) for secret in secrets):
                return jsonify(error="forbidden"), 403
            return
        if request.path.startswith("/internal/") or request.method == "OPTIONS":
            return
        secret = get_admin_proxy_secret()
        if not secret:
            abort(503)
        authorization = request.headers.get("Authorization", "")
        if not compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
            abort(403)

    @app.template_filter("exam_schedule")
    def format_exam_schedule(exam):
        return exam.date.strftime("%Y-%m-%d %H:%M")

    # Display the home page with the total numbers of exams and enrollments.
    @app.route("/")
    def index():
        session_factory = current_app.extensions["admin_session_factory"]
        with session_factory() as session:
            exam_count = session.scalar(select(func.count()).select_from(Exam))
            enrollment_count = session.scalar(
                select(func.count()).select_from(Enrollment)
            )
        return render_template(
            "index.html",
            exam_count=exam_count,
            enrollment_count=enrollment_count,
        )

    @app.get("/dashboard")
    def exam_statistics():
        session_factory = current_app.extensions["admin_session_factory"]
        with session_factory() as session:
            exams = session.scalars(
                select(Exam).order_by(Exam.date, Exam.id)
            ).all()
        exam_statistics = load_dashboard_statistics(exams)
        return render_template(
            "examStatistics.html",
            exam_statistics=exam_statistics,
        )

    # Display the scheduling form and validate and save submitted exams.
    @app.route("/exams/schedule", methods=["GET", "POST"])
    def schedule_exam():
        grade_context = {
            "default_max_grade": DEFAULT_MAX_GRADE,
            "question_fields": QUESTION_GRADE_FIELDS,
            "equal_grades": not any(field in request.form for field in QUESTION_GRADE_FIELDS),
        }
        try:
            courses = load_course_catalog()
        except ValueError as error:
            return render_template("scheduleExam.html", courses={}, error=get_error_message(str(error)), **grade_context), 503
        error_message = None
        if request.method == "POST":
            course_id = parse_wire_id(request.form.get("course_id"))
            exam_date_value = request.form.get("date", "").strip()
            try:
                if not request.form.get("course_id"):
                    raise ValueError("missing_course")
                if course_id not in courses:
                    raise ValueError("invalid_course")
                starts_at = parse_exam_datetime(exam_date_value, "invalid_exam_date")
                if starts_at <= exam_now():
                    raise ValueError("past_exam_date")

                deadline_value = request.form.get("enrollment_deadline", "").strip()
                deadline = parse_exam_datetime(deadline_value, "invalid_enrollment_deadline")
                if deadline >= starts_at:
                    raise ValueError("enrollment_deadline_not_before_exam")
                end_date, close_attendance_date = parse_exam_times(request.form, starts_at)
                grades = parse_exam_grades(request.form)

                session_factory = current_app.extensions["admin_session_factory"]
                with session_factory.begin() as session:
                    session.add(Exam(date=starts_at, course_id=course_id, course=courses[course_id],
                                     enrollment_deadline=deadline, end_date=end_date,
                                     close_attendance_date=close_attendance_date, **grades))
            except ValueError as error:
                error_message = get_error_message(str(error))
            else:
                return redirect(url_for("exams_success"))

        return render_template("scheduleExam.html", courses=courses, error=error_message, **grade_context)

    # Display the list of exams in chronological order.
    @app.route("/exams")
    def list_exams():
        return render_exams()

    def load_exams():
        session_factory = current_app.extensions["admin_session_factory"]
        with session_factory() as session:
            return session.scalars(
                select(Exam).order_by(Exam.date, Exam.id)
            ).all()

    @app.get("/internal/exams")
    def list_internal_exams():
        return jsonify([serialize_exam_schedule(exam) for exam in load_exams()])

    @app.get("/internal/exams/<exam_id>")
    def get_internal_exam(exam_id):
        identifier = parse_wire_id(exam_id)
        if identifier is None:
            return jsonify(error="exam_not_found"), 404

        session_factory = current_app.extensions["admin_session_factory"]
        with session_factory() as session:
            exam = session.get(Exam, identifier)
            if exam is None:
                return jsonify(error="exam_not_found"), 404
            return jsonify(
                **serialize_exam_schedule(exam),
                max_grade=float(exam.max_grade),
                question_max_grades={
                    str(number): getattr(exam, field)
                    for number, field in enumerate(QUESTION_GRADE_FIELDS, start=1)
                },
            )

    def authenticated_student_id():
        secret = get_admin_proxy_secret()
        if not secret:
            abort(503)
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            abort(403)
        signer = URLSafeTimedSerializer(secret, salt=STUDENT_EXAMS_TOKEN_SALT)
        try:
            student_id = parse_wire_id(signer.loads(token, max_age=STUDENT_EXAMS_TOKEN_MAX_AGE))
        except BadData:
            abort(403)
        if student_id is None:
            abort(403)
        return student_id

    def load_student_exams(student_id):
        query = (
            select(Exam)
            .join(Enrollment, Enrollment.exam_id == Exam.id)
            .where(Enrollment.student_id == student_id)
            .order_by(Exam.date, Exam.id)
        )
        session_factory = current_app.extensions["admin_session_factory"]
        with session_factory() as session:
            return session.scalars(query).all()

    @app.get("/internal/student-exams")
    def student_exams():
        student_id = authenticated_student_id()
        portal_prefix = request.script_root.removesuffix("/admin")
        return render_template(
            "studentExams.html", exams=load_student_exams(student_id), portal_prefix=portal_prefix,
        )

    @app.get("/internal/students/<int(signed=True):student_id>/enrollments")
    def list_internal_student_enrollments(student_id):
        if not 0 < student_id <= MAX_IDENTIFIER:
            return jsonify(error="invalid_student_id"), 400
        if authenticated_student_id() != student_id:
            abort(403)
        return jsonify([serialize_exam(exam) for exam in load_student_exams(student_id)])

    @app.get("/internal/exams/<int(signed=True):exam_id>/enrollments/<int(signed=True):student_id>")
    def get_internal_enrollment(exam_id, student_id):
        if not 0 < exam_id <= MAX_IDENTIFIER:
            return jsonify(error="exam_not_found"), 404
        if not 0 < student_id <= MAX_IDENTIFIER:
            return jsonify(error="invalid_student_id"), 400

        enrollment_exists = select(Enrollment.student_id).where(
            Enrollment.exam_id == Exam.id,
            Enrollment.student_id == student_id,
        ).exists()
        query = select(enrollment_exists, Exam.date, Exam.close_attendance_date).where(Exam.id == exam_id)
        session_factory = current_app.extensions["admin_session_factory"]
        with session_factory() as session:
            row = session.execute(query).one_or_none()

        if row is None:
            return jsonify(error="exam_not_found"), 404
        enrolled, start, closing = row
        return jsonify(enrolled=enrolled, exam_date=start.replace(tzinfo=EXAM_TIME_ZONE).isoformat(),
                       close_attendance_date=closing.replace(tzinfo=EXAM_TIME_ZONE).isoformat())

    @app.get("/internal/exams/<int(signed=True):exam_id>/sheets/<int(signed=True):sheet_id>")
    def validate_internal_sheet(exam_id, sheet_id):
        if not 0 < exam_id <= MAX_IDENTIFIER:
            return jsonify(error="exam_not_found"), 404
        if not 0 < sheet_id <= MAX_IDENTIFIER:
            return jsonify(error="invalid_sheet_id"), 400

        session_factory = current_app.extensions["admin_session_factory"]
        with session_factory() as session:
            exam = session.get(Exam, exam_id)
            if exam is None:
                return jsonify(error="exam_not_found"), 404
            course_id = exam.course_id

        sheet_identifier = str(sheet_id)
        try:
            record_service_event(
                "printing",
                "POST",
                printing_rpc_path(),
                resource={"type": "sheet", "id": sheet_identifier},
            )
            with printing_connection(current_app.config["PRINTING_LOOKUP_TIMEOUT"]) as printing:
                sheet = printing.get_sheet_exam(sheet_identifier)
        except Fault as error:
            if error.faultCode == 2:
                return jsonify(error="sheet_not_found"), 404
            return jsonify(error="printing_unavailable"), 503
        except (OSError, ProtocolError, ResponseError, ExpatError, ValueError, TypeError):
            return jsonify(error="printing_unavailable"), 503

        if not isinstance(sheet, dict) or sheet.get("sheet_id") != sheet_identifier:
            return jsonify(error="printing_unavailable"), 503
        printed_exam_id = parse_wire_id(sheet.get("exam_id"))
        printed_course_id = parse_wire_id(sheet.get("course_id"))
        if printed_exam_id is None or printed_course_id is None:
            return jsonify(error="printing_unavailable"), 503
        if printed_exam_id != exam_id:
            return jsonify(error="sheet_exam_mismatch"), 422
        if printed_course_id != course_id:
            return jsonify(error="sheet_course_mismatch"), 422
        return jsonify(exam_id=str(exam_id), sheet_id=sheet_identifier, course_id=str(course_id))

    # Load exams in chronological order and render any error or success message.
    def render_exams(error=None, success=None):
        exams = load_exams()
        now = exam_now()
        closed_exam_ids = {exam.id for exam in exams if now >= exam.enrollment_deadline}
        return render_template("listExams.html", exams=exams, closed_exam_ids=closed_exam_ids,
                               error=error, success=success)

    # Display the exam list with confirmation that an exam was scheduled.
    @app.get("/exams/success")
    def exams_success():
        return render_exams(success="Exame agendado com sucesso.")

    # Display the exam list with confirmation that the printing order was sent.
    @app.get("/exams/printing/success")
    def printing_order_success():
        return render_exams(success="Pedido de impressão enviado com sucesso.")

    def render_closed_enrollment(exam):
        return render_template(
            "enrollStudents.html", exam=exam,
            error=get_error_message("enrollment_closed"), enrollment_closed=True,
        ), 409

    @app.route("/exams/<int:exam_id>/enroll", methods=["GET", "POST"])
    def enroll_students(exam_id):
        session_factory = current_app.extensions["admin_session_factory"]
        with session_factory() as session:
            exam = get_exam_or_404(session, exam_id)

        if exam_now() >= exam.enrollment_deadline:
            return render_closed_enrollment(exam)
        if request.method == "GET":
            return render_template("enrollStudents.html", exam=exam)

        status = 200
        error_details = {}
        quick = request.form.get("action") == "enroll_course"
        try:
            if quick:
                student_ids = load_course_student_ids(exam.course_id)
            else:
                student_rows = read_enrollment_rows(request.files.get("file"), error_details)
                student_ids = list(dict.fromkeys(student_id for _, student_id in student_rows))
                eligibility = load_student_eligibility(exam.course_id, student_ids)
                row_errors = [
                    (line_number, student_id, ENROLLMENT_ELIGIBILITY_ERRORS[eligibility[student_id]])
                    for line_number, student_id in student_rows if eligibility[student_id] != "eligible"
                ]
                if row_errors:
                    report = io.StringIO(newline="")
                    writer = csv.writer(report)
                    writer.writerow(("linha", "student_id", "motivo"))
                    writer.writerows(row_errors)
                    encoded_report = b64encode(report.getvalue().encode("utf-8-sig")).decode("ascii")
                    return render_template(
                        "enrollStudents.html", exam=exam, error_count=len(row_errors), error_report=encoded_report,
                    ), 422

            count = save_enrollments(exam_id, student_ids)
        except csv.Error:
            error_message = get_error_message("invalid_csv")
        except ValueError as error:
            code = str(error)
            if code == "enrollment_closed":
                return render_closed_enrollment(exam)
            error_message = get_error_message(code, **error_details)
            if code in ("eligibility_unavailable", "course_students_unavailable"):
                status = 503
        except IntegrityError:
            error_message = get_error_message("enrollment_changed")
        else:
            return redirect(url_for("enrollments_success", count=count, quick=1 if quick else None))

        return render_template("enrollStudents.html", exam=exam, error=error_message), status

    # Display each enrollment alongside the corresponding exam details.
    @app.route("/enrollments")
    def list_enrollments():
        return render_enrollments()

    # Join enrollments with their exams and render the enrollment list.
    def render_enrollments(success=None):
        session_factory = current_app.extensions["admin_session_factory"]
        with session_factory() as session:
            rows = session.execute(
                select(Enrollment, Exam)
                .join(Exam, Enrollment.exam_id == Exam.id)
                .order_by(Exam.date, Exam.id, Enrollment.student_id)
            ).all()
        enrollments = [
            {"exam": exam, "student_id": enrollment.student_id}
            for enrollment, exam in rows
        ]
        return render_template("listEnrollments.html", enrollments=enrollments, success=success)

    # Display the enrollment list with a message about the imported students.
    @app.get("/enrollments/success")
    def enrollments_success():
        count = request.args.get("count", type=int)
        success = "Alunos inscritos com sucesso."
        if count == 0:
            success = (
                "Sem novas inscrições para este exame."
                if request.args.get("quick") == "1"
                else "A importação terminou sem novas inscrições."
            )
        elif count == 1:
            success = "1 aluno inscrito com sucesso."
        elif count is not None and count > 1:
            success = f"{count} alunos inscritos com sucesso."
        return render_enrollments(success=success)

    # Submit a printing order and display an error or redirect to confirmation.
    @app.post("/exams/<int:exam_id>/order-printing")
    def order_printing(exam_id):
        try:
            send_printing_order(exam_id)
        except ValueError as error:
            return render_exams(error=get_error_message(str(error)))
        return redirect(url_for("printing_order_success"))

    @app.get("/exams/<int:exam_id>/printed.pdf")
    def view_printed_exam_pdf(exam_id):
        with current_app.extensions["admin_session_factory"]() as session:
            get_exam_or_404(session, exam_id)
        try:
            record_service_event(
                "printing", "POST", printing_rpc_path(),
                resource={"type": "exam", "id": str(exam_id)},
            )
            with printing_connection(current_app.config["PRINTING_RPC_TIMEOUT"]) as printing:
                result = printing.get_exam_pdf(str(exam_id))
        except Fault as error:
            if error.faultCode == 2:
                return render_template("layout.html", error="Este exame ainda não foi impresso."), 404
            current_app.logger.warning("Printed exam PDF lookup failed (XML-RPC fault %s).", error.faultCode)
            return render_template("layout.html", error="Não foi possível obter o PDF de impressão."), 503
        except (OSError, ProtocolError, ResponseError, ExpatError, ValueError, TypeError) as error:
            current_app.logger.warning("Printed exam PDF lookup failed: %s", error)
            return render_template("layout.html", error="O serviço de impressão está indisponível."), 503
        if not isinstance(result, Binary) or not isinstance(result.data, bytes) or not result.data.startswith(b"%PDF-"):
            current_app.logger.warning("Printing returned an invalid exam PDF.")
            return render_template("layout.html", error="O serviço de impressão devolveu uma resposta inválida."), 502
        response = send_file(io.BytesIO(result.data), mimetype="application/pdf", download_name=f"exam_{exam_id}.pdf")
        response.headers["Cache-Control"] = "no-store"
        return response

    # Send exam data via XML-RPC, retrying up to three times if enrollments change.
    def send_printing_order(exam_id):
        session_factory = current_app.extensions["admin_session_factory"]
        for _ in range(3):
            with session_factory() as session:
                exam = get_exam_or_404(session, exam_id)
                printing_course = {"course_id": str(exam.course_id), "course_name": exam.course}
                exam_date = exam.date.date().isoformat()
                student_ids = session.scalars(select(Enrollment.student_id).where(
                    Enrollment.exam_id == exam_id
                ).order_by(Enrollment.student_id)).all()
                if not student_ids:
                    raise ValueError("no_students")
            try:
                record_service_event(
                    "printing",
                    "POST",
                    printing_rpc_path(),
                    resource={"type": "exam", "id": str(exam_id)},
                )
                with printing_connection(current_app.config["PRINTING_RPC_TIMEOUT"]) as printing:
                    # Decimal strings preserve 64-bit IDs beyond XML-RPC's int32 limit.
                    result = printing.print_exam(
                        str(exam_id), exam_date, printing_course,
                        [str(student_id) for student_id in student_ids],
                    )
            except (Fault, ResponseError, ExpatError, ValueError, TypeError) as error:
                raise ValueError("printing_failed") from error
            except (OSError, ProtocolError) as error:
                raise ValueError("printing_unavailable") from error
            if result is False:
                raise ValueError("printing_rejected")
            with session_factory() as session:
                current_ids = session.scalars(select(Enrollment.student_id).where(
                    Enrollment.exam_id == exam_id
                ).order_by(Enrollment.student_id)).all()
            if current_ids == student_ids:
                return True
        raise ValueError("printing_changed")

    # Render the service's error page when a requested resource is not found.
    @app.errorhandler(404)
    def not_found(_):
        return render_template("notFound.html"), 404

    @app.errorhandler(HTTPException)
    def http_error(error):
        response = error.get_response()
        messages = {
            403: "É necessária uma autorização válida do Proxy.",
            405: "Método de pedido não permitido.",
            503: "Falta configurar a ligação autenticada ao Proxy.",
        }
        message = messages.get(error.code, "Ocorreu um erro ao processar o pedido.")
        response.set_data(render_template(
            "layout.html", error=message, show_navigation=error.code not in (403, 503),
        ))
        response.headers["Cache-Control"] = "no-store"
        return response

    return app


# Keep an app instance available for the development server and WSGI launchers.
app = create_app()


if __name__ == "__main__":
    # Run the Admin Service independently from the other project services.
    app.run(host=os.environ.get("ADMIN_HOST", "127.0.0.1"), port=5002)
