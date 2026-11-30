import io
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

with patch.dict(os.environ, {"PROXY_DATABASE_URL": "sqlite:///:memory:", "PROXY_SESSION_TTL_SECONDS": "1800"}):
    if __package__:
        from . import proxy_app
    else:
        import proxy_app


class ProxySessionTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        proxy_app.initialize_database(engine)
        self.sessions = sessionmaker(bind=engine)
        self.enterContext(patch.object(proxy_app, "Session", self.sessions))
        self.enterContext(patch.dict(proxy_app.app.config, {"TESTING": True, "SESSION_TTL_SECONDS": 30}))
        self.client = proxy_app.app.test_client()

    def login(self, client, now=10_000):
        identity = {"user_id": "2001", "roles": ["Exam invigilator", "Professor"]}
        upstream = io.BytesIO(json.dumps(identity).encode("utf-8"))
        upstream.status = 200
        with patch.object(proxy_app, "urlopen", return_value=upstream), patch.object(proxy_app, "time", return_value=now):
            return client.post("/login", data={"user_id": "2001", "password": "test-password"})

    def test_valid_login_opens_session_after_initial_redirect(self):
        initial = self.client.get("/", follow_redirects=True)
        self.assertEqual(initial.request.path, "/login")
        self.assertEqual(initial.status_code, 200)

        response = self.login(self.client)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["Location"], "/")
        cookie = response.headers["Set-Cookie"]
        self.assertIn("Max-Age=30", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        token = self.client.get_cookie("proxy_session").value

        with self.sessions() as database:
            session = database.get(proxy_app.ProxySession, proxy_app.hash_session_token(token))
            self.assertEqual(session.user_id, 2001)
            self.assertEqual(session.roles, ["Exam invigilator", "Professor"])
            self.assertEqual(session.expires_at, 10_030)

        with patch.object(proxy_app, "time", return_value=10_001):
            home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertEqual(home.headers["Cache-Control"], "no-store")
        self.assertIn(b'action="/logout"', home.data)

    def test_invalid_credentials_or_unavailable_user_leave_the_portal_locked(self):
        failures = (
            (HTTPError("http://user/internal/authenticate", 401, "Unauthorized", {}, None), 401),
            (URLError("Service unavailable"), 503),
        )
        for failure, status in failures:
            with self.subTest(status=status), patch.object(proxy_app, "urlopen", side_effect=failure):
                response = self.client.post("/login", data={"user_id": "2001", "password": "wrong-password"})
                self.assertEqual(response.status_code, status)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertEqual(self.client.get("/").headers["Location"], "/login")

    def test_session_expires_at_its_deadline_even_if_cookie_is_reused(self):
        self.assertEqual(self.login(self.client).status_code, 303)
        token = self.client.get_cookie("proxy_session").value

        with patch.object(proxy_app, "time", return_value=10_029):
            self.assertEqual(self.client.get("/").status_code, 200)
        with patch.object(proxy_app, "time", return_value=10_030):
            expired = self.client.get("/")

        self.assertEqual(expired.status_code, 302)
        self.assertEqual(expired.headers["Location"], "/login")
        self.assertIsNone(self.client.get_cookie("proxy_session"))
        self.client.set_cookie("proxy_session", token)
        self.assertEqual(self.client.get("/").headers["Location"], "/login")
        with self.sessions() as database:
            self.assertIsNone(database.get(proxy_app.ProxySession, proxy_app.hash_session_token(token)))

    def test_logout_revokes_the_session_and_clears_the_cookie(self):
        self.assertEqual(self.login(self.client).status_code, 303)
        token = self.client.get_cookie("proxy_session").value
        self.assertEqual(self.client.get("/logout").status_code, 405)

        with patch.object(proxy_app, "time", return_value=10_001):
            self.assertEqual(self.client.get("/").status_code, 200)
            response = self.client.post("/logout")
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["Location"], "/login")
            self.assertIsNone(self.client.get_cookie("proxy_session"))
            self.client.set_cookie("proxy_session", token)
            self.assertEqual(self.client.get("/").headers["Location"], "/login")

        self.assertEqual(self.client.post("/logout").status_code, 303)
        with self.sessions() as database:
            self.assertIsNone(database.get(proxy_app.ProxySession, proxy_app.hash_session_token(token)))

    def test_login_removes_expired_sessions_and_preserves_active_sessions(self):
        expired = proxy_app.app.test_client()
        active = proxy_app.app.test_client()
        self.assertEqual(self.login(expired, now=10_000).status_code, 303)
        self.assertEqual(self.login(active, now=10_015).status_code, 303)
        self.assertEqual(self.login(self.client, now=10_030).status_code, 303)

        with self.sessions() as database:
            deadlines = database.scalars(select(proxy_app.ProxySession.expires_at).order_by(
                proxy_app.ProxySession.expires_at,
            )).all()
            self.assertEqual(deadlines, [10_045, 10_060])

    def test_upgrade_gives_existing_sessions_a_deadline_once(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE proxy_sessions (token_hash VARCHAR(64) PRIMARY KEY, "
                "user_id BIGINT NOT NULL, roles JSON NOT NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO proxy_sessions (token_hash, user_id, roles) VALUES (?, ?, ?)",
                ("existing-hash", 2001, '["Professor"]'),
            )

        with patch.object(proxy_app, "time", return_value=10_000):
            proxy_app.initialize_database(engine)
        with patch.object(proxy_app, "time", return_value=10_010):
            proxy_app.initialize_database(engine)
        with sessionmaker(bind=engine)() as database:
            session = database.get(proxy_app.ProxySession, "existing-hash")
            self.assertEqual((session.user_id, session.roles, session.expires_at), (2001, ["Professor"], 10_030))


if __name__ == "__main__":
    unittest.main()
