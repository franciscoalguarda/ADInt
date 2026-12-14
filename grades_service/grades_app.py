import math
import os
import re
from hashlib import sha256
from pathlib import Path
from secrets import compare_digest, token_hex
from tempfile import NamedTemporaryFile, gettempdir

from flask import Flask, jsonify, request
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

if __package__:
    from .grades_data import Base, MAX_IDENTIFIER, QuestionGrade
else:
    from grades_data import Base, MAX_IDENTIFIER, QuestionGrade


REVISION_PATTERN = re.compile(r"[0-9]+")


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


def create_app(database_url=None):
    app = Flask(__name__)
    database_path = Path(__file__).resolve().with_name("grades.sqlite")
    app.config.update(
        DATABASE_URL=database_url or os.environ.get(
            "GRADES_DATABASE_URL", f"sqlite:///{database_path.as_posix()}"
        ),
        GRADES_CORRECTION_SECRET=load_grades_secret(),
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

    @app.put(
        "/internal/exams/<int:exam_id>/sheets/<int:sheet_id>/"
        "questions/<int:question_number>/grade"
    )
    def save_question_grade(exam_id, sheet_id, question_number):
        secret = app.config["GRADES_CORRECTION_SECRET"]
        if not secret:
            return jsonify(error="service_unavailable"), 503
        authorization = request.headers.get("Authorization", "")
        if not compare_digest(
            authorization.encode(), f"Bearer {secret}".encode()
        ):
            return jsonify(error="forbidden"), 403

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
                    ))
                elif revision < existing.revision:
                    pass
                elif revision == existing.revision:
                    if grade != existing.grade:
                        return jsonify(error="revision_conflict"), 409
                else:
                    existing.grade = grade
                    existing.revision = revision
        return "", 204

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5006)
