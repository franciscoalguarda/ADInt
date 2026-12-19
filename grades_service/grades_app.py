import json
import math
import os
import re
import sys
from datetime import datetime
from hashlib import sha256
from http.client import HTTPException as HTTPClientError
from io import BytesIO
from pathlib import Path
from secrets import compare_digest, token_hex
from tempfile import NamedTemporaryFile, gettempdir
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from flask import Flask, abort, g, jsonify, redirect, render_template, request, send_file, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from werkzeug.exceptions import HTTPException

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from log_service.log_client import current_actor, record_event
from log_service.local_credentials import load_local_secret, load_log_secret

if __package__:
    from .grades_data import Base, MAX_IDENTIFIER, QuestionGrade
else:
    from grades_data import Base, MAX_IDENTIFIER, QuestionGrade


REVISION_PATTERN = re.compile(r"[0-9]+")
IDENTIFIER_PATTERN = re.compile(r"[1-9][0-9]{0,18}")
STUDENT_RESULTS_TOKEN_SALT = "grades.student-results"
ADMIN_STUDENT_EXAMS_TOKEN_SALT = "admin.student-exams"


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, _req, _fp, _code, _msg, _headers, _newurl):
        return None


service_http = build_opener(NoRedirects())


class ServiceUnavailableError(RuntimeError):
    pass


def load_grades_secret():
    if configured_secret := os.environ.get("GRADES_CORRECTION_SECRET"):
        return configured_secret

    workspace = os.path.normcase(str(Path(__file__).resolve().parents[1]))
    workspace_id = sha256(workspace.encode()).hexdigest()[:24]
    directory = Path(gettempdir()) / f"adint-{workspace_id}"
    secret_file = directory / "grades-correction.key"
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        if not secret_file.exists():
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


def parse_wire_id(value):
    if isinstance(value, str) and IDENTIFIER_PATTERN.fullmatch(value):
        identifier = int(value)
        if identifier <= MAX_IDENTIFIER:
            return identifier
    return None


def request_service_response(url, *, headers, accept, method="GET", data=None):
    outgoing = Request(url, data=data, headers={"Accept": accept, **headers}, method=method)
    try:
        try:
            response = service_http.open(outgoing, timeout=8)
        except HTTPError as error:
            response = error
        with response:
            if response.url != url:
                return 503, None, b""
            return response.status, response.headers.get_content_type(), response.read()
    except (OSError, ValueError, HTTPClientError):
        return 503, None, b""


def request_service_json(url, *, headers):
    status, content_type, body = request_service_response(
        url, headers=headers, accept="application/json",
    )
    if status == 404:
        return status, None
    if status != 200 or content_type != "application/json":
        return 503, None
    try:
        return status, json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError):
        return 503, None


def sheet_grade_result(session, exam_id, sheet_id):
    rows = session.execute(
        select(
            QuestionGrade.question_number, QuestionGrade.grade, QuestionGrade.reviewed,
        ).where(
            QuestionGrade.exam_id == exam_id,
            QuestionGrade.sheet_id == sheet_id,
        )
    ).all()
    grades = {question_number: grade for question_number, grade, _ in rows}
    reviewed = bool(rows) and all(is_reviewed for _, _, is_reviewed in rows)
    missing_questions = [question for question in range(1, 5) if question not in grades]
    complete = not missing_questions
    try:
        total_grade = math.fsum(grades[question] for question in range(1, 5)) if complete else None
    except OverflowError as error:
        raise OverflowError("grade_total_overflow") from error
    if total_grade is not None and not math.isfinite(total_grade):
        raise OverflowError("grade_total_overflow")
    return {
        "exam_id": str(exam_id),
        "sheet_id": str(sheet_id),
        "status": "complete" if complete else "pending",
        "missing_questions": missing_questions,
        "total_grade": total_grade,
        "reviewed": complete and reviewed,
    }


def create_app(database_url=None):
    app = Flask(__name__)
    database_path = Path(__file__).resolve().with_name("grades.sqlite")
    admin_url = os.environ.get("GRADES_ADMIN_URL", "http://127.0.0.1:5002")
    exam_presence_url = os.environ.get(
        "GRADES_EXAM_PRESENCE_URL", "http://127.0.0.1:5005",
    )
    correction_url = os.environ.get(
        "GRADES_CORRECTION_URL", "http://127.0.0.1:5004",
    )
    grades_url = os.environ.get("GRADES_SERVICE_URL", "http://127.0.0.1:5006")
    app.config.update(
        DATABASE_URL=database_url or os.environ.get(
            "GRADES_DATABASE_URL", f"sqlite:///{database_path.as_posix()}"
        ),
        ADMIN_URL=admin_url,
        EXAM_PRESENCE_URL=exam_presence_url,
        CORRECTION_URL=correction_url,
        GRADES_PROXY_SECRET=load_local_secret(
            "GRADES_PROXY_SECRET", grades_url, "grades-proxy.key",
        ),
        ADMIN_PROXY_SECRET=load_local_secret(
            "ADMIN_PROXY_SECRET", admin_url, "admin-proxy.key",
        ),
        EXAM_PRESENCE_PROXY_SECRET=load_local_secret(
            "EXAM_PRESENCE_PROXY_SECRET",
            exam_presence_url,
            "exam-presence-proxy.key",
        ),
        GRADES_CORRECTION_SECRET=load_grades_secret(),
        LOG_SERVICE_URL=os.environ.get("LOG_SERVICE_URL", "http://127.0.0.1:5007"),
        LOG_SERVICE_SECRET=load_log_secret(),
    )
    engine = create_engine(
        app.config["DATABASE_URL"],
        connect_args={"check_same_thread": False, "timeout": 30}
        if app.config["DATABASE_URL"].startswith("sqlite") else {},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    app.extensions["grades_engine"] = engine
    app.extensions["grades_session_factory"] = Session

    def authenticated_student_id():
        secret = app.config["GRADES_PROXY_SECRET"]
        if not secret:
            abort(503)
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            abort(403)
        try:
            student_id = parse_wire_id(URLSafeTimedSerializer(
                secret, salt=STUDENT_RESULTS_TOKEN_SALT,
            ).loads(token, max_age=60))
        except BadData:
            abort(403)
        if student_id is None:
            abort(403)
        g.log_user_id = str(student_id)
        return student_id

    def log_request(server, method, url):
        record_event(app, "grades", server, method, url,
                     user_id=current_actor(app), opener=service_http.open)

    def load_student_enrollments(student_id):
        secret = app.config["ADMIN_PROXY_SECRET"]
        if not secret:
            raise ServiceUnavailableError("admin_credentials_unavailable")
        token = URLSafeTimedSerializer(
            secret, salt=ADMIN_STUDENT_EXAMS_TOKEN_SALT,
        ).dumps(str(student_id))
        url = (
            f"{app.config['ADMIN_URL'].rstrip('/')}/internal/students/"
            f"{student_id}/enrollments"
        )
        log_request("admin", "GET", url)
        status, payload = request_service_json(
            url, headers={"Authorization": f"Bearer {token}"},
        )
        if status != 200 or not isinstance(payload, list):
            raise ServiceUnavailableError("enrollments_unavailable")

        exams = []
        exam_ids = set()
        for exam in payload:
            if not isinstance(exam, dict):
                raise ServiceUnavailableError("invalid_enrollment_response")
            exam_id = parse_wire_id(exam.get("exam_id"))
            course_name = exam.get("course_name")
            exam_date = exam.get("exam_date")
            if (
                exam_id is None
                or not isinstance(course_name, str)
                or not course_name.strip()
                or not isinstance(exam_date, str)
                or exam_id in exam_ids
            ):
                raise ServiceUnavailableError("invalid_enrollment_response")
            try:
                starts_at = datetime.fromisoformat(exam_date)
            except ValueError as error:
                raise ServiceUnavailableError("invalid_enrollment_response") from error
            if starts_at.utcoffset() is None:
                raise ServiceUnavailableError("invalid_enrollment_response")
            exam_ids.add(exam_id)
            exams.append({
                "exam_id": str(exam_id),
                "course_name": course_name,
                "exam_date": starts_at.strftime("%d/%m/%Y %H:%M"),
            })
        return exams

    def resolve_student_sheet(exam_id, student_id):
        secret = app.config["EXAM_PRESENCE_PROXY_SECRET"]
        if not secret:
            raise ServiceUnavailableError("presence_credentials_unavailable")
        url = (
            f"{app.config['EXAM_PRESENCE_URL'].rstrip('/')}/internal/exams/"
            f"{exam_id}/students/{student_id}/presence"
        )
        log_request("exam_presence", "GET", url)
        status, payload = request_service_json(
            url, headers={"Authorization": f"Bearer {secret}"},
        )
        if status == 404:
            return None
        if status != 200 or not isinstance(payload, dict):
            raise ServiceUnavailableError("presence_unavailable")
        sheet_id = parse_wire_id(payload.get("sheet_id"))
        if sheet_id is None:
            raise ServiceUnavailableError("invalid_presence_response")
        return sheet_id

    def load_release_state(exam_id, sheet_id=None):
        secret = app.config["GRADES_CORRECTION_SECRET"]
        if not secret:
            raise ServiceUnavailableError("correction_credentials_unavailable")
        query = f"?sheet_id={sheet_id}" if sheet_id is not None else ""
        url = (
            f"{app.config['CORRECTION_URL'].rstrip('/')}/internal/exams/"
            f"{exam_id}/release-state{query}"
        )
        log_request("correction", "GET", url)
        status, payload = request_service_json(
            url, headers={"Authorization": f"Bearer {secret}"},
        )
        expected_fields = {
            "published", "unavailable", "release_at", "review_deadline", "review_open",
            "review_available", "review_status", "reviewed",
        }
        if (
            status != 200
            or not isinstance(payload, dict)
            or payload.keys() != expected_fields
            or any(not isinstance(payload[field], bool) for field in (
                "published", "unavailable", "review_open", "review_available", "reviewed",
            ))
            or payload["review_status"] not in (
                None, "requested", "assigned", "in_progress", "awaiting_sync", "completed",
            )
            or any(
                payload[field] is not None and not isinstance(payload[field], str)
                for field in ("release_at", "review_deadline")
            )
        ):
            raise ServiceUnavailableError("invalid_release_state")
        return payload

    def results_for_student(student_id, *, enrollments=None):
        exams = load_student_enrollments(student_id) if enrollments is None else enrollments
        resolved = [
            (exam, resolve_student_sheet(int(exam["exam_id"]), student_id))
            for exam in exams
        ]
        release_states = [
            load_release_state(int(exam["exam_id"]), sheet_id)
            for exam, sheet_id in resolved
            if sheet_id is not None
        ]
        results = []
        release_state_index = 0
        with Session() as session:
            for exam, sheet_id in resolved:
                exam_id = int(exam["exam_id"])
                if sheet_id is None:
                    results.append({
                        **exam, "status": "not_present", "missing_questions": [],
                        "total_grade": None, "grade_display": None,
                    })
                    continue
                release_state = release_states[release_state_index]
                release_state_index += 1
                if release_state["unavailable"]:
                    results.append({**exam, "status": "unavailable"})
                    continue
                if not release_state["published"]:
                    release_at = release_state["release_at"]
                    release_display = None
                    if release_at is not None:
                        release_display = datetime.fromisoformat(
                            release_at.replace("Z", "+00:00"),
                        ).astimezone().strftime("%d/%m/%Y %H:%M")
                    results.append({
                        **exam,
                        "sheet_id": str(sheet_id),
                        "status": "unpublished",
                        "release_display": release_display,
                        "missing_questions": [],
                        "total_grade": None,
                        "grade_display": None,
                        "review_status": None,
                        "reviewed": False,
                        "review_available": False,
                    })
                    continue
                try:
                    result = sheet_grade_result(session, exam_id, sheet_id)
                except OverflowError as error:
                    raise ServiceUnavailableError("grade_total_overflow") from error
                results.append({
                    **exam,
                    "sheet_id": str(sheet_id),
                    "status": result["status"],
                    "missing_questions": result["missing_questions"],
                    "total_grade": result["total_grade"],
                    "review_status": release_state["review_status"],
                    "reviewed": result["reviewed"],
                    "review_available": release_state["review_available"],
                    "review_open": release_state["review_open"],
                    "grade_display": (
                        format(result["total_grade"], ".15g").replace(".", ",")
                        if result["total_grade"] is not None else None
                    ),
                })
        return results

    def render_service_error(status, message):
        return render_template(
            "error.html", status=status, message=message, portal_prefix=portal_prefix(),
        ), status

    def portal_prefix():
        return request.headers.get("X-Forwarded-Prefix", "").removesuffix("/grades")

    @app.after_request
    def prevent_private_result_caching(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(HTTPException)
    def render_http_error(error):
        if not getattr(g, "log_user_id", None):
            messages = {
                403: "É necessária uma autorização válida do Proxy.",
                503: "Falta configurar a ligação autenticada ao Proxy.",
                404: "A página pedida não foi encontrada.",
                405: "Método de pedido não permitido.",
            }
            return render_template("authorizationError.html", message=messages.get(
                error.code, "Ocorreu um erro ao processar o pedido.",
            )), error.code
        messages = {
            400: "O pedido não é válido.",
            403: "A tua sessão não tem permissão para esta operação.",
            404: "A prova ou a resolução pedida não está disponível.",
            409: "A correção desta prova ainda não está completa.",
            503: "Não foi possível carregar os resultados. Tenta novamente.",
            422: "Não foi possível incluir todos os comentários na resolução.",
        }
        return render_template(
            "error.html",
            status=error.code,
            message=messages.get(error.code, "Ocorreu um erro ao processar o pedido."),
            portal_prefix=portal_prefix(),
        ), error.code

    @app.get("/")
    @app.get("/results")
    def list_student_results():
        student_id = authenticated_student_id()
        try:
            exams = results_for_student(student_id)
        except ServiceUnavailableError:
            return render_service_error(
                503, "Não foi possível carregar os resultados. Tenta novamente.",
            )
        return render_template(
            "results.html", exams=exams, portal_prefix=portal_prefix(),
            review_requested=request.args.get("review_requested") == "1",
        )

    @app.post("/results/<int(signed=True):exam_id>/review")
    def request_student_review(exam_id):
        student_id = authenticated_student_id()
        if not 0 < exam_id <= MAX_IDENTIFIER:
            abort(400)
        try:
            exams = load_student_enrollments(student_id)
            exam = next((row for row in exams if row["exam_id"] == str(exam_id)), None)
            if exam is None:
                abort(404)
            sheet_id = resolve_student_sheet(exam_id, student_id)
            if sheet_id is None:
                abort(409)
            with Session() as session:
                result = sheet_grade_result(session, exam_id, sheet_id)
            release_state = load_release_state(exam_id, sheet_id)
        except ServiceUnavailableError:
            return render_service_error(
                503, "Não foi possível pedir a revisão. Tenta novamente.",
            )
        except OverflowError:
            return render_service_error(
                503, "Não foi possível calcular a classificação desta prova.",
            )
        if result["status"] != "complete" or release_state["unavailable"] or not release_state["review_available"]:
            return render_service_error(
                409, "A revisão não está disponível para esta prova.",
            )

        secret = app.config["GRADES_CORRECTION_SECRET"]
        if not secret:
            return render_service_error(
                503, "Não foi possível pedir a revisão. Tenta novamente.",
            )
        url = (
            f"{app.config['CORRECTION_URL'].rstrip('/')}/internal/exams/"
            f"{exam_id}/sheets/{sheet_id}/review-request"
        )
        log_request("correction", "POST", url)
        status, content_type, body = request_service_response(
            url,
            headers={
                "Authorization": f"Bearer {secret}",
            },
            accept="application/json",
            method="POST",
            data=b"",
        )
        if status == 409:
            return render_service_error(
                409, "A revisão não está disponível para esta prova.",
            )
        if status != 201 or content_type != "application/json":
            return render_service_error(
                503, "Não foi possível confirmar o pedido de revisão. Tenta novamente.",
            )
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeError, ValueError):
            payload = None
        if (
            not isinstance(payload, dict)
            or payload.keys() != {"review_request_id", "status"}
            or parse_wire_id(payload["review_request_id"]) is None
            or payload["status"] != "requested"
        ):
            return render_service_error(
                503, "Não foi possível confirmar o pedido de revisão. Tenta novamente.",
            )
        return redirect(
            url_for("list_student_results", review_requested=1), code=303,
        )

    @app.get("/results/<int(signed=True):exam_id>/resolution.pdf")
    def get_student_resolution(exam_id):
        student_id = authenticated_student_id()
        if "student_id" in request.args or "sheet_id" in request.args:
            return jsonify(error="invalid_query"), 400
        if not 0 < exam_id <= MAX_IDENTIFIER:
            abort(400)

        try:
            exams = load_student_enrollments(student_id)
            exam = next((row for row in exams if row["exam_id"] == str(exam_id)), None)
            if exam is None:
                abort(404)
            sheet_id = resolve_student_sheet(exam_id, student_id)
            if sheet_id is None:
                abort(404)
            release_state = load_release_state(exam_id, sheet_id)
            if not release_state["published"] or release_state["unavailable"]:
                abort(409)
            with Session() as session:
                result = sheet_grade_result(session, exam_id, sheet_id)
            if result["status"] != "complete":
                abort(409)
            secret = app.config["GRADES_CORRECTION_SECRET"]
            if not secret:
                raise ServiceUnavailableError("correction_credentials_unavailable")
            correction_url = (
                f"{app.config['CORRECTION_URL'].rstrip('/')}/internal/exams/"
                f"{exam_id}/sheets/{sheet_id}/correction.pdf?version={'review' if result['reviewed'] else 'original'}"
            )
            log_request("correction", "GET", correction_url)
            status, content_type, contents = request_service_response(
                correction_url,
                headers={"Authorization": f"Bearer {secret}"},
                accept="application/pdf",
            )
        except ServiceUnavailableError:
            return render_service_error(
                503, "Não foi possível obter a resolução. Tenta novamente.",
            )
        except OverflowError:
            return render_service_error(
                503, "Não foi possível calcular a classificação desta prova.",
            )

        if status == 404:
            abort(404)
        if status == 422:
            return render_service_error(
                422, "Não foi possível incluir todos os comentários na resolução.",
            )
        if status != 200 or content_type != "application/pdf" or not contents.startswith(b"%PDF-"):
            return render_service_error(
                503, "Não foi possível obter a resolução. Tenta novamente.",
            )
        return send_file(
            BytesIO(contents),
            mimetype="application/pdf",
            download_name=f"resolucao-{exam_id}.pdf",
            as_attachment=False,
        )

    def correction_access_error():
        secret = app.config["GRADES_CORRECTION_SECRET"]
        if not secret:
            return jsonify(error="service_unavailable"), 503
        authorization = request.headers.get("Authorization", "")
        if not compare_digest(
            authorization.encode(), f"Bearer {secret}".encode()
        ):
            return jsonify(error="forbidden"), 403
        return None

    @app.put(
        "/internal/exams/<int:exam_id>/sheets/<int:sheet_id>/"
        "questions/<int:question_number>/grade"
    )
    def save_question_grade(exam_id, sheet_id, question_number):
        access_error = correction_access_error()
        if access_error is not None:
            return access_error

        if not all(
            1 <= identifier <= MAX_IDENTIFIER
            for identifier in (exam_id, sheet_id)
        ) or not 1 <= question_number <= 4:
            return jsonify(error="invalid_request"), 400

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or payload.keys() != {"grade", "revision"}:
            return jsonify(error="invalid_request"), 400

        grade_value = payload["grade"]
        if isinstance(grade_value, bool) or not isinstance(grade_value, (int, float)):
            return jsonify(error="invalid_request"), 400
        try:
            grade = float(grade_value)
        except OverflowError:
            return jsonify(error="invalid_request"), 400
        if not math.isfinite(grade) or grade < 0:
            return jsonify(error="invalid_request"), 400

        revision_value = payload["revision"]
        if (
            not isinstance(revision_value, str)
            or not REVISION_PATTERN.fullmatch(revision_value)
        ):
            return jsonify(error="invalid_request"), 400
        revision_digits = revision_value.lstrip("0")
        if not revision_digits or len(revision_digits) > 19:
            return jsonify(error="invalid_request"), 400
        revision = int(revision_digits)
        if revision > MAX_IDENTIFIER:
            return jsonify(error="invalid_request"), 400

        session_factory = app.extensions["grades_session_factory"]
        with session_factory() as session:
            with session.begin():
                if session.bind.dialect.name == "sqlite":
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                existing = session.scalar(
                    select(QuestionGrade).where(
                        QuestionGrade.exam_id == exam_id,
                        QuestionGrade.sheet_id == sheet_id,
                        QuestionGrade.question_number == question_number,
                    )
                )
                if existing is None:
                    session.add(QuestionGrade(
                        exam_id=exam_id,
                        sheet_id=sheet_id,
                        question_number=question_number,
                        grade=grade,
                        revision=revision,
                        reviewed=False,
                    ))
                elif revision < existing.revision:
                    pass
                elif revision == existing.revision:
                    if grade != existing.grade:
                        return jsonify(error="revision_conflict"), 409
                else:
                    existing.grade = grade
                    existing.revision = revision
                    existing.reviewed = False
        return "", 204

    @app.put("/internal/exams/<int:exam_id>/sheets/<int:sheet_id>/review")
    def save_reviewed_sheet_grades(exam_id, sheet_id):
        access_error = correction_access_error()
        if access_error is not None:
            return access_error
        if not all(1 <= identifier <= MAX_IDENTIFIER for identifier in (exam_id, sheet_id)):
            return jsonify(error="invalid_request"), 400

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or payload.keys() != {"grades"}:
            return jsonify(error="invalid_request"), 400
        grades = payload["grades"]
        if not isinstance(grades, list) or len(grades) != 4:
            return jsonify(error="invalid_request"), 400
        grade_by_question = {}
        for row in grades:
            if (
                not isinstance(row, dict)
                or row.keys() != {"question_number", "grade"}
                or isinstance(row["question_number"], bool)
                or not isinstance(row["question_number"], int)
                or not 1 <= row["question_number"] <= 4
                or isinstance(row["grade"], bool)
                or not isinstance(row["grade"], (int, float))
            ):
                return jsonify(error="invalid_request"), 400
            try:
                grade = float(row["grade"])
            except OverflowError:
                return jsonify(error="invalid_request"), 400
            if not math.isfinite(grade) or grade < 0 or row["question_number"] in grade_by_question:
                return jsonify(error="invalid_request"), 400
            grade_by_question[row["question_number"]] = grade
        if set(grade_by_question) != {1, 2, 3, 4}:
            return jsonify(error="invalid_request"), 400

        session_factory = app.extensions["grades_session_factory"]
        with session_factory() as session:
            with session.begin():
                if session.bind.dialect.name == "sqlite":
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                rows = session.scalars(select(QuestionGrade).where(
                    QuestionGrade.exam_id == exam_id,
                    QuestionGrade.sheet_id == sheet_id,
                )).all()
                if {row.question_number for row in rows} != {1, 2, 3, 4}:
                    return jsonify(error="grades_incomplete"), 409
                if all(
                    row.reviewed and row.grade == grade_by_question[row.question_number]
                    for row in rows
                ):
                    return "", 204
                if any(row.reviewed for row in rows):
                    return jsonify(error="review_conflict"), 409
                if any(row.revision >= MAX_IDENTIFIER for row in rows):
                    return jsonify(error="revision_exhausted"), 409
                for row in rows:
                    row.grade = grade_by_question[row.question_number]
                    row.revision += 1
                    row.reviewed = True
        return "", 204

    @app.get("/internal/exams/grade-stats")
    @app.get("/internal/exams/<int:exam_id>/grade-stats")
    def get_exam_grade_stats(exam_id=None):
        access_error = correction_access_error()
        if access_error is not None:
            return access_error
        if (exam_id is not None and not 1 <= exam_id <= MAX_IDENTIFIER) or request.args or request.get_data():
            return jsonify(error="invalid_request"), 400

        completed_sheets = select(QuestionGrade.exam_id, QuestionGrade.sheet_id)
        if exam_id is not None:
            completed_sheets = completed_sheets.where(QuestionGrade.exam_id == exam_id)
        completed_sheets = completed_sheets.group_by(QuestionGrade.exam_id, QuestionGrade.sheet_id).having(
            func.count(QuestionGrade.question_number) == 4,
        ).subquery()
        with Session() as session:
            if exam_id is None:
                rows = session.execute(select(completed_sheets.c.exam_id, func.count())
                                       .group_by(completed_sheets.c.exam_id)).all()
                response = jsonify({str(identifier): {"corrected_sheet_count": count} for identifier, count in rows})
                response.headers["Cache-Control"] = "no-store"
                return response
            corrected_sheet_count = session.scalar(
                select(func.count()).select_from(completed_sheets)
            )
        response = jsonify(corrected_sheet_count=corrected_sheet_count)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/internal/exams/<int(signed=True):exam_id>/sheets/<int(signed=True):sheet_id>/result")
    def get_sheet_grade_result(exam_id, sheet_id):
        access_error = correction_access_error()
        if access_error is not None:
            return access_error
        if not all(1 <= identifier <= MAX_IDENTIFIER for identifier in (exam_id, sheet_id)):
            return jsonify(error="invalid_request"), 400

        with Session() as session:
            try:
                result = sheet_grade_result(session, exam_id, sheet_id)
            except OverflowError:
                return jsonify(error="grade_total_overflow"), 422
        return jsonify(result)

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host=os.environ.get("GRADES_HOST", "127.0.0.1"), port=5006)
