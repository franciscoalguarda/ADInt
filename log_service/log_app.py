import json
import os
import re
import threading
from pathlib import Path
from secrets import compare_digest

from flask import Flask, jsonify, request
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

if __package__:
    from .log_data import Base, LogEvent
    from .local_credentials import load_log_secret
else:
    from log_data import Base, LogEvent
    from local_credentials import load_log_secret


MAX_IDENTIFIER = 2**63 - 1
IDENTIFIER_PATTERN = re.compile(r"[1-9][0-9]{0,18}")
METHOD_PATTERN = re.compile(r"[A-Z]{1,16}")
EVENT_FIELDS = {"client", "server", "endpoint", "user_id", "resource"}


class LogFileWriteError(Exception):
    pass


def _is_text(value, max_length):
    return (
        isinstance(value, str)
        and 0 < len(value) <= max_length
        and value == value.strip()
        and not any(ord(character) < 32 or ord(character) == 127 for character in value)
    )


def _is_identifier(value):
    return (
        isinstance(value, str)
        and IDENTIFIER_PATTERN.fullmatch(value) is not None
        and int(value) <= MAX_IDENTIFIER
    )


def _validated_event(payload):
    if not isinstance(payload, dict) or payload.keys() != EVENT_FIELDS:
        return None

    client = payload["client"]
    server = payload["server"]
    endpoint = payload["endpoint"]
    user_id = payload["user_id"]
    resource = payload["resource"]

    if not _is_text(client, 128) or not _is_text(server, 128):
        return None
    if (
        not isinstance(endpoint, dict)
        or endpoint.keys() != {"method", "path"}
        or not isinstance(endpoint["method"], str)
        or METHOD_PATTERN.fullmatch(endpoint["method"]) is None
        or not _is_text(endpoint["path"], 2048)
        or not endpoint["path"].startswith("/")
        or "?" in endpoint["path"]
        or "#" in endpoint["path"]
    ):
        return None
    if user_id is not None and not _is_identifier(user_id):
        return None

    if resource is not None:
        if (
            not isinstance(resource, dict)
            or resource.keys() != {"type", "id"}
            or not _is_text(resource["type"], 64)
            or not _is_identifier(resource["id"])
        ):
            return None

    return {
        "client": client,
        "server": server,
        "endpoint": {
            "method": endpoint["method"],
            "path": endpoint["path"],
        },
        "user_id": user_id,
        "resource": resource,
    }


def create_app(database_url=None, text_log_path=None):
    app = Flask(__name__)
    service_dir = Path(__file__).resolve().parent
    database_path = service_dir / "log.sqlite"
    app.config.update(
        DATABASE_URL=database_url or os.environ.get(
            "LOG_DATABASE_URL", f"sqlite:///{database_path.as_posix()}"
        ),
        TEXT_LOG_PATH=str(
            text_log_path
            or os.environ.get("LOG_TEXT_FILE", service_dir / "events.log")
        ),
        LOG_SERVICE_SECRET=load_log_secret(),
    )
    engine = create_engine(
        app.config["DATABASE_URL"],
        connect_args={"check_same_thread": False, "timeout": 30}
        if app.config["DATABASE_URL"].startswith("sqlite") else {},
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    app.extensions["log_engine"] = engine
    app.extensions["log_session_factory"] = session_factory
    app.extensions["log_write_lock"] = threading.Lock()

    @app.post("/internal/events")
    def create_event():
        secret = app.config["LOG_SERVICE_SECRET"]
        if not secret:
            return jsonify(error="service_unavailable"), 503
        authorization = request.headers.get("Authorization", "")
        if not compare_digest(
            authorization.encode(), f"Bearer {secret}".encode()
        ):
            return jsonify(error="forbidden"), 403

        event_data = _validated_event(request.get_json(silent=True))
        if event_data is None:
            return jsonify(error="invalid_request"), 400

        session_factory = app.extensions["log_session_factory"]
        try:
            with session_factory() as session:
                with session.begin():
                    if session.bind.dialect.name == "sqlite":
                        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                    event = LogEvent(
                        client=event_data["client"],
                        server=event_data["server"],
                        method=event_data["endpoint"]["method"],
                        path=event_data["endpoint"]["path"],
                        user_id=event_data["user_id"],
                        resource_type=(
                            event_data["resource"]["type"]
                            if event_data["resource"] is not None else None
                        ),
                        resource_id=(
                            event_data["resource"]["id"]
                            if event_data["resource"] is not None else None
                        ),
                    )
                    session.add(event)
                    session.flush()

                    log_record = {
                        "event_id": str(event.event_id),
                        **event_data,
                    }
                    log_line = json.dumps(
                        log_record,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    )
                    try:
                        log_path = Path(app.config["TEXT_LOG_PATH"])
                        log_path.parent.mkdir(parents=True, exist_ok=True)
                        with app.extensions["log_write_lock"]:
                            with log_path.open("a", encoding="utf-8") as log_file:
                                log_file.write(log_line + "\n")
                                log_file.flush()
                    except OSError as error:
                        raise LogFileWriteError from error
        except LogFileWriteError:
            return jsonify(error="log_unavailable"), 503

        return jsonify(event_id=log_record["event_id"]), 201

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host=os.environ.get("LOG_HOST", "127.0.0.1"), port=5007)
