import json
import os
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path
from secrets import compare_digest, token_hex, token_urlsafe
from tempfile import NamedTemporaryFile, gettempdir
from time import time
from urllib.error import HTTPError
from urllib.parse import quote_from_bytes, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from flask import (
    Flask, abort, g, has_request_context, jsonify, make_response, redirect,
    render_template, request, url_for,
)
from itsdangerous import URLSafeTimedSerializer
from sqlalchemy import create_engine, delete, inspect, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from werkzeug.exceptions import HTTPException as HTTPResponseError

if __package__:
    from .proxy_data import Base, ProxySession
else:
    from proxy_data import Base, ProxySession


def load_proxy_secret(setting, service_url, key_name):
    configured_secret = os.environ.get(setting)
    if configured_secret:
        return configured_secret
    if urlsplit(service_url).hostname not in {"127.0.0.1", "localhost", "::1"}:
        return None

    workspace = os.path.normcase(str(Path(__file__).resolve().parents[1]))
    workspace_id = sha256(workspace.encode()).hexdigest()[:24]
    directory = Path(gettempdir()) / f"adint-{workspace_id}"
    secret_file = directory / key_name
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        if not secret_file.exists():
            # Publish the full key atomically when multiple Proxy processes start.
            with NamedTemporaryFile(mode="w", encoding="ascii", dir=directory, delete=False) as temporary:
                temporary.write(token_hex(32))
            temporary_path = Path(temporary.name)
            try:
                os.link(temporary_path, secret_file)
            except FileExistsError:
                pass
            finally:
                temporary_path.unlink()
        return secret_file.read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeError):
        return None


app = Flask(__name__)

DATABASE_FILE = Path(__file__).resolve().with_name("proxy.sqlite")
app.config.from_mapping(
    DATABASE_URL=os.environ.get("PROXY_DATABASE_URL", f"sqlite:///{DATABASE_FILE.as_posix()}"),
    USER_SERVICE_URL=os.environ.get("PROXY_USER_SERVICE_URL", "http://127.0.0.1:5001"),
    ADMIN_SERVICE_URL=os.environ.get("PROXY_ADMIN_SERVICE_URL", "http://127.0.0.1:5002"),
    PRINTING_SERVICE_URL=os.environ.get("PROXY_PRINTING_SERVICE_URL", "http://127.0.0.1:5003"),
    CORRECTION_SERVICE_URL=os.environ.get("PROXY_CORRECTION_SERVICE_URL", "http://127.0.0.1:5004"),
    EXAM_PRESENCE_SERVICE_URL=os.environ.get("PROXY_EXAM_PRESENCE_SERVICE_URL", "http://127.0.0.1:5005"),
    EXAM_PRESENCE_PROXY_SECRET=os.environ.get("EXAM_PRESENCE_PROXY_SECRET"),
    GRADES_SERVICE_URL=os.environ.get("PROXY_GRADES_SERVICE_URL", "http://127.0.0.1:5006"),
    LOG_SERVICE_URL=os.environ.get("LOG_SERVICE_URL", "http://127.0.0.1:5007"),
    LOG_SERVICE_SECRET=os.environ.get("LOG_SERVICE_SECRET"),
    SCAN_UPLOAD_TIMEOUT_SECONDS=int(os.environ.get("PROXY_SCAN_UPLOAD_TIMEOUT_SECONDS", "120")),
    SESSION_COOKIE_NAME="proxy_session",
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_TTL_SECONDS=int(os.environ.get("PROXY_SESSION_TTL_SECONDS", "1800")),
)
for service in ("ADMIN", "CORRECTION", "EXAM_PRESENCE", "GRADES", "USER"):
    setting = f"{service}_PROXY_SECRET"
    app.config[setting] = load_proxy_secret(
        setting, app.config[f"{service}_SERVICE_URL"], f"{service.lower()}-proxy.key",
    )
if app.config["SESSION_TTL_SECONDS"] <= 0:
    raise ValueError("PROXY_SESSION_TTL_SECONDS must be a positive integer.")
if app.config["SCAN_UPLOAD_TIMEOUT_SECONDS"] <= 0:
    raise ValueError("PROXY_SCAN_UPLOAD_TIMEOUT_SECONDS must be a positive integer.")

SCAN_UPLOAD_LIMIT_MB = 50
STUDENT_EXAMS_TOKEN_SALT = "admin.student-exams"
STUDENT_RESULTS_TOKEN_SALT = "grades.student-results"
CORRECTION_ADMIN_TOKEN_SALT = "correction.administrator"
PROFESSOR_TOKEN_SALTS = {
    "list_pending_answers": "correction.pending-answers",
    "list_corrected_answers": "correction.corrected-answers",
    "view_answer_page": "correction.answer-page",
    "correct_answer": "correction.grade-answer",
    "answer_correction_success": "correction.grade-answer",
    "list_review_answers": "correction.review-answers",
    "view_review_answer_page": "correction.review-answer-page",
    "correct_review_answer": "correction.review-grade-answer",
    "review_answer_success": "correction.review-grade-answer",
}
INTERNAL_CLIENTS = {
    "list_user_courses": ("admin", "ADMIN_PROXY_SECRET"),
    "list_user_students": ("admin", "ADMIN_PROXY_SECRET"),
    "lookup_student_eligibility": ("admin", "ADMIN_PROXY_SECRET"),
    "resolve_student": ("exam_presence", "EXAM_PRESENCE_PROXY_SECRET"),
    "list_user_professors": ("correction", "CORRECTION_PROXY_SECRET"),
}

engine = create_engine(app.config["DATABASE_URL"])


def initialize_database(database_engine):
    with database_engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        Base.metadata.create_all(connection)
        columns = inspect(connection).get_columns("proxy_sessions")
        if not any(column["name"] == "expires_at" for column in columns):
            connection.exec_driver_sql(
                "ALTER TABLE proxy_sessions ADD COLUMN expires_at BIGINT NOT NULL DEFAULT 0"
            )
            # Sessions from the previous version have no creation time.
            connection.execute(update(ProxySession).values(
                expires_at=int(time()) + app.config["SESSION_TTL_SECONDS"],
            ))


initialize_database(engine)
Session = sessionmaker(bind=engine)


def record_proxy_event(client, server, method, path, *, user_id=None):
    secret = app.config["LOG_SERVICE_SECRET"]
    if not secret:
        app.logger.warning("F02 event was not recorded: LOG_SERVICE_SECRET is not configured.")
        return

    payload = {
        "client": client,
        "server": server,
        "endpoint": {"method": method, "path": urlsplit(path).path},
        "user_id": str(user_id) if user_id is not None else None,
        "resource": None,
    }
    log_request = Request(
        f"{app.config['LOG_SERVICE_URL'].rstrip('/')}/internal/events",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    log_request.add_unredirected_header("Authorization", f"Bearer {secret}")
    try:
        with urlopen(log_request, timeout=5) as response:
            if response.status != 201:
                app.logger.warning("F02 event was not recorded (Log returned %s).", response.status)
                return
            result = json.load(response)
            event_id = result.get("event_id") if isinstance(result, dict) else None
            if not isinstance(event_id, str) or not event_id.isdecimal():
                app.logger.warning("F02 event was not recorded (invalid Log response).")
    except HTTPError as error:
        error.close()
        app.logger.warning("F02 event was not recorded (Log returned %s).", error.code)
    except (OSError, ValueError, UnicodeError, HTTPException):
        app.logger.warning("F02 event could not reach the Log Service.")


def request_log_user_id():
    if has_request_context():
        return getattr(g, "proxy_log_user_id", None)
    return None


AUTH_ERRORS = {
    400: "Indica um identificador e uma palavra-passe válidos.",
    401: "Identificador ou palavra-passe incorretos.",
    503: "O serviço de utilizadores está indisponível. Tenta novamente.",
}

PORTAL_ROLES = {
    "Administrator": {
        "label": "Administrador",
        "links": (
            ("Exames agendados", "list_exams"),
            ("Agendar exames", "schedule_exam"),
            ("Inscrições de alunos", "list_enrollments"),
            ("Cadernos de resolução", "list_printed_exams"),
            ("Atribuir professores à correção", "assign_corrections"),
            ("Pedidos de revisão", "list_review_requests"),
            ("Carregar digitalizações", "upload_scan"),
            ("Digitalizações e correções", "list_scans"),
        ),
        "operations": (
            "Inscrever alunos",
            "Pedir a impressão de cadernos",
            "Consultar estatísticas dos exames",
        ),
    },
    "Professor": {
        "label": "Professor",
        "links": (
            ("Respostas por corrigir", "list_pending_answers"),
            ("Respostas corrigidas", "list_corrected_answers"),
            ("Revisões por corrigir", "list_review_answers"),
        ),
    },
    "Exam invigilator": {
        "label": "Vigilante",
    },
    "Student": {
        "label": "Aluno",
    },
}

ROLE_HOME_ENDPOINTS = {
    "Exam invigilator": "exam_presence",
    "Student": "student_exams",
}

PORTAL_OPERATIONS = {
    "admin_home": ("/admin/", ("GET",), ("Administrator",)),
    "schedule_exam": ("/admin/exams/schedule", ("GET", "POST"), ("Administrator",)),
    "list_exams": ("/admin/exams", ("GET",), ("Administrator",)),
    "exams_success": ("/admin/exams/success", ("GET",), ("Administrator",)),
    "enroll_students": ("/admin/exams/<int:exam_id>/enroll", ("GET", "POST"), ("Administrator",)),
    "enrollments_success": ("/admin/enrollments/success", ("GET",), ("Administrator",)),
    "order_printing": ("/admin/exams/<int:exam_id>/order-printing", ("POST",), ("Administrator",)),
    "printing_order_success": ("/admin/exams/printing/success", ("GET",), ("Administrator",)),
    "exam_statistics": ("/admin/dashboard", ("GET",), ("Administrator",)),
    "list_enrollments": ("/admin/enrollments", ("GET",), ("Administrator",)),
    "list_printed_exams": ("/printing/exams", ("GET",), ("Administrator",)),
    "view_printed_exam": ("/printing/exams/<int:exam_id>/pdf", ("GET",), ("Administrator",)),
    "save_printed_exam": ("/printing/exams/<int:exam_id>/pdf/save", ("POST",), ("Administrator",)),
    "save_pdf_success": ("/printing/exams/pdf/saved", ("GET",), ("Administrator",)),
    "exam_presence": ("/exam-presence/", ("GET",), ("Exam invigilator",)),
    "register_presence": ("/exam-presence/api/presences", ("POST",), ("Exam invigilator",)),
    "correction_home": ("/correction/", ("GET",), ("Administrator",)),
    "retry_grades": ("/correction/grades/retry", ("POST",), ("Administrator",)),
    "assign_corrections": ("/correction/assignments", ("GET", "POST"), ("Administrator",)),
    "assignments_success": ("/correction/assignments/success", ("GET",), ("Administrator",)),
    "schedule_results_publication": ("/correction/results/publication", ("POST",), ("Administrator",)),
    "list_review_requests": ("/correction/reviews", ("GET", "POST"), ("Administrator",)),
    "upload_scan": ("/correction/scans/upload", ("GET", "POST"), ("Administrator",)),
    "list_scans": ("/correction/scans", ("GET",), ("Administrator",)),
    "confirm_scan_review": ("/correction/scans/<int:scan_id>/confirm-review", ("POST",), ("Administrator",)),
    "scans_success": ("/correction/scans/success", ("GET",), ("Administrator",)),
    "view_original_scan": ("/correction/scans/<int:scan_id>/original.pdf", ("GET",), ("Administrator",)),
    "scan_validation_csv": ("/correction/scans/<int:scan_id>/validation.csv", ("GET",), ("Administrator",)),
    "list_pending_answers": ("/correction/answers", ("GET",), ("Professor",)),
    "list_corrected_answers": ("/correction/answers/corrected", ("GET",), ("Professor",)),
    "correct_answer": ("/correction/answers/<int:answer_id>/correct", ("GET", "POST"), ("Professor",)),
    "answer_correction_success": ("/correction/answers/<int:answer_id>/correct/success", ("GET",), ("Professor",)),
    "view_answer_page": ("/correction/answers/<int:answer_id>/page.<any(pdf,png):extension>", ("GET",), ("Professor",)),
    "list_review_answers": ("/correction/review-answers", ("GET",), ("Professor",)),
    "correct_review_answer": ("/correction/review-answers/<int:review_id>/correct", ("GET", "POST"), ("Professor",)),
    "review_answer_success": ("/correction/review-answers/<int:review_id>/correct/success", ("GET",), ("Professor",)),
    "view_review_answer_page": ("/correction/review-answers/<int:review_id>/page.<any(pdf,png):extension>", ("GET",), ("Professor",)),
    "student_exams": ("/my-exams", ("GET",), ("Student",)),
    "list_results": ("/grades/results", ("GET",), ("Student",)),
    "view_resolution": ("/grades/results/<int:exam_id>/resolution.pdf", ("GET",), ("Student",)),
    "request_review": ("/grades/results/<int:exam_id>/review", ("POST",), ("Student",)),
}

FORWARDED_ROUTES = {
    "admin_home": ("admin", "/"),
    "schedule_exam": ("admin", "/exams/schedule"),
    "list_exams": ("admin", "/exams"),
    "exams_success": ("admin", "/exams/success"),
    "enroll_students": ("admin", "/exams/{exam_id}/enroll"),
    "list_enrollments": ("admin", "/enrollments"),
    "student_exams": ("admin", "/internal/student-exams"),
    "enrollments_success": ("admin", "/enrollments/success"),
    "order_printing": ("admin", "/exams/{exam_id}/order-printing"),
    "printing_order_success": ("admin", "/exams/printing/success"),
    "list_printed_exams": ("printing", "/exams"),
    "view_printed_exam": ("printing", "/exams/{exam_id}/pdf"),
    "save_printed_exam": ("printing", "/exams/{exam_id}/pdf/save"),
    "save_pdf_success": ("printing", "/exams/pdf/saved"),
    "exam_presence": ("exam-presence", "/"),
    "register_presence": ("exam-presence", "/api/presences"),
    "correction_home": ("correction", "/"),
    "retry_grades": ("correction", "/grades/retry"),
    "assign_corrections": ("correction", "/assignments"),
    "assignments_success": ("correction", "/assignments/success"),
    "schedule_results_publication": ("correction", "/results/publication"),
    "list_review_requests": ("correction", "/reviews"),
    "upload_scan": ("correction", "/scans/upload"),
    "list_scans": ("correction", "/scans"),
    "confirm_scan_review": ("correction", "/scans/{scan_id}/confirm-review"),
    "scans_success": ("correction", "/scans/success"),
    "view_original_scan": ("correction", "/scans/{scan_id}/original.pdf"),
    "scan_validation_csv": ("correction", "/scans/{scan_id}/validation.csv"),
    "list_pending_answers": ("correction", "/answers"),
    "list_corrected_answers": ("correction", "/answers/corrected"),
    "view_answer_page": ("correction", "/answers/{answer_id}/page.{extension}"),
    "correct_answer": ("correction", "/answers/{answer_id}/correct"),
    "answer_correction_success": ("correction", "/answers/{answer_id}/correct/success"),
    "list_review_answers": ("correction", "/review-answers"),
    "correct_review_answer": ("correction", "/review-answers/{review_id}/correct"),
    "review_answer_success": ("correction", "/review-answers/{review_id}/correct/success"),
    "view_review_answer_page": ("correction", "/review-answers/{review_id}/page.{extension}"),
    "list_results": ("grades", "/results"),
    "view_resolution": ("grades", "/results/{exam_id}/resolution.pdf"),
    "request_review": ("grades", "/results/{exam_id}/review"),
}

SERVICE_CONFIRMATIONS = {
    "schedule_exam": "exams_success",
    "enroll_students": "enrollments_success",
    "order_printing": "printing_order_success",
    "save_printed_exam": "save_pdf_success",
    "assign_corrections": "assignments_success",
    "schedule_results_publication": "assign_corrections",
    "list_review_requests": "list_review_requests",
    "confirm_scan_review": "list_scans",
    "request_review": "list_results",
    "correct_review_answer": ("list_review_answers", "review_answer_success"),
    "upload_scan": "scans_success",
    "correct_answer": "answer_correction_success",
    "retry_grades": "correction_home",
}

FILE_ENDPOINTS = {
    "view_printed_exam", "view_original_scan", "view_answer_page",
    "view_resolution", "scan_validation_csv",
}


def authenticate(user_service_url, user_id, password):
    if not user_id.isascii() or not user_id.isdecimal() or not password:
        return 400, None
    try:
        account_id = int(user_id)
    except ValueError:
        return 400, None
    if not 0 < account_id <= 2**63 - 1:
        return 400, None

    canonical_id = str(account_id)
    credentials = json.dumps({"user_id": canonical_id, "password": password}).encode("utf-8")
    try:
        auth_request = Request(
            f"{user_service_url.rstrip('/')}/internal/authenticate",
            data=credentials,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        record_proxy_event("proxy", "user", "POST", auth_request.full_url)
        with urlopen(auth_request, timeout=5) as response:
            if response.status != 200:
                return 503, None
            identity = json.load(response)
    except HTTPError as error:
        error.close()
        return (error.code if error.code in (400, 401) else 503), None
    except (OSError, ValueError, HTTPException):
        return 503, None

    if not isinstance(identity, dict) or identity.get("user_id") != canonical_id:
        return 503, None
    roles = identity.get("roles")
    if not isinstance(roles, list) or any(not isinstance(role, str) or not role.strip() for role in roles):
        return 503, None
    return 200, identity


def hash_session_token(token):
    return sha256(token.encode("utf-8")).hexdigest()


def clear_session_cookie(response):
    response.delete_cookie(
        app.config["SESSION_COOKIE_NAME"],
        httponly=app.config["SESSION_COOKIE_HTTPONLY"],
        secure=app.config["SESSION_COOKIE_SECURE"],
        samesite=app.config["SESSION_COOKIE_SAMESITE"],
    )
    return response


def get_current_session(database, now=None):
    token = request.cookies.get(app.config["SESSION_COOKIE_NAME"])
    if not token:
        return None
    token_hash = hash_session_token(token)
    user_session = database.get(ProxySession, token_hash)
    if now is None:
        now = getattr(g, "proxy_session_check_time", None) if has_request_context() else None
    if now is None:
        now = int(time())
    if user_session is not None and user_session.expires_at <= now:
        database.execute(delete(ProxySession).where(ProxySession.token_hash == token_hash))
        return None
    return user_session


def incoming_client():
    internal_client = INTERNAL_CLIENTS.get(request.endpoint)
    if internal_client is None:
        return "browser"
    client, secret_setting = internal_client
    secret = app.config[secret_setting]
    authorization = request.headers.get("Authorization", "")
    if secret and compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
        return client
    return "unknown"


@app.before_request
def log_incoming_request():
    user_id = None
    if request.endpoint is not None and request.cookies.get(app.config["SESSION_COOKIE_NAME"]):
        session_check_time = int(time())
        g.proxy_session_check_time = session_check_time
        try:
            with Session.begin() as database:
                user_session = get_current_session(database, now=session_check_time)
                if user_session is not None:
                    user_id = str(user_session.user_id)
        except SQLAlchemyError:
            app.logger.warning("F02 event actor could not be resolved from the Proxy session.")

    g.proxy_log_user_id = user_id
    record_proxy_event(incoming_client(), "proxy", request.method, request.path, user_id=user_id)


def redirect_to_login(code=302):
    response = redirect(url_for("login"), code=code)
    if request.cookies.get(app.config["SESSION_COOKIE_NAME"]):
        return clear_session_cookie(response)
    return response


def role_home_url(role):
    return url_for(ROLE_HOME_ENDPOINTS.get(role, "index"))


@app.get("/")
def index():
    with Session.begin() as database:
        user_session = get_current_session(database)
        if user_session is None:
            return redirect_to_login()
        available_roles = {
            role: portal for role, portal in PORTAL_ROLES.items() if role in user_session.roles
        }
        active_menu = available_roles.get(user_session.active_role)
        can_switch_role = len(available_roles) > 1
        choosing_role = can_switch_role and (active_menu is None or request.args.get("choose_role") == "1")
        if user_session.active_role in ROLE_HOME_ENDPOINTS and not choosing_role:
            response = redirect(role_home_url(user_session.active_role))
            response.headers["Cache-Control"] = "no-store"
            return response
        response = make_response(render_template(
            "home.html",
            user_id=str(user_session.user_id),
            available_roles=available_roles,
            active_menu=active_menu,
            can_switch_role=can_switch_role,
            choosing_role=choosing_role,
        ))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method != "POST":
        return render_template("login.html")

    user_id = request.form.get("user_id", "")
    password = request.form.get("password", "")
    status, identity = authenticate(app.config["USER_SERVICE_URL"], user_id, password)
    if status != 200:
        return render_template("login.html", user_id=user_id, error=AUTH_ERRORS[status]), status

    token = token_urlsafe(32)
    cookie_name = app.config["SESSION_COOKIE_NAME"]
    previous_token = request.cookies.get(cookie_name)
    roles = identity["roles"]
    active_role = roles[0] if len(roles) == 1 else None
    now = int(time())
    lifetime = app.config["SESSION_TTL_SECONDS"]
    with Session.begin() as database:
        database.execute(delete(ProxySession).where(ProxySession.expires_at <= now))
        if previous_token:
            database.execute(delete(ProxySession).where(
                ProxySession.token_hash == hash_session_token(previous_token),
            ))
        database.add(ProxySession(
            token_hash=hash_session_token(token),
            user_id=int(identity["user_id"]),
            roles=roles,
            active_role=active_role,
            expires_at=now + lifetime,
        ))

    response = redirect(role_home_url(active_role), code=303)
    response.set_cookie(
        cookie_name, token,
        max_age=lifetime,
        httponly=app.config["SESSION_COOKIE_HTTPONLY"],
        secure=app.config["SESSION_COOKIE_SECURE"],
        samesite=app.config["SESSION_COOKIE_SAMESITE"],
    )
    return response


@app.post("/session/role")
def select_role():
    requested_role = request.form.get("role")
    with Session.begin() as database:
        user_session = get_current_session(database)
        if user_session is None:
            return redirect_to_login(code=303)
        if requested_role not in user_session.roles:
            abort(403)

        result = database.execute(update(ProxySession).where(
            ProxySession.token_hash == user_session.token_hash,
            ProxySession.expires_at > int(time()),
        ).values(active_role=requested_role))
        if result.rowcount == 0:
            return redirect_to_login(code=303)
    return redirect(role_home_url(requested_role), code=303)


@app.post("/logout")
def logout():
    token = request.cookies.get(app.config["SESSION_COOKIE_NAME"])
    if token:
        with Session.begin() as database:
            database.execute(delete(ProxySession).where(
                ProxySession.token_hash == hash_session_token(token),
            ))
    return clear_session_cookie(redirect(url_for("login"), code=303))


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


service_http = build_opener(NoRedirects())


def open_service_request(server, outgoing_request, *, timeout):
    record_proxy_event(
        "proxy", server.replace("-", "_"), outgoing_request.get_method(), outgoing_request.full_url,
        user_id=request_log_user_id(),
    )
    return service_http.open(outgoing_request, timeout=timeout)


def admin_user_lookup_error():
    admin_secret = app.config["ADMIN_PROXY_SECRET"]
    user_secret = app.config["USER_PROXY_SECRET"]
    if not admin_secret or not user_secret:
        return jsonify(error="lookup_unavailable"), 503
    authorization = request.headers.get("Authorization", "")
    if not compare_digest(authorization.encode(), f"Bearer {admin_secret}".encode()):
        return jsonify(error="forbidden"), 403


@app.get("/internal/user/courses")
def list_user_courses():
    if error := admin_user_lookup_error():
        return error

    user_secret = app.config["USER_PROXY_SECRET"]
    user_url = app.config["USER_SERVICE_URL"].rstrip("/")
    try:
        lookup = Request(f"{user_url}/internal/courses", headers={
            "Authorization": f"Bearer {user_secret}", "Accept": "application/json",
        })
        with open_service_request("user", lookup, timeout=5) as response:
            courses = json.load(response)
    except HTTPError as error:
        error.close()
        return jsonify(error="lookup_unavailable"), 503
    except (OSError, ValueError, HTTPException):
        return jsonify(error="lookup_unavailable"), 503

    if not isinstance(courses, list) or any(
        not isinstance(course, dict) or course.keys() != {"course_id", "course_name"}
        for course in courses
    ):
        return jsonify(error="lookup_unavailable"), 503
    return jsonify(courses)


@app.post("/internal/user/students/resolve")
def resolve_student():
    exam_presence_secret = app.config["EXAM_PRESENCE_PROXY_SECRET"]
    if not exam_presence_secret:
        return jsonify(error="lookup_unavailable"), 503
    authorization = request.headers.get("Authorization", "")
    if not compare_digest(authorization.encode(), f"Bearer {exam_presence_secret}".encode()):
        return jsonify(error="forbidden"), 403

    payload = request.get_json(silent=True)
    if (
        not isinstance(payload, dict)
        or payload.keys() != {"civil_id_number"}
        or not isinstance(payload["civil_id_number"], str)
    ):
        return jsonify(error="invalid_request"), 400

    user_secret = app.config["USER_PROXY_SECRET"]
    if not user_secret:
        return jsonify(error="lookup_unavailable"), 503

    user_url = app.config["USER_SERVICE_URL"].rstrip("/")
    try:
        lookup_request = Request(
            f"{user_url}/internal/students/resolve",
            data=json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {user_secret}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            response = open_service_request("user", lookup_request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            status = response.status
            if status not in (200, 400, 404):
                return jsonify(error="lookup_unavailable"), 503
            identity = json.load(response)
    except (OSError, ValueError, HTTPException):
        return jsonify(error="lookup_unavailable"), 503

    if status != 200:
        error_code = {400: "invalid_request", 404: "student_not_found"}[status]
        if identity == {"error": error_code}:
            return jsonify(error=error_code), status
        return jsonify(error="lookup_unavailable"), 503

    student_id = identity.get("student_id") if isinstance(identity, dict) else None
    if (
        not isinstance(student_id, str)
        or not student_id.isascii()
        or not student_id.isdecimal()
        or student_id.startswith("0")
        or len(student_id) > 19
        or not 0 < int(student_id) <= 2**63 - 1
    ):
        return jsonify(error="lookup_unavailable"), 503
    return jsonify(student_id=student_id)


def canonical_wire_id(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        return None
    try:
        identifier = int(value)
    except ValueError:
        return None
    return str(identifier) if 0 < identifier <= 2**63 - 1 else None


@app.get("/internal/user/professors")
def list_user_professors():
    correction_secret = app.config["CORRECTION_PROXY_SECRET"]
    user_secret = app.config["USER_PROXY_SECRET"]
    if not correction_secret or not user_secret:
        return jsonify(error="lookup_unavailable"), 503
    authorization = request.headers.get("Authorization", "")
    if not compare_digest(authorization.encode(), f"Bearer {correction_secret}".encode()):
        return jsonify(error="forbidden"), 403

    course_ids = request.args.getlist("course_id")
    if len(course_ids) != 1 or len(request.args) != 1:
        return jsonify(error="invalid_request"), 400
    course_id = canonical_wire_id(course_ids[0])
    if course_id is None:
        return jsonify(error="invalid_request"), 400

    user_url = app.config["USER_SERVICE_URL"].rstrip("/")
    try:
        lookup = Request(f"{user_url}/internal/professors?course_id={course_id}", headers={
            "Authorization": f"Bearer {user_secret}", "Accept": "application/json",
        })
        with open_service_request("user", lookup, timeout=5) as response:
            if response.status != 200:
                return jsonify(error="lookup_unavailable"), 503
            professors = json.load(response)
    except HTTPError as error:
        error.close()
        return jsonify(error="lookup_unavailable"), 503
    except (OSError, ValueError, HTTPException):
        return jsonify(error="lookup_unavailable"), 503

    if not isinstance(professors, list) or any(
        not isinstance(row, dict)
        or row.keys() != {"professor_id", "name"}
        or not isinstance(row["professor_id"], str)
        or canonical_wire_id(row["professor_id"]) != row["professor_id"]
        or not isinstance(row["name"], str)
        or not row["name"].strip()
        for row in professors
    ):
        return jsonify(error="lookup_unavailable"), 503
    if len({row["professor_id"] for row in professors}) != len(professors):
        return jsonify(error="lookup_unavailable"), 503
    return jsonify(professors)


@app.get("/internal/user/students")
def list_user_students():
    if error := admin_user_lookup_error():
        return error

    course_ids = request.args.getlist("course_id")
    if len(course_ids) != 1 or len(request.args) != 1:
        return jsonify(error="invalid_request"), 400
    course_id = canonical_wire_id(course_ids[0])
    if course_id is None:
        return jsonify(error="invalid_request"), 400

    user_secret = app.config["USER_PROXY_SECRET"]
    user_url = app.config["USER_SERVICE_URL"].rstrip("/")
    lookup = Request(f"{user_url}/internal/students?course_id={course_id}", headers={
        "Authorization": f"Bearer {user_secret}", "Accept": "application/json",
    })
    try:
        with open_service_request("user", lookup, timeout=5) as response:
            if response.status != 200:
                return jsonify(error="lookup_unavailable"), 503
            student_ids = json.load(response)
    except HTTPError as error:
        error.close()
        return jsonify(error="lookup_unavailable"), 503
    except (OSError, ValueError, HTTPException):
        return jsonify(error="lookup_unavailable"), 503

    if not isinstance(student_ids, list) or any(
        not isinstance(student_id, str) or canonical_wire_id(student_id) != student_id
        for student_id in student_ids
    ) or len(student_ids) != len(set(student_ids)):
        return jsonify(error="lookup_unavailable"), 503
    return jsonify(student_ids)


@app.post("/internal/user/eligibility")
def lookup_student_eligibility():
    if error := admin_user_lookup_error():
        return error

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.keys() != {"user_ids", "role", "course_id"}:
        return jsonify(error="invalid_request"), 400
    if payload["role"] == "Professor":
        return jsonify(error="forbidden"), 403
    if payload["role"] != "Student" or not isinstance(payload["user_ids"], list):
        return jsonify(error="invalid_request"), 400

    course_id = canonical_wire_id(payload["course_id"])
    user_ids = [canonical_wire_id(value) for value in payload["user_ids"]]
    if course_id is None or None in user_ids:
        return jsonify(error="invalid_request"), 400

    user_secret = app.config["USER_PROXY_SECRET"]
    user_url = app.config["USER_SERVICE_URL"].rstrip("/")
    try:
        lookup_request = Request(
            f"{user_url}/internal/users/eligibility",
            data=json.dumps({"user_ids": user_ids, "role": "Student", "course_id": course_id}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {user_secret}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            response = open_service_request("user", lookup_request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            status = response.status
            if status not in (200, 400):
                return jsonify(error="lookup_unavailable"), 503
            results = json.load(response)
    except (OSError, ValueError, HTTPException):
        return jsonify(error="lookup_unavailable"), 503

    if status == 400:
        if results == {"error": "invalid_request"}:
            return jsonify(results), 400
        return jsonify(error="lookup_unavailable"), 503

    if not isinstance(results, list) or len(results) != len(user_ids) or any(
        not isinstance(row, dict)
        or row.keys() != {"user_id", "status"}
        or row["user_id"] != user_id
        or row["status"] not in ("eligible", "unknown_user", "missing_role", "missing_course")
        for user_id, row in zip(user_ids, results)
    ):
        return jsonify(error="lookup_unavailable"), 503
    return jsonify(results)


def build_confirmation_redirect(upstream):
    confirmations = SERVICE_CONFIRMATIONS.get(request.endpoint)
    if confirmations is None or request.method != "POST" or upstream.status not in (302, 303):
        abort(502)

    if isinstance(confirmations, str):
        confirmations = (confirmations,)
    location, separator, query = upstream.headers.get("Location", "").partition("?")
    for confirmation in confirmations:
        route_values = {}
        if confirmation == "answer_correction_success":
            route_values["answer_id"] = request.view_args["answer_id"]
        elif confirmation == "review_answer_success":
            route_values["review_id"] = request.view_args["review_id"]
        confirmation_url = url_for(confirmation, **route_values)
        _, service_path = FORWARDED_ROUTES[confirmation]
        if location in (confirmation_url, service_path.format(**route_values)):
            return redirect(f"{confirmation_url}{separator}{query}", code=upstream.status)
    abort(502)


def stream_file(upstream):
    with upstream:
        while chunk := upstream.read(64 * 1024):
            yield chunk


def build_service_response(upstream):
    if 300 <= upstream.status < 400:
        with upstream:
            return build_confirmation_redirect(upstream)

    streaming_file = (
        request.endpoint in FILE_ENDPOINTS and request.method == "GET" and upstream.status in (200, 206)
    )
    if streaming_file:
        response = app.response_class(stream_file(upstream), status=upstream.status)
        response.call_on_close(upstream.close)
    else:
        with upstream:
            response = make_response(upstream.read(), upstream.status)

    response_headers = ["Content-Type", "Content-Language"]
    if request.endpoint in FILE_ENDPOINTS:
        response_headers.extend(("Content-Disposition", "Accept-Ranges", "Content-Range", "ETag", "Last-Modified"))
    if streaming_file or request.method == "HEAD":
        response_headers.append("Content-Length")
    for header in response_headers:
        if header in upstream.headers:
            response.headers[header] = upstream.headers[header]
    return response


def forward_service_request(service, path, *, signed_user_id=None, can_switch_role=False):
    service_key = service.upper().replace("-", "_")
    service_url = app.config[f"{service_key}_SERVICE_URL"].rstrip("/")
    if (
        request.query_string and request.endpoint not in PROFESSOR_TOKEN_SALTS
        and request.endpoint not in ("student_exams", "register_presence")
    ):
        query = quote_from_bytes(request.query_string, safe="!$&'()*+,/:;=?@%")
        path = f"{path}?{query}"
    headers = {"Accept": "text/html", "X-Forwarded-Prefix": f"{request.script_root}/{service}"}
    if service == "exam-presence":
        secret = app.config["EXAM_PRESENCE_PROXY_SECRET"]
        if not secret:
            abort(503)
        headers["Authorization"] = f"Bearer {secret}"
        if request.endpoint == "register_presence":
            headers["Accept"] = "application/json"
        elif can_switch_role:
            headers["X-Portal-Can-Switch-Role"] = "1"
    if signed_user_id is not None:
        if request.endpoint == "student_exams":
            secret = app.config["ADMIN_PROXY_SECRET"]
            salt = STUDENT_EXAMS_TOKEN_SALT
            missing_secret_message = "Não foi possível estabelecer a ligação autenticada ao serviço de administração."
        elif request.endpoint in ("list_results", "view_resolution", "request_review"):
            secret = app.config["GRADES_PROXY_SECRET"]
            salt = STUDENT_RESULTS_TOKEN_SALT
            missing_secret_message = "Não foi possível estabelecer a ligação autenticada ao serviço de notas."
        else:
            secret = app.config["CORRECTION_PROXY_SECRET"]
            salt = PROFESSOR_TOKEN_SALTS.get(request.endpoint, CORRECTION_ADMIN_TOKEN_SALT)
            missing_secret_message = "Falta configurar a ligação autenticada ao serviço de correção."
        if not secret:
            return render_template(
                "error.html", status=503, message=missing_secret_message,
            ), 503
        signer = URLSafeTimedSerializer(secret, salt=salt)
        headers["Authorization"] = f"Bearer {signer.dumps(str(signed_user_id))}"
    if request.endpoint in FILE_ENDPOINTS:
        if request.endpoint == "scan_validation_csv":
            headers["Accept"] = "text/csv"
        else:
            headers["Accept"] = "image/png" if request.view_args.get("extension") == "png" else "application/pdf"
        for header in ("Range", "If-Range"):
            if header in request.headers:
                headers[header] = request.headers[header]
    body = None
    # The assignment page can consult Admin and then User through the Proxy.
    timeout = {
        "assign_corrections": 12,
        "list_results": 30,
        "view_resolution": 20,
        "request_review": 15,
    }.get(request.endpoint, 5)
    if request.method == "POST":
        if request.endpoint == "upload_scan":
            # Match the Correction Service request limit before reading the PDF.
            request.max_content_length = SCAN_UPLOAD_LIMIT_MB * 1024 * 1024
            timeout = app.config["SCAN_UPLOAD_TIMEOUT_SECONDS"]
        elif request.endpoint == "order_printing":
            # Admin can make up to three XML-RPC calls with a 30-second timeout.
            timeout = 100
        elif request.endpoint == "register_presence":
            # Allow for identity, enrollment and sheet lookups before the SQLite write.
            timeout = 25
        elif request.endpoint == "enroll_students":
            # Let the Admin complete its eligibility lookup and return the form on failure.
            timeout = 15
        elif request.endpoint in ("correct_answer", "correct_review_answer"):
            # Correction checks the limit with Admin before sending the grade to Grades.
            timeout = 12
        elif request.endpoint == "retry_grades":
            # Allow the batch and the last grade delivery to finish.
            timeout = 25
        body = request.get_data()
        if request.content_type:
            headers["Content-Type"] = request.content_type

    try:
        upstream_request = Request(
            f"{service_url}{path}",
            data=body,
            method=request.method,
            headers=headers,
        )
        try:
            upstream = open_service_request(service, upstream_request, timeout=timeout)
        except HTTPError as error:
            upstream = error

        if request.endpoint == "student_exams" and upstream.status >= 400:
            with upstream:
                abort(503)
        response = build_service_response(upstream)
    except (OSError, ValueError, HTTPException):
        abort(503)

    response.headers["Cache-Control"] = "no-store"
    return response


def portal_operation(allowed_roles, **route_values):
    with Session.begin() as database:
        user_session = get_current_session(database)
        if user_session is None:
            if request.endpoint == "register_presence":
                response = make_response(jsonify(error="authentication_required"), 401)
                response.headers["Cache-Control"] = "no-store"
                return clear_session_cookie(response)
            return redirect_to_login(code=303 if request.method == "POST" else 302)
        if user_session.active_role not in allowed_roles or user_session.active_role not in user_session.roles:
            abort(403)
        user_id = user_session.user_id
        can_switch_role = request.endpoint == "exam_presence" and len(user_session.roles) > 1
    destination = FORWARDED_ROUTES.get(request.endpoint)
    if destination is not None:
        service, path = destination
        needs_signed_user = (
            service == "correction"
            or request.endpoint in ("student_exams", "list_results", "view_resolution", "request_review")
        )
        return forward_service_request(
            service, path.format(**route_values),
            signed_user_id=user_id if needs_signed_user else None,
            can_switch_role=can_switch_role,
        )
    abort(501)


for endpoint, (path, methods, allowed_roles) in PORTAL_OPERATIONS.items():
    app.add_url_rule(
        path, endpoint=endpoint, view_func=portal_operation, methods=methods,
        defaults={"allowed_roles": allowed_roles}, provide_automatic_options=False,
    )


@app.errorhandler(HTTPResponseError)
def http_error(error):
    if request.endpoint == "register_presence":
        error_code = {400: "invalid_request", 403: "forbidden"}.get(error.code, "presence_unavailable")
        response = jsonify(error=error_code)
        response.headers["Cache-Control"] = "no-store"
        return response, error.code
    response = error.get_response()
    service, _ = FORWARDED_ROUTES.get(request.endpoint, ("admin", None))
    service_label = {
        "admin": "administração",
        "printing": "impressão",
        "correction": "correção",
        "grades": "notas",
        "exam-presence": "presenças",
    }[service]
    messages = {
        400: "O pedido não é válido.",
        403: "A tua sessão não tem permissão para esta operação.",
        404: "A página pedida não foi encontrada.",
        405: "Método de pedido não permitido.",
        413: f"O carregamento da digitalização excede o limite de {SCAN_UPLOAD_LIMIT_MB} MB.",
        501: "Esta operação ainda não está disponível no portal.",
        502: f"O serviço de {service_label} devolveu uma resposta inesperada.",
        503: f"O serviço de {service_label} está indisponível. Tenta novamente.",
    }
    response.set_data(render_template(
        "error.html",
        status=error.code,
        message=messages.get(error.code, "Ocorreu um erro ao processar o pedido."),
    ))
    return response


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
