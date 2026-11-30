import json
import os
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path
from secrets import token_urlsafe
from time import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from flask import Flask, make_response, redirect, render_template, request, url_for
from sqlalchemy import create_engine, delete, inspect, update
from sqlalchemy.orm import sessionmaker

if __package__:
    from .proxy_data import Base, ProxySession
else:
    from proxy_data import Base, ProxySession


app = Flask(__name__)

DATABASE_FILE = Path(__file__).resolve().with_name("proxy.sqlite")
app.config.from_mapping(
    DATABASE_URL=os.environ.get("PROXY_DATABASE_URL", f"sqlite:///{DATABASE_FILE.as_posix()}"),
    USER_SERVICE_URL=os.environ.get("PROXY_USER_SERVICE_URL", "http://127.0.0.1:5001"),
    SESSION_COOKIE_NAME="proxy_session",
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_TTL_SECONDS=int(os.environ.get("PROXY_SESSION_TTL_SECONDS", "1800")),
)
if app.config["SESSION_TTL_SECONDS"] <= 0:
    raise ValueError("PROXY_SESSION_TTL_SECONDS must be a positive integer.")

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

AUTH_ERRORS = {
    400: "Indica um identificador e uma palavra-passe válidos.",
    401: "Identificador ou palavra-passe incorretos.",
    503: "O serviço de utilizadores está indisponível. Tenta novamente.",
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


@app.get("/")
def index():
    token = request.cookies.get(app.config["SESSION_COOKIE_NAME"])
    if not token:
        return redirect(url_for("login"))
    token_hash = hash_session_token(token)
    with Session.begin() as database:
        user_session = database.get(ProxySession, token_hash)
        if user_session is None or user_session.expires_at <= int(time()):
            if user_session is not None:
                database.execute(delete(ProxySession).where(ProxySession.token_hash == token_hash))
            return clear_session_cookie(redirect(url_for("login")))
        response = make_response(render_template(
            "home.html", user_id=str(user_session.user_id), roles=user_session.roles,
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
            roles=identity["roles"],
            expires_at=now + lifetime,
        ))

    response = redirect(url_for("index"), code=303)
    response.set_cookie(
        cookie_name, token,
        max_age=lifetime,
        httponly=app.config["SESSION_COOKIE_HTTPONLY"],
        secure=app.config["SESSION_COOKIE_SECURE"],
        samesite=app.config["SESSION_COOKIE_SAMESITE"],
    )
    return response


@app.post("/logout")
def logout():
    token = request.cookies.get(app.config["SESSION_COOKIE_NAME"])
    if token:
        with Session.begin() as database:
            database.execute(delete(ProxySession).where(
                ProxySession.token_hash == hash_session_token(token),
            ))
    return clear_session_cookie(redirect(url_for("login"), code=303))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
