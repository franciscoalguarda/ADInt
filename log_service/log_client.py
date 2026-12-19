"""Client used by application services to record network accesses in the Log."""

import json
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from flask import g, has_request_context, request
from itsdangerous import BadData, URLSafeTimedSerializer


ACTOR_HEADER = "X-Log-Actor"
ACTOR_SALT = "log.actor"
ACTOR_MAX_AGE = 600
LOG_TIMEOUT = 1


def wire_id(value):
    value = str(value)
    return value if re.fullmatch(r"[1-9][0-9]{0,18}", value) and int(value) <= 2**63 - 1 else None


def read_actor(app):
    """Only accept an actor signed by a service with the shared Log secret."""
    secret = app.config.get("LOG_SERVICE_SECRET")
    if not secret or not has_request_context():
        return None
    token = request.headers.get(ACTOR_HEADER, "")
    try:
        return wire_id(URLSafeTimedSerializer(secret, salt=ACTOR_SALT).loads(token, max_age=ACTOR_MAX_AGE))
    except BadData:
        return None


def current_actor(app):
    if not has_request_context():
        return None
    if not hasattr(g, "log_user_id"):
        g.log_user_id = read_actor(app)
    return g.log_user_id


def attach_actor(app, outgoing):
    secret = app.config.get("LOG_SERVICE_SECRET")
    actor = current_actor(app)
    if secret and actor is not None:
        token = URLSafeTimedSerializer(secret, salt=ACTOR_SALT).dumps(actor)
        outgoing.add_unredirected_header(ACTOR_HEADER, token)


def resource_from_url(url):
    """Use only recognised numeric resource identifiers, never arbitrary query data."""
    parsed = urlsplit(url)
    parts = parsed.path.split("/")
    query = parse_qs(parsed.query)
    for kind, segment in (
        ("sheet", "sheets"), ("review_answer", "review-answers"), ("answer", "answers"),
        ("scan", "scans"), ("exam", "exams"), ("student", "students"), ("course", "courses"),
    ):
        for index, part in enumerate(parts[:-1]):
            if part == segment and (identifier := wire_id(parts[index + 1])):
                return {"type": kind, "id": identifier}
        if (
            kind == "sheet" and parsed.path.endswith("/release-state")
            or kind == "course" and parsed.path in {
                "/internal/user/professors", "/internal/user/students",
                "/internal/professors", "/internal/students",
            }
        ):
            values = query.get(f"{kind}_id", [])
            if len(values) == 1 and (identifier := wire_id(values[0])):
                return {"type": kind, "id": identifier}
    return None


def record_event(app, client, server, method, url, *, user_id=None, resource=None, opener=urlopen):
    """Send the five fields without logging credentials, bodies or query strings."""
    secret = app.config.get("LOG_SERVICE_SECRET")
    if not secret:
        app.logger.warning("Log event was not recorded: LOG_SERVICE_SECRET is not configured.")
        return
    # Avoid delaying a whole batch of service requests if the Log is offline.
    if has_request_context() and getattr(g, "log_unavailable", False):
        return
    try:
        payload = {
            "client": client,
            "server": server,
            "endpoint": {"method": method, "path": urlsplit(url).path},
            "user_id": wire_id(user_id),
            "resource": resource if resource is not None else resource_from_url(url),
        }
        outgoing = Request(
            f"{app.config['LOG_SERVICE_URL'].rstrip('/')}/internal/events",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )
        outgoing.add_unredirected_header("Authorization", f"Bearer {secret}")
        with opener(outgoing, timeout=LOG_TIMEOUT) as response:
            result = json.load(response) if response.status == 201 else None
            event_id = result.get("event_id") if isinstance(result, dict) else None
            if isinstance(event_id, str) and wire_id(event_id):
                return
            app.logger.warning("Log event was not recorded (invalid response, HTTP %s).", response.status)
    except HTTPError as error:
        error.close()
        app.logger.warning("Log event was not recorded (HTTP %s).", error.code)
    except (OSError, ValueError, HTTPException):
        app.logger.warning("Log event could not reach the Log Service.")
    if has_request_context():
        g.log_unavailable = True
