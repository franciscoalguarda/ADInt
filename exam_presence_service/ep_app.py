import json
import os
import re
import sys
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from secrets import compare_digest
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from flask import Flask, jsonify, render_template, request
from sqlalchemy import create_engine, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from werkzeug.middleware.proxy_fix import ProxyFix

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from log_service.log_client import attach_actor, current_actor, record_event
from log_service.local_credentials import load_local_secret, load_log_secret

if __package__:
    from .exam_presence_data import CIVIL_ID_LENGTH, Base, StudentExamAttendance
else:
    from exam_presence_data import CIVIL_ID_LENGTH, Base, StudentExamAttendance


app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=0, x_prefix=1)

MAX_IDENTIFIER = 2**63 - 1
IDENTIFIER_PATTERN = re.compile(r"[1-9][0-9]{0,18}")
COVER_QR_PATTERN = re.compile(rf"({IDENTIFIER_PATTERN.pattern}):({IDENTIFIER_PATTERN.pattern})")
CIVIL_ID_PATTERN = re.compile(rf"[0-9]{{{CIVIL_ID_LENGTH}}}")
DATABASE_FILE = Path(__file__).resolve().with_name("exam_presence.sqlite")


def load_proxy_secret():
    proxy_url = os.environ.get("EXAM_PRESENCE_PROXY_URL", "http://127.0.0.1:5000")
    return load_local_secret("EXAM_PRESENCE_PROXY_SECRET", proxy_url, "exam-presence-proxy.key")


app.config.from_mapping(
    DATABASE_URL=os.environ.get("EXAM_PRESENCE_DATABASE_URL", f"sqlite:///{DATABASE_FILE.as_posix()}"),
    PROXY_URL=os.environ.get("EXAM_PRESENCE_PROXY_URL", "http://127.0.0.1:5000"),
    ADMIN_URL=os.environ.get("EXAM_PRESENCE_ADMIN_URL", "http://127.0.0.1:5002"),
    LOG_SERVICE_URL=os.environ.get("LOG_SERVICE_URL", "http://127.0.0.1:5007"),
    LOG_SERVICE_SECRET=load_log_secret(),
    EXAM_PRESENCE_PROXY_SECRET=load_proxy_secret(),
)

engine = create_engine(app.config["DATABASE_URL"])
Base.metadata.create_all(engine)
Session = sessionmaker(bind=engine, expire_on_commit=False)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


service_http = build_opener(NoRedirects())


class DeliveryValidationError(ValueError):
    def __init__(self, code, status):
        super().__init__(code)
        self.code = code
        self.status = status


def parse_wire_id(value):
    if isinstance(value, str) and IDENTIFIER_PATTERN.fullmatch(value):
        identifier = int(value)
        if identifier <= MAX_IDENTIFIER:
            return identifier
    return None


def parse_cover_qr(payload):
    """Read the sheet and course identifiers from a cover QR."""
    match = COVER_QR_PATTERN.fullmatch(payload) if isinstance(payload, str) else None
    if match is None:
        raise DeliveryValidationError("invalid_cover_qr", 400)
    sheet_id, course_id = map(int, match.groups())
    if max(sheet_id, course_id) > MAX_IDENTIFIER:
        raise DeliveryValidationError("invalid_cover_qr", 400)
    return sheet_id, course_id


def request_json(url, accepted_statuses, *, headers=None, data=None):
    try:
        request = Request(url, data=data, headers={"Accept": "application/json", **(headers or {})})
        attach_actor(app, request)
        try:
            response = service_http.open(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            if response.status in accepted_statuses:
                return response.status, json.load(response)
    except (OSError, ValueError, HTTPException):
        return 503, None
    return 503, None


def record_service_event(server, method, path, *, resource=None):
    record_event(app, "exam_presence", server, method, path,
                 user_id=current_actor(app), resource=resource, opener=service_http.open)


def resolve_student_id(civil_id_number):
    """Return the lookup HTTP status and the internal student ID on success."""
    secret = app.config["EXAM_PRESENCE_PROXY_SECRET"]
    if not secret:
        return 503, None

    proxy_url = app.config["PROXY_URL"].rstrip("/")
    record_service_event("proxy", "POST", "/internal/user/students/resolve")
    status, identity = request_json(
        f"{proxy_url}/internal/user/students/resolve",
        {200, 400, 404},
        headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
        data=json.dumps({"civil_id_number": civil_id_number}).encode(),
    )

    if status in (400, 404):
        error_code = {400: "invalid_request", 404: "student_not_found"}[status]
        return (status if identity == {"error": error_code} else 503), None
    if status != 200 or not isinstance(identity, dict):
        return 503, None

    student_id = parse_wire_id(identity.get("student_id"))
    if student_id is None:
        return 503, None
    return 200, student_id


def read_admin_data(path, expected_errors, *, resource=None):
    secret = app.config["EXAM_PRESENCE_PROXY_SECRET"]
    if not secret:
        raise DeliveryValidationError("admin_unavailable", 503)
    admin_url = app.config["ADMIN_URL"].rstrip("/")
    record_service_event("admin", "GET", path, resource=resource)
    status, payload = request_json(f"{admin_url}{path}", {200, *expected_errors.values()},
                                   headers={"Authorization": f"Bearer {secret}"})
    if isinstance(payload, dict):
        if status == 200:
            return payload
        code = payload.get("error")
        if isinstance(code, str) and expected_errors.get(code) == status:
            raise DeliveryValidationError(code, status)
    raise DeliveryValidationError("admin_unavailable", 503)


def validate_delivery(exam_id, civil_id_number, qr):
    """Validate a delivery and return an attendance record ready to persist."""
    selected_exam_id = parse_wire_id(exam_id)
    if selected_exam_id is None:
        raise DeliveryValidationError("invalid_exam_id", 400)
    if not isinstance(civil_id_number, str) or not CIVIL_ID_PATTERN.fullmatch(civil_id_number):
        raise DeliveryValidationError("invalid_civil_id", 400)
    sheet_id, qr_course_id = parse_cover_qr(qr)

    status, student_id = resolve_student_id(civil_id_number)
    if status == 404:
        raise DeliveryValidationError("student_not_found", 404)
    if status == 400:
        raise DeliveryValidationError("invalid_civil_id", 400)
    if status != 200:
        raise DeliveryValidationError("student_lookup_unavailable", 503)

    exam_path = f"/internal/exams/{selected_exam_id}"
    enrollment = read_admin_data(
        f"{exam_path}/enrollments/{student_id}",
        {"exam_not_found": 404},
        resource={"type": "exam", "id": str(selected_exam_id)},
    )
    enrolled = enrollment.get("enrolled")
    if not isinstance(enrolled, bool):
        raise DeliveryValidationError("admin_unavailable", 503)
    if not enrolled:
        raise DeliveryValidationError("student_not_enrolled", 422)

    try:
        starts_at = datetime.fromisoformat(enrollment["exam_date"])
        closes_at = datetime.fromisoformat(enrollment["close_attendance_date"])
        if starts_at.utcoffset() is None or closes_at.utcoffset() is None or starts_at >= closes_at:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise DeliveryValidationError("admin_unavailable", 503)

    sheet = read_admin_data(f"{exam_path}/sheets/{sheet_id}", {
        "exam_not_found": 404,
        "sheet_not_found": 404,
        "sheet_exam_mismatch": 422,
        "sheet_course_mismatch": 422,
        "printing_unavailable": 503,
    }, resource={"type": "sheet", "id": str(sheet_id)})
    course_id = parse_wire_id(sheet.get("course_id"))
    if sheet.get("exam_id") != exam_id or sheet.get("sheet_id") != str(sheet_id) or course_id is None:
        raise DeliveryValidationError("admin_unavailable", 503)
    if course_id != qr_course_id:
        raise DeliveryValidationError("sheet_course_mismatch", 422)

    return StudentExamAttendance(
        exam_id=selected_exam_id, student_id=student_id, sheet_id=sheet_id,
        civil_id_number=civil_id_number,
    ), starts_at, closes_at


def save_attendance(attendance, starts_at, closes_at):
    """Persist a validated delivery and return its status and stored record."""
    statement = insert(StudentExamAttendance).values(
        exam_id=attendance.exam_id,
        student_id=attendance.student_id,
        sheet_id=attendance.sheet_id,
        civil_id_number=attendance.civil_id_number,
    ).on_conflict_do_nothing()

    with Session.begin() as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        stored = session.get(StudentExamAttendance, (attendance.exam_id, attendance.student_id))
        if stored is not None and stored.sheet_id == attendance.sheet_id:
            return 200, stored
        now = datetime.now(timezone.utc)
        if now < starts_at:
            raise DeliveryValidationError("attendance_not_started", 409)
        if now >= closes_at:
            raise DeliveryValidationError("attendance_closed", 409)
        result = session.execute(statement)
        stored = session.get(StudentExamAttendance, (attendance.exam_id, attendance.student_id))
        if stored is None:
            raise DeliveryValidationError("sheet_already_assigned", 409)
        if stored.sheet_id != attendance.sheet_id:
            raise DeliveryValidationError("student_already_has_sheet", 409)
        return (201 if result.rowcount == 1 else 200), stored


def proxy_access_error():
    secret = app.config["EXAM_PRESENCE_PROXY_SECRET"]
    if not secret:
        response = jsonify(error="presence_unavailable")
        response.headers["Cache-Control"] = "no-store"
        return response, 503
    authorization = request.headers.get("Authorization", "")
    if not compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
        response = jsonify(error="forbidden")
        response.headers["Cache-Control"] = "no-store"
        return response, 403


def load_exam_options():
    secret = app.config["EXAM_PRESENCE_PROXY_SECRET"]
    if not secret:
        raise ValueError("exam_list_unavailable")
    admin_url = app.config["ADMIN_URL"].rstrip("/")
    record_service_event("admin", "GET", "/internal/exams")
    status, rows = request_json(f"{admin_url}/internal/exams", {200}, headers={"Authorization": f"Bearer {secret}"})
    if status != 200 or not isinstance(rows, list):
        raise ValueError("exam_list_unavailable")

    options = []
    for exam in rows:
        if not isinstance(exam, dict):
            raise ValueError("exam_list_unavailable")
        exam_id = exam.get("exam_id")
        course_id = exam.get("course_id")
        course_name = exam.get("course_name")
        if parse_wire_id(exam_id) is None or parse_wire_id(course_id) is None:
            raise ValueError("exam_list_unavailable")
        if not isinstance(course_name, str) or not course_name.strip():
            raise ValueError("exam_list_unavailable")
        exam_date = exam.get("exam_date")
        if not isinstance(exam_date, str):
            raise ValueError("exam_list_unavailable")
        starts_at = datetime.fromisoformat(exam_date)
        if starts_at.utcoffset() is None:
            raise ValueError("exam_list_unavailable")
        options.append({
            "exam_id": exam_id, "course_id": course_id,
            "label": f"{course_name} · {starts_at:%d/%m/%Y} às {starts_at:%H:%M}",
        })
    return options


@app.get("/")
def index():
    if error := proxy_access_error():
        response, status = error
        message = ("É necessária uma autorização válida do Proxy." if status == 403
                   else "Falta configurar a ligação autenticada ao Proxy.")
        response.set_data(render_template("authorizationError.html", message=message))
        response.mimetype = "text/html"
        return response, status

    portal_prefix = request.script_root.removesuffix("/exam-presence")
    can_switch_role = request.headers.get("X-Portal-Can-Switch-Role") == "1"
    try:
        exams = load_exam_options()
    except ValueError:
        return render_template(
            "presence.html", portal_prefix=portal_prefix, can_switch_role=can_switch_role,
            error="Não foi possível carregar os exames. Tenta novamente.",
        ), 503
    return render_template(
        "presence.html", portal_prefix=portal_prefix, can_switch_role=can_switch_role, exams=exams,
    )


@app.post("/api/presences")
def register_presence():
    if error := proxy_access_error():
        return error

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.keys() != {"exam_id", "civil_id_number", "qr"}:
        return jsonify(error="invalid_request"), 400

    try:
        delivery, starts_at, closes_at = validate_delivery(payload["exam_id"], payload["civil_id_number"], payload["qr"])
        status, attendance = save_attendance(delivery, starts_at, closes_at)
    except DeliveryValidationError as error:
        return jsonify(error=error.code), error.status
    except OperationalError:
        return jsonify(error="attendance_unavailable"), 503

    response = jsonify(
        exam_id=str(attendance.exam_id),
        student_id=str(attendance.student_id),
        sheet_id=str(attendance.sheet_id),
        registered_at=attendance.registered_at.replace(tzinfo=timezone.utc).isoformat(),
    )
    response.headers["Cache-Control"] = "no-store"
    return response, status


@app.get("/internal/exams/<int:exam_id>/delivered-sheets")
def delivered_sheets(exam_id):
    if error := proxy_access_error():
        return error
    if not 0 < exam_id <= MAX_IDENTIFIER or request.get_data():
        return jsonify(error="invalid_request"), 400
    with Session.begin() as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        sheets = session.scalars(select(StudentExamAttendance.sheet_id).where(
            StudentExamAttendance.exam_id == exam_id,
        ).order_by(StudentExamAttendance.sheet_id)).all()
    response = jsonify(sheet_ids=[str(sheet_id) for sheet_id in sheets])
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/internal/exams/presence-stats")
@app.get("/internal/exams/<int:exam_id>/presence-stats")
def presence_stats(exam_id=None):
    if error := proxy_access_error():
        return error
    if (exam_id is not None and not 0 < exam_id <= MAX_IDENTIFIER) or request.args or request.get_data():
        return jsonify(error="invalid_request"), 400

    with Session() as session:
        if exam_id is None:
            rows = session.execute(select(StudentExamAttendance.exam_id, func.count()).group_by(StudentExamAttendance.exam_id)).all()
            response = jsonify({str(identifier): {"present_count": count} for identifier, count in rows})
            response.headers["Cache-Control"] = "no-store"
            return response
        present_count = session.scalar(
            select(func.count()).select_from(StudentExamAttendance).where(
                StudentExamAttendance.exam_id == exam_id,
            )
        )
    response = jsonify(present_count=present_count)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get(
    "/internal/exams/<int(signed=True):exam_id>/students/"
    "<int(signed=True):student_id>/presence"
)
def get_internal_presence(exam_id, student_id):
    if error := proxy_access_error():
        return error

    if not all(1 <= identifier <= MAX_IDENTIFIER for identifier in (exam_id, student_id)):
        response = jsonify(error="invalid_request")
        response.headers["Cache-Control"] = "no-store"
        return response, 400

    with Session() as session:
        attendance = session.get(StudentExamAttendance, (exam_id, student_id))
    if attendance is None:
        response = jsonify(error="presence_not_found")
        response.headers["Cache-Control"] = "no-store"
        return response, 404

    response = jsonify(sheet_id=str(attendance.sheet_id))
    response.headers["Cache-Control"] = "no-store"
    return response


if __name__ == "__main__":
    app.run(host=os.environ.get("EXAM_PRESENCE_HOST", "127.0.0.1"), port=5005)
