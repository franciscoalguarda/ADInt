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

    def login(self, client, now=10_000, roles=("Exam invigilator", "Professor")):
        identity = {"user_id": "2001", "roles": list(roles)}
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
            self.assertIsNone(session.active_role)
            self.assertEqual(session.expires_at, 10_030)

        with patch.object(proxy_app, "time", return_value=10_001):
            home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertEqual(home.headers["Cache-Control"], "no-store")
        self.assertIn(b'action="/logout"', home.data)
        self.assertIn(b'action="/session/role"', home.data)
        self.assertEqual(home.data.count(b'name="role"'), 2)
        self.assertIn(b"Entrar como Professor", home.data)
        self.assertIn(b"Entrar como Vigilante", home.data)
        self.assertNotIn(b"Respostas por corrigir", home.data)
        self.assertNotIn(b"Registar a entrega de um caderno", home.data)

    def test_login_activates_the_only_assigned_role(self):
        menus = {
            "Student": b"Consultar os meus exames",
            "Administrator": b"Agendar exames",
            "Professor": b"Respostas por corrigir",
            "Exam invigilator": b"Registar a entrega de um caderno",
        }
        for role, expected_operation in menus.items():
            with self.subTest(role=role):
                client = proxy_app.app.test_client()
                self.assertEqual(self.login(client, roles=(role,)).status_code, 303)
                token = client.get_cookie("proxy_session").value
                with self.sessions() as database:
                    session = database.get(proxy_app.ProxySession, proxy_app.hash_session_token(token))
                    self.assertEqual(session.active_role, role)
                with patch.object(proxy_app, "time", return_value=10_001):
                    home = client.get("/?choose_role=1")
                self.assertEqual(home.status_code, 200)
                self.assertIn(expected_operation, home.data)
                self.assertNotIn(b"Escolhe o teu papel", home.data)
                self.assertNotIn(b"Mudar de papel", home.data)
                for other_operation in menus.values():
                    if other_operation != expected_operation:
                        self.assertNotIn(other_operation, home.data)

    def test_role_selection_accepts_only_assigned_roles_and_keeps_the_session(self):
        self.assertEqual(self.login(self.client).status_code, 303)
        token = self.client.get_cookie("proxy_session").value
        token_hash = proxy_app.hash_session_token(token)
        menus = {
            "Professor": b"Respostas por corrigir",
            "Exam invigilator": b"Registar a entrega de um caderno",
        }

        with patch.object(proxy_app, "time", return_value=10_001):
            for role, operation in menus.items():
                with self.subTest(role=role):
                    response = self.client.post("/session/role", data={"role": role})
                    self.assertEqual(response.status_code, 303)
                    self.assertEqual(response.headers["Location"], "/")
                    self.assertNotIn("Set-Cookie", response.headers)
                    with self.sessions() as database:
                        current = database.get(proxy_app.ProxySession, token_hash)
                        self.assertEqual(current.active_role, role)
                        self.assertEqual(current.expires_at, 10_030)
                    home = self.client.get("/")
                    self.assertIn(operation, home.data)
                    self.assertNotIn(b"Escolhe o teu papel", home.data)
                    self.assertIn(b'href="/?choose_role=1"', home.data)
                    for other_operation in menus.values():
                        if other_operation != operation:
                            self.assertNotIn(other_operation, home.data)
                    role_selection = self.client.get("/?choose_role=1")
                    self.assertIn(b"Escolhe o teu papel", role_selection.data)
                    self.assertNotIn(operation, role_selection.data)
                    with self.sessions() as database:
                        self.assertEqual(database.get(proxy_app.ProxySession, token_hash).active_role, role)

            for data in ({"role": "Administrator"}, {}):
                self.assertEqual(self.client.post("/session/role", data=data).status_code, 403)

        self.assertEqual(self.client.get_cookie("proxy_session").value, token)
        with self.sessions() as database:
            self.assertEqual(database.get(proxy_app.ProxySession, token_hash).active_role, "Exam invigilator")

    def test_role_selection_requires_an_unexpired_session(self):
        anonymous = self.client.post("/session/role", data={"role": "Professor"})
        self.assertEqual(anonymous.status_code, 303)
        self.assertEqual(anonymous.headers["Location"], "/login")
        self.assertNotIn("Set-Cookie", anonymous.headers)

        self.assertEqual(self.login(self.client).status_code, 303)
        with patch.object(proxy_app, "time", return_value=10_030):
            expired = self.client.post("/session/role", data={"role": "Professor"})
        self.assertEqual(expired.status_code, 303)
        self.assertEqual(expired.headers["Location"], "/login")
        self.assertIsNone(self.client.get_cookie("proxy_session"))
        with self.sessions() as database:
            self.assertIsNone(database.scalar(select(proxy_app.ProxySession.token_hash)))

    def test_role_selection_cannot_update_a_session_after_its_deadline(self):
        self.assertEqual(self.login(self.client).status_code, 303)
        with patch.object(proxy_app, "time", side_effect=(10_029, 10_030)):
            response = self.client.post("/session/role", data={"role": "Professor"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["Location"], "/login")
        with self.sessions() as database:
            self.assertIsNone(database.scalars(select(proxy_app.ProxySession.active_role)).one())

    def test_portal_operations_use_the_active_role_for_direct_requests(self):
        cases = (
            ("GET", "/admin/exams/schedule", {"Administrator"}),
            ("POST", "/admin/exams/42/enroll", {"Administrator"}),
            ("GET", "/admin/enrollments", {"Administrator", "Student"}),
            ("GET", "/printing/exams/42/pdf", {"Administrator"}),
            ("GET", "/correction/scans/9/original.pdf", {"Administrator"}),
            ("POST", "/correction/answers/17/correct", {"Professor"}),
            ("GET", "/correction/answers/17/page.pdf", {"Professor"}),
            ("GET", "/correction/answers/17/page.png", {"Professor"}),
            ("GET", "/exam-presence/", {"Exam invigilator"}),
            ("POST", "/exam-presence/api/presences", {"Exam invigilator"}),
            ("GET", "/grades/results/42/resolution.pdf", {"Student"}),
        )
        for role in ("Administrator", "Student", "Professor", "Exam invigilator"):
            client = proxy_app.app.test_client()
            self.assertEqual(self.login(client, roles=(role,)).status_code, 303)
            with patch.object(proxy_app, "time", return_value=10_001):
                for method, path, allowed_roles in cases:
                    with self.subTest(role=role, method=method, path=path):
                        response = client.open(path, method=method)
                        self.assertEqual(response.status_code, 501 if role in allowed_roles else 403)

    def test_portal_operations_check_the_selected_role_not_all_assigned_roles(self):
        self.assertEqual(self.login(self.client).status_code, 303)
        with patch.object(proxy_app, "time", return_value=10_001):
            forbidden = self.client.get("/correction/answers")
            self.assertEqual(forbidden.status_code, 403)
            self.assertIn('<html lang="pt-PT">', forbidden.text)
            self.assertIn("A tua sessão não tem permissão para esta operação.", forbidden.text)
            self.assertEqual(self.client.get("/exam-presence/").status_code, 403)

            self.assertEqual(self.client.post("/session/role", data={"role": "Professor"}).status_code, 303)
            unavailable = self.client.get("/correction/answers")
            self.assertEqual(unavailable.status_code, 501)
            self.assertIn("Esta operação ainda não está disponível no portal.", unavailable.text)
            self.assertEqual(self.client.get("/exam-presence/?role=Exam+invigilator").status_code, 403)

            self.assertEqual(self.client.post("/session/role", data={"role": "Exam invigilator"}).status_code, 303)
            self.assertEqual(self.client.get("/exam-presence/").status_code, 501)
            self.assertEqual(self.client.get("/correction/answers").status_code, 403)

    def test_portal_operations_require_an_unexpired_session(self):
        for method, status in (("GET", 302), ("POST", 303)):
            response = self.client.open("/admin/exams/schedule", method=method)
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.headers["Location"], "/login")

        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        with patch.object(proxy_app, "time", return_value=10_030):
            response = self.client.get("/admin/exams/schedule")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/login")
        self.assertIsNone(self.client.get_cookie("proxy_session"))

    def test_portal_rejects_internal_paths_and_unlisted_methods(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        with patch.object(proxy_app, "time", return_value=10_001):
            missing = self.client.get("/grades/internal/exams")
            self.assertEqual(missing.status_code, 404)
            self.assertIn("A página pedida não foi encontrada.", missing.text)
            self.assertEqual(self.client.get("/user/list_users").status_code, 404)
            unsupported = self.client.delete("/admin/exams/schedule")
            self.assertEqual(unsupported.status_code, 405)
            self.assertIn("Método de pedido não permitido.", unsupported.text)
            self.assertIn("POST", unsupported.headers["Allow"])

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
            self.client.set_cookie("proxy_session", token)
            self.assertEqual(self.client.post("/session/role", data={"role": "Professor"}).headers["Location"], "/login")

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
            session = database.execute(select(
                proxy_app.ProxySession.user_id, proxy_app.ProxySession.roles, proxy_app.ProxySession.expires_at,
            ).where(proxy_app.ProxySession.token_hash == "existing-hash")).one()
            self.assertEqual((session.user_id, session.roles, session.expires_at), (2001, ["Professor"], 10_030))


if __name__ == "__main__":
    unittest.main()
