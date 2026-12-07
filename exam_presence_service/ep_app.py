import json
import os
import re
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

if __package__:
    from .exam_presence_data import Base
else:
    from exam_presence_data import Base


app = Flask(__name__)

DATABASE_FILE = Path(__file__).resolve().with_name("exam_presence.sqlite")
app.config.from_mapping(
    DATABASE_URL=os.environ.get("EXAM_PRESENCE_DATABASE_URL", f"sqlite:///{DATABASE_FILE.as_posix()}"),
    PROXY_URL=os.environ.get("EXAM_PRESENCE_PROXY_URL", "http://127.0.0.1:5000"),
    EXAM_PRESENCE_PROXY_SECRET=os.environ.get("EXAM_PRESENCE_PROXY_SECRET"),
)

engine = create_engine(app.config["DATABASE_URL"])
Base.metadata.create_all(engine)
Session = sessionmaker(bind=engine)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


proxy_http = build_opener(NoRedirects())


def resolve_student_id(civil_id_number):
    """Return the lookup HTTP status and the internal student ID on success."""
    secret = app.config["EXAM_PRESENCE_PROXY_SECRET"]
    if not secret:
        return 503, None

    proxy_url = app.config["PROXY_URL"].rstrip("/")
    try:
        lookup_request = Request(
            f"{proxy_url}/internal/user/students/resolve",
            data=json.dumps({"civil_id_number": civil_id_number}).encode(),
            headers={
                "Authorization": f"Bearer {secret}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            response = proxy_http.open(lookup_request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            status = response.status
            if status not in (200, 400, 404):
                return 503, None
            identity = json.load(response)
    except (OSError, ValueError, HTTPException):
        return 503, None

    if status != 200:
        error_code = {400: "invalid_request", 404: "student_not_found"}[status]
        return (status if identity == {"error": error_code} else 503), None

    student_id = identity.get("student_id") if isinstance(identity, dict) else None
    if not isinstance(student_id, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", student_id):
        return 503, None
    student_id = int(student_id)
    if student_id > 2**63 - 1:
        return 503, None
    return 200, student_id


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5005)
