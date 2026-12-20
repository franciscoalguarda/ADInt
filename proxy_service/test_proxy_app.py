import io
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs

from itsdangerous import URLSafeTimedSerializer
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

with patch.dict(os.environ, {
    "PROXY_DATABASE_URL": "sqlite:///:memory:",
    "LOG_SERVICE_SECRET": "",
    "PROXY_SESSION_TTL_SECONDS": "1800",
    "ADMIN_PROXY_SECRET": "test-admin-secret",
    "USER_PROXY_SECRET": "test-user-secret",
    "CORRECTION_PROXY_SECRET": "test-correction-secret",
}):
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

    def test_login_logs_safe_ingress_and_authentication_events(self):
        events = []
        auth_requests = []

        def fake_urlopen(outgoing, timeout):
            if outgoing.full_url == "http://log.test/internal/events":
                events.append(json.loads(outgoing.data))
                response = io.BytesIO(b'{"event_id":"1"}')
                response.status = 201
                return response
            if outgoing.full_url == "http://user.test/internal/authenticate":
                auth_requests.append(outgoing)
                response = io.BytesIO(b'{"user_id":"2001","roles":["Administrator"]}')
                response.status = 200
                return response
            self.fail(f"Unexpected URL: {outgoing.full_url}")

        with (
            patch.dict(proxy_app.app.config, {
                "LOG_SERVICE_URL": "http://log.test",
                "LOG_SERVICE_SECRET": "test-log-secret",
                "USER_SERVICE_URL": "http://user.test",
            }),
            patch.object(proxy_app, "urlopen", side_effect=fake_urlopen),
        ):
            self.client.set_cookie("proxy_session", "private-cookie")
            response = self.client.post(
                "/login?token=query-secret",
                data={"user_id": "2001", "password": "private-password"},
            )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0], {
            "client": "browser",
            "server": "proxy",
            "endpoint": {"method": "POST", "path": "/login"},
            "user_id": None,
            "resource": None,
        })
        self.assertEqual(events[1], {
            "client": "proxy",
            "server": "user",
            "endpoint": {"method": "POST", "path": "/internal/authenticate"},
            "user_id": None,
            "resource": None,
        })
        event_text = json.dumps(events)
        self.assertNotIn("private-password", event_text)
        self.assertNotIn("private-cookie", event_text)
        self.assertNotIn("query-secret", event_text)
        self.assertIsNone(auth_requests[0].get_header("Cookie"))

    def test_log_service_failure_does_not_block_proxy_requests(self):
        with (
            patch.dict(proxy_app.app.config, {
                "LOG_SERVICE_URL": "http://log.test",
                "LOG_SERVICE_SECRET": "test-log-secret",
            }),
            patch.object(proxy_app, "urlopen", side_effect=URLError("Log is unavailable")),
        ):
            response = self.client.get("/login")

        self.assertEqual(response.status_code, 200)

    def test_login_activates_the_only_assigned_role(self):
        menus = {
            "Administrator": b"Agendar exames",
            "Professor": b"Respostas por corrigir",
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

    def test_professor_lookup_forwards_only_correction_requests_to_the_user(self):
        settings = {"USER_SERVICE_URL": "http://user.test", "USER_PROXY_SECRET": "user-credential",
                    "CORRECTION_PROXY_SECRET": "correction-credential"}
        professors = [{"professor_id": "55", "name": "Ana"}]
        upstream = io.BytesIO(json.dumps(professors).encode())
        upstream.status = 200
        route = "/internal/user/professors"
        headers = {"Authorization": "Bearer correction-credential"}
        with (
            patch.dict(proxy_app.app.config, settings),
            patch.object(proxy_app.service_http, "open", return_value=upstream) as fetch,
        ):
            self.assertEqual(self.client.get(f"{route}?course_id=7", headers={
                "Authorization": "Bearer test-admin-secret",
            }).status_code, 403)
            self.assertEqual(self.client.get(f"{route}?course_id=7&course_id=8", headers=headers).status_code, 400)
            response = self.client.get(f"{route}?course_id=007", headers=headers)
        fetch.assert_called_once()
        outgoing = fetch.call_args.args[0]
        self.assertEqual(outgoing.full_url, "http://user.test/internal/professors?course_id=7")
        self.assertEqual(outgoing.get_header("Authorization"), "Bearer user-credential")
        self.assertEqual((response.status_code, response.get_json()), (200, professors))

    def test_student_exams_signs_the_session_id_and_forwards_the_admin_page(self):
        login = self.login(self.client, roles=("Student",))
        self.assertEqual((login.status_code, login.location), (303, "/my-exams"))
        html = b'<h1>As minhas provas</h1>'
        upstream = io.BytesIO(html)
        upstream.status = 200
        upstream.headers = {"Content-Type": "text/html; charset=utf-8"}
        secret = "test-admin-secret"
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {
                "ADMIN_SERVICE_URL": "http://admin.example/", "ADMIN_PROXY_SECRET": secret,
            }),
            patch.object(proxy_app.service_http, "open", return_value=upstream) as fetch,
        ):
            home = self.client.get("/")
            response = self.client.get(
                "/my-exams?student_id=2002",
                headers={"X-Student-Id": "2003", "Authorization": "Bearer browser-value"},
            )

        self.assertEqual((home.status_code, home.location), (302, "/my-exams"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.data, html)
        fetch.assert_called_once()
        sent = fetch.call_args.args[0]
        self.assertEqual(sent.get_method(), "GET")
        self.assertEqual(sent.full_url, "http://admin.example/internal/student-exams")
        self.assertEqual(sent.get_header("Accept"), "text/html")
        self.assertIsNone(sent.get_header("X-student-id"))
        scheme, token = sent.get_header("Authorization").split()
        self.assertEqual(scheme, "Bearer")
        signer = URLSafeTimedSerializer(secret, salt="admin.student-exams")
        self.assertEqual(signer.loads(token, max_age=60), "2001")

    def test_student_results_and_resolution_are_forwarded_with_the_signed_session_identity(self):
        self.assertEqual(self.login(self.client, roles=("Student",)).status_code, 303)
        html = io.BytesIO(b"<h1>Resultados</h1>")
        html.status = 200
        html.headers = {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}
        pdf = io.BytesIO(b"%PDF-student-resolution")
        pdf.status = 200
        pdf.headers = {
            "Content-Type": "application/pdf",
            "Content-Disposition": 'inline; filename="resolucao-42.pdf"',
            "Cache-Control": "no-store",
        }
        secret = "test-grades-proxy-secret"
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {
                "GRADES_SERVICE_URL": "http://grades.example",
                "GRADES_PROXY_SECRET": secret,
            }),
            patch.object(proxy_app.service_http, "open", side_effect=[html, pdf]) as fetch,
        ):
            results = self.client.get("/grades/results")
            resolution = self.client.get(
                "/grades/results/42/resolution.pdf?student_id=999&sheet_id=888",
            )

        self.assertEqual((results.status_code, results.data), (200, b"<h1>Resultados</h1>"))
        self.assertEqual(results.headers["Cache-Control"], "no-store")
        self.assertEqual(resolution.headers["Cache-Control"], "no-store")
        self.assertEqual(resolution.status_code, 200)
        self.assertEqual(resolution.data, b"%PDF-student-resolution")
        self.assertEqual(resolution.mimetype, "application/pdf")
        self.assertEqual(
            resolution.headers["Content-Disposition"],
            'inline; filename="resolucao-42.pdf"',
        )
        self.assertEqual(fetch.call_count, 2)

        first_request, second_request = (item.args[0] for item in fetch.call_args_list)
        self.assertEqual(first_request.full_url, "http://grades.example/results")
        self.assertEqual(
            second_request.full_url,
            "http://grades.example/results/42/resolution.pdf?student_id=999&sheet_id=888",
        )
        for outgoing in (first_request, second_request):
            token = outgoing.get_header("Authorization").removeprefix("Bearer ")
            self.assertEqual(
                URLSafeTimedSerializer(
                    secret, salt="grades.student-results",
                ).loads(token, max_age=60),
                "2001",
            )
        self.assertEqual(second_request.get_header("Accept"), "application/pdf")

    def test_student_review_request_is_forwarded_with_signed_grades_identity(self):
        self.assertEqual(self.login(self.client, roles=("Student",)).status_code, 303)
        upstream = io.BytesIO(b'{"review_request_id":"81","status":"requested"}')
        upstream.status = 201
        upstream.headers = {"Content-Type": "application/json"}
        secret = "test-grades-proxy-secret"
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {
                "GRADES_SERVICE_URL": "http://grades.example",
                "GRADES_PROXY_SECRET": secret,
            }),
            patch.object(proxy_app.service_http, "open", return_value=upstream) as fetch,
        ):
            response = self.client.post("/grades/results/42/review")

        self.assertEqual(response.status_code, 201)
        outgoing = fetch.call_args.args[0]
        self.assertEqual(outgoing.full_url, "http://grades.example/results/42/review")
        self.assertEqual(outgoing.get_method(), "POST")
        token = outgoing.get_header("Authorization").removeprefix("Bearer ")
        self.assertEqual(
            URLSafeTimedSerializer(
                secret, salt="grades.student-results",
            ).loads(token, max_age=60),
            "2001",
        )

    def test_administrator_schedules_results_release_with_signed_correction_identity(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        upstream = io.BytesIO(b"")
        upstream.status = 303
        upstream.headers = {"Location": "/assignments?exam_id=42"}
        secret = "test-correction-proxy-secret"
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {
                "CORRECTION_SERVICE_URL": "http://correction.example",
                "CORRECTION_PROXY_SECRET": secret,
            }),
            patch.object(proxy_app.service_http, "open", return_value=upstream) as fetch,
        ):
            response = self.client.post("/correction/results/publication", data={
                "exam_id": "42",
                "release_at": "2030-07-15T10:00",
            })

        self.assertEqual(response.status_code, 303)
        outgoing = fetch.call_args.args[0]
        self.assertEqual(outgoing.full_url, "http://correction.example/results/publication")
        self.assertEqual(outgoing.get_method(), "POST")
        token = outgoing.get_header("Authorization").removeprefix("Bearer ")
        self.assertEqual(
            URLSafeTimedSerializer(
                secret, salt="correction.administrator",
            ).loads(token, max_age=60),
            "2001",
        )

    def test_administrator_can_manage_delivered_sheets_through_portal(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        page = io.BytesIO(b"Cadernos entregues")
        page.status = 200
        page.headers = {"Content-Type": "text/html"}
        redirect_response = HTTPError("http://correction.example/results/publication", 303, "See Other",
                                      {"Location": "/results/publication?exam_id=42"}, None)
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"CORRECTION_SERVICE_URL": "http://correction.example"}),
            patch.object(proxy_app.service_http, "open", side_effect=[page, redirect_response]) as fetch,
        ):
            path = "/correction/results/publication"
            self.assertEqual(self.client.get(path + "?exam_id=42").status_code, 200)
            result = self.client.post(path, data={"exam_id": "42", "action": "record_incident", "sheet_id": "41", "reason": "lost"})
        self.assertEqual(result.status_code, 303)
        self.assertEqual(result.location, path + "?exam_id=42")
        self.assertEqual(fetch.call_args_list[0].args[0].full_url, "http://correction.example/results/publication?exam_id=42")

    def test_review_success_redirects_are_forwarded_to_the_portal(self):
        cases = (
            ("Student", "/grades/results/42/review", "/results?review_requested=1",
             "/grades/results?review_requested=1"),
            ("Administrator", "/correction/reviews", "/reviews?assigned=1",
             "/correction/reviews?assigned=1"),
            ("Administrator", "/correction/scans/7/confirm-review", "/scans?review_confirmed=1",
             "/correction/scans?review_confirmed=1"),
            ("Professor", "/correction/review-answers/7/correct", "/review-answers?saved=1",
             "/correction/review-answers?saved=1"),
            ("Professor", "/correction/review-answers/7/correct", "/review-answers/7/correct/success",
             "/correction/review-answers/7/correct/success"),
            ("Professor", "/correction/answers/7/correct", "/answers/7/correct?damage_reported=1",
             "/correction/answers/7/correct?damage_reported=1"),
        )
        for role, path, location, expected in cases:
            with self.subTest(role=role, location=location):
                client = proxy_app.app.test_client()
                self.assertEqual(self.login(client, roles=(role,)).status_code, 303)
                upstream = io.BytesIO(b"")
                upstream.status = 303
                upstream.headers = {"Location": location}
                with (
                    patch.object(proxy_app, "time", return_value=10_001),
                    patch.dict(proxy_app.app.config, {"GRADES_PROXY_SECRET": "test-grades-secret"}),
                    patch.object(proxy_app.service_http, "open", return_value=upstream),
                ):
                    response = client.post(path)
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.location, expected)

    def test_scan_review_confirmation_rejects_other_roles_and_unexpected_redirects(self):
        professor = proxy_app.app.test_client()
        self.assertEqual(self.login(professor, roles=("Professor",)).status_code, 303)
        with patch.object(proxy_app, "time", return_value=10_001):
            self.assertEqual(professor.post("/correction/scans/7/confirm-review").status_code, 403)

        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        for location in ("https://attacker.example/scans", "//attacker.example/scans", "/reviews"):
            with self.subTest(location=location):
                upstream = io.BytesIO(b"")
                upstream.status = 303
                upstream.headers = {"Location": location}
                with (
                    patch.object(proxy_app, "time", return_value=10_001),
                    patch.object(proxy_app.service_http, "open", return_value=upstream),
                ):
                    response = self.client.post("/correction/scans/7/confirm-review")
                self.assertEqual(response.status_code, 502)

    def test_forwarded_requests_log_the_authenticated_user_and_safe_paths(self):
        self.assertEqual(self.login(self.client, roles=("Student",)).status_code, 303)
        events = []
        html = b"<h1>As minhas provas</h1>"
        upstream = io.BytesIO(html)
        upstream.status = 200
        upstream.headers = {"Content-Type": "text/html; charset=utf-8"}

        def log_event(outgoing, timeout):
            self.assertEqual(outgoing.full_url, "http://log.test/internal/events")
            events.append(json.loads(outgoing.data))
            response = io.BytesIO(b'{"event_id":"2"}')
            response.status = 201
            return response

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {
                "ADMIN_SERVICE_URL": "http://admin.test",
                "LOG_SERVICE_URL": "http://log.test",
                "LOG_SERVICE_SECRET": "test-log-secret",
            }),
            patch.object(proxy_app, "urlopen", side_effect=log_event),
            patch.object(proxy_app.service_http, "open", return_value=upstream) as forward,
        ):
            response = self.client.get("/my-exams?private-query=value", headers={"X-Log-Actor": "forged"})

        self.assertEqual((response.status_code, response.data), (200, html))
        self.assertEqual(forward.call_count, 1)
        token = forward.call_args.args[0].get_header("X-log-actor")
        self.assertEqual(URLSafeTimedSerializer("test-log-secret", salt="log.actor").loads(token), "2001")
        self.assertEqual(events, [
            {
                "client": "browser",
                "server": "proxy",
                "endpoint": {"method": "GET", "path": "/my-exams"},
                "user_id": "2001",
                "resource": None,
            },
            {
                "client": "proxy",
                "server": "admin",
                "endpoint": {"method": "GET", "path": "/internal/student-exams"},
                "user_id": "2001",
                "resource": None,
            },
        ])

    def test_internal_lookup_preserves_actor_and_logs_resource_without_duplicate_ingress(self):
        actor = URLSafeTimedSerializer("test-log-secret", salt="log.actor").dumps("2001")
        upstream = io.BytesIO(b'[{"professor_id":"82001","name":"Professor"}]')
        upstream.status = 200
        log_reply = io.BytesIO(b'{"event_id":"1"}')
        log_reply.status = 201
        with (
            patch.dict(proxy_app.app.config, {"LOG_SERVICE_SECRET": "test-log-secret"}),
            patch.object(proxy_app, "urlopen", return_value=log_reply) as log,
            patch.object(proxy_app.service_http, "open", return_value=upstream),
        ):
            response = self.client.get("/internal/user/professors?course_id=7", headers={
                "Authorization": "Bearer test-correction-secret", "X-Log-Actor": actor,
            })
        self.assertEqual(response.status_code, 200)
        log.assert_called_once()
        self.assertEqual(json.loads(log.call_args.args[0].data), {
            "client": "proxy", "server": "user",
            "endpoint": {"method": "GET", "path": "/internal/professors"},
            "user_id": "2001", "resource": {"type": "course", "id": "7"},
        })

    def test_unknown_route_and_wrong_method_keep_the_authenticated_actor_in_the_log(self):
        self.assertEqual(self.login(self.client, roles=("Student",)).status_code, 303)
        events = []

        def capture(outgoing, timeout):
            events.append(json.loads(outgoing.data))
            response = io.BytesIO(b'{"event_id":"1"}')
            response.status = 201
            return response

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"LOG_SERVICE_SECRET": "test-log-secret"}),
            patch.object(proxy_app, "urlopen", side_effect=capture),
        ):
            self.assertEqual(self.client.get("/correction/internal/exams/42/sheets/701/correction.pdf").status_code, 404)
            self.assertEqual(self.client.get("/logout").status_code, 405)
        self.assertEqual([event["user_id"] for event in events], ["2001", "2001"])
        self.assertEqual(events[0]["resource"], {"type": "sheet", "id": "701"})

    def test_student_exams_requires_an_active_student_session(self):
        with patch.object(proxy_app.service_http, "open") as fetch:
            anonymous = self.client.get("/my-exams")
            self.assertEqual((anonymous.status_code, anonymous.location), (302, "/login"))

            for role in ("Administrator", "Professor", "Exam invigilator"):
                with self.subTest(role=role):
                    self.assertEqual(self.login(self.client, roles=(role,)).status_code, 303)
                    with patch.object(proxy_app, "time", return_value=10_001):
                        self.assertEqual(self.client.get("/my-exams").status_code, 403)

            self.assertEqual(self.login(self.client, roles=("Student",)).status_code, 303)
            with patch.object(proxy_app, "time", return_value=10_030):
                expired = self.client.get("/my-exams")
            self.assertEqual((expired.status_code, expired.location), (302, "/login"))
            fetch.assert_not_called()

    def test_student_exams_hides_admin_error_page_when_the_service_fails(self):
        self.assertEqual(self.login(self.client, roles=("Student",)).status_code, 303)
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"ADMIN_PROXY_SECRET": None, "ADMIN_SERVICE_URL": "http://admin.example"}),
            patch.object(proxy_app.service_http, "open") as fetch,
        ):
            missing = self.client.get("/my-exams")
        self.assertEqual(missing.status_code, 503)
        self.assertIn("Não foi possível estabelecer a ligação autenticada ao serviço de administração.", missing.text)
        fetch.assert_not_called()

        forbidden = HTTPError(
            "http://admin.example/internal/student-exams", 403, "Forbidden", {},
            io.BytesIO(b"<a>Agendar exame</a>"),
        )
        for reply in (
            forbidden, URLError("Connection refused"),
        ):
            with (
                self.subTest(reply=reply),
                patch.object(proxy_app, "time", return_value=10_001),
                patch.dict(proxy_app.app.config, {"ADMIN_PROXY_SECRET": "test-admin-secret"}),
                patch.object(proxy_app.service_http, "open", side_effect=[reply]),
            ):
                response = self.client.get("/my-exams")
            self.assertEqual(response.status_code, 503)
            self.assertIn("O serviço de administração está indisponível.", response.text)
            self.assertNotIn("Agendar exame", response.text)

    def test_role_selection_accepts_only_assigned_roles_and_keeps_the_session(self):
        self.assertEqual(self.login(self.client).status_code, 303)
        token = self.client.get_cookie("proxy_session").value
        token_hash = proxy_app.hash_session_token(token)
        menus = {
            "Professor": b"Respostas por corrigir",
            "Exam invigilator": None,
        }

        with patch.object(proxy_app, "time", return_value=10_001):
            for role, operation in menus.items():
                with self.subTest(role=role):
                    response = self.client.post("/session/role", data={"role": role})
                    self.assertEqual(response.status_code, 303)
                    destination = "/exam-presence/" if role == "Exam invigilator" else "/"
                    self.assertEqual(response.headers["Location"], destination)
                    self.assertNotIn("Set-Cookie", response.headers)
                    with self.sessions() as database:
                        current = database.get(proxy_app.ProxySession, token_hash)
                        self.assertEqual(current.active_role, role)
                        self.assertEqual(current.expires_at, 10_030)
                    home = self.client.get("/")
                    if role == "Exam invigilator":
                        self.assertEqual((home.status_code, home.location), (302, destination))
                    else:
                        self.assertIn(operation, home.data)
                        self.assertNotIn(b"Escolhe o teu papel", home.data)
                        self.assertIn(b'href="/?choose_role=1"', home.data)
                    role_selection = self.client.get("/?choose_role=1")
                    self.assertIn(b"Escolhe o teu papel", role_selection.data)
                    self.assertNotIn(menus["Professor"], role_selection.data)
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
            ("GET", "/admin/dashboard", {"Administrator"}),
            ("GET", "/grades/results/42/resolution.pdf", {"Student"}),
        )

        def pdf_response(*args, **kwargs):
            response = io.BytesIO(b"%PDF-test")
            response.status = 200
            response.headers = {"Content-Type": "application/pdf"}
            return response

        with (
            patch.dict(proxy_app.app.config, {
                "ADMIN_SERVICE_URL": "http://admin.test",
                "GRADES_SERVICE_URL": "http://grades.test",
                "GRADES_PROXY_SECRET": "test-grades-proxy-secret",
            }),
            patch.object(proxy_app.service_http, "open", side_effect=pdf_response),
        ):
            for role in ("Administrator", "Student", "Professor", "Exam invigilator"):
                client = proxy_app.app.test_client()
                self.assertEqual(self.login(client, roles=(role,)).status_code, 303)
                with patch.object(proxy_app, "time", return_value=10_001):
                    for method, path, allowed_roles in cases:
                        with self.subTest(role=role, method=method, path=path):
                            response = client.open(path, method=method)
                            expected = 200 if role in allowed_roles else 403
                            self.assertEqual(response.status_code, expected)

    def test_proxy_listener_uses_the_configured_host(self):
        with (
            patch.dict(proxy_app.app.config, {"PROXY_HOST": "192.168.1.20"}),
            patch.object(proxy_app.app, "run") as run,
        ):
            proxy_app.run_proxy()

        run.assert_called_once_with(host="192.168.1.20", port=5000)

    def test_portal_operations_check_the_selected_role_not_all_assigned_roles(self):
        self.assertEqual(self.login(self.client).status_code, 303)
        with patch.object(proxy_app, "time", return_value=10_001):
            forbidden = self.client.get("/correction/answers")
            self.assertEqual(forbidden.status_code, 403)
            self.assertIn('<html lang="pt-PT">', forbidden.text)
            self.assertIn("A tua sessão não tem permissão para esta operação.", forbidden.text)
            self.assertEqual(self.client.get("/exam-presence/").status_code, 403)

            self.assertEqual(self.client.post("/session/role", data={"role": "Professor"}).status_code, 303)
            with patch.dict(proxy_app.app.config, {"CORRECTION_PROXY_SECRET": None}):
                unavailable = self.client.get("/correction/answers/corrected")
            self.assertEqual(unavailable.status_code, 503)
            self.assertIn("Falta configurar a ligação autenticada ao serviço de correção.", unavailable.text)
            self.assertEqual(self.client.get("/exam-presence/?role=Exam+invigilator").status_code, 403)

            self.assertEqual(self.client.post("/session/role", data={"role": "Exam invigilator"}).status_code, 303)
            self.assertEqual(self.client.get("/").location, "/exam-presence/")
            self.assertEqual(self.client.get("/correction/answers").status_code, 403)
            self.assertEqual(self.client.get("/correction/answers/corrected").status_code, 403)

    def test_invigilator_login_redirects_directly_to_the_presence_page(self):
        response = self.login(self.client, roles=("Exam invigilator",))
        self.assertEqual((response.status_code, response.location), (303, "/exam-presence/"))
        with patch.object(proxy_app, "time", return_value=10_001):
            self.assertEqual(self.client.get("/?choose_role=1").location, "/exam-presence/")
        anonymous = proxy_app.app.test_client().get("/exam-presence/")
        self.assertEqual((anonymous.status_code, anonymous.location), (302, "/login"))

    def test_presence_page_receives_role_switch_context_only_for_dual_roles(self):
        for roles in (("Exam invigilator",), ("Professor", "Exam invigilator")):
            with self.subTest(roles=roles):
                client = proxy_app.app.test_client()
                login = self.login(client, roles=roles)
                upstream = io.BytesIO(b"<h1>Registar presenca</h1>")
                upstream.status = 200
                upstream.headers = {"Content-Type": "text/html; charset=utf-8"}
                with (
                    patch.object(proxy_app, "time", return_value=10_001),
                    patch.dict(proxy_app.app.config, {
                        "EXAM_PRESENCE_SERVICE_URL": "http://presence.test:5005",
                        "EXAM_PRESENCE_PROXY_SECRET": "test-proxy-secret",
                    }),
                    patch.object(proxy_app.service_http, "open", return_value=upstream) as forward,
                ):
                    if len(roles) == 2:
                        self.assertEqual(login.location, "/")
                        self.assertIn(b"Escolhe o teu papel", client.get("/").data)
                        self.assertEqual(client.get("/exam-presence/").status_code, 403)
                        selected = client.post("/session/role", data={"role": "Exam invigilator"})
                        self.assertEqual(selected.location, "/exam-presence/")
                    response = client.get("/exam-presence/", headers={"X-Portal-Can-Switch-Role": "1"})

                self.assertEqual(response.status_code, 200)
                forward.assert_called_once()
                sent = forward.call_args.args[0]
                self.assertEqual((sent.get_method(), sent.full_url), ("GET", "http://presence.test:5005/"))
                self.assertEqual(sent.get_header("Authorization"), "Bearer test-proxy-secret")
                self.assertEqual(sent.get_header("X-forwarded-prefix"), "/exam-presence")
                self.assertEqual(sent.get_header("X-portal-can-switch-role"), "1" if len(roles) == 2 else None)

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

    def test_presence_post_requires_an_active_invigilator_session(self):
        route = "/exam-presence/api/presences"
        with patch.object(proxy_app.service_http, "open") as forward:
            anonymous = self.client.post(route, json={})
            self.assertEqual(anonymous.status_code, 401)
            self.assertEqual(anonymous.get_json(), {"error": "authentication_required"})

            self.assertEqual(self.login(self.client).status_code, 303)
            with patch.object(proxy_app, "time", return_value=10_001):
                self.assertEqual(self.client.post(route, json={}).status_code, 403)
                self.assertEqual(self.client.post("/session/role", data={"role": "Professor"}).status_code, 303)
                forbidden = self.client.post(route, json={})
                self.assertEqual(forbidden.status_code, 403)
                self.assertEqual(forbidden.get_json(), {"error": "forbidden"})

            with patch.object(proxy_app, "time", return_value=10_030):
                expired = self.client.post(route, json={})
                self.assertEqual(expired.status_code, 401)
                self.assertEqual(expired.get_json(), {"error": "authentication_required"})
                self.assertIsNone(self.client.get_cookie("proxy_session"))
            forward.assert_not_called()

    def test_invigilator_can_submit_a_presence_and_receive_json_through_portal(self):
        self.assertEqual(self.login(self.client, roles=("Exam invigilator",)).status_code, 303)
        route = "/exam-presence/api/presences"
        service_route = "http://presence.test:5005/api/presences"
        delivery = {"exam_id": "42", "civil_id_number": "01234567", "qr": "702:7"}
        stored = {"exam_id": "42", "student_id": "17", "sheet_id": "702", "registered_at": "2030-01-15T10:30:00+00:00"}
        content_type = {"Content-Type": "application/json"}
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {
                "EXAM_PRESENCE_SERVICE_URL": "http://presence.test:5005",
                "EXAM_PRESENCE_PROXY_SECRET": "test-proxy-secret",
            }),
        ):
            for status, body in ((201, stored), (200, stored), (409, {"error": "sheet_already_assigned"})):
                upstream = io.BytesIO(json.dumps(body).encode())
                upstream.status = status
                upstream.headers = content_type
                with self.subTest(status=status), patch.object(proxy_app.service_http, "open") as forward:
                    if status == 409:
                        forward.side_effect = HTTPError(service_route, status, "", content_type, upstream)
                    else:
                        forward.return_value = upstream
                    response = self.client.post(route, json=delivery, headers={"Authorization": "Bearer browser-value"})

                    self.assertEqual(response.status_code, status)
                    self.assertEqual(response.get_json(), body)
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    sent = forward.call_args.args[0]
                    self.assertEqual((sent.get_method(), sent.full_url), ("POST", service_route))
                    self.assertEqual(sent.get_header("Authorization"), "Bearer test-proxy-secret")
                    self.assertEqual(sent.get_header("Accept"), "application/json")
                    self.assertIsNone(sent.get_header("Cookie"))
                    self.assertEqual(json.loads(sent.data), delivery)

    def test_administrator_can_open_admin_home_through_portal(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        homepage = b'<a href="/admin/exams">Exames agendados</a>'
        upstream = io.BytesIO(homepage)
        upstream.status = 200
        upstream.headers = {"Content-Type": "text/html; charset=utf-8"}

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"ADMIN_SERVICE_URL": "http://admin.example:5002"}),
            patch.object(proxy_app.service_http, "open", return_value=upstream) as forward,
        ):
            response = self.client.get("/admin/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, homepage)
        forward.assert_called_once()
        upstream_request = forward.call_args.args[0]
        self.assertEqual(upstream_request.full_url, "http://admin.example:5002/")
        self.assertEqual(upstream_request.get_method(), "GET")
        self.assertEqual(upstream_request.get_header("X-forwarded-prefix"), "/admin")

    def test_administrator_menu_links_to_available_workflows(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        with patch.object(proxy_app, "time", return_value=10_001):
            response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('<h3 class="ui header">Serviço de administração</h3>', html)
        self.assertIn('<h3 class="ui header">Serviço de correção</h3>', html)
        self.assertIn('<a href="/admin/enrollments">Alunos Inscritos</a>', html)
        self.assertIn('<a href="/admin/exams">Inscrever alunos</a>', html)
        self.assertIn('<a href="/admin/exams">Pedir a impressão de cadernos</a>', html)
        self.assertIn('<a href="/admin/dashboard">Consultar estatísticas dos exames</a>', html)
        self.assertIn('<a href="/correction/">Progresso da correção</a>', html)
        self.assertIn('<a href="/correction/assignments">Atribuir professores e publicar resultados</a>', html)
        self.assertNotIn("<li class=\"item\">Inscrever alunos</li>", html)
        self.assertIn("Para inscrever alunos ou pedir a impressão", html)

    def test_administrator_can_open_exam_statistics_dashboard_through_portal(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        dashboard = b'<h2>Estatisticas por exame</h2>'
        upstream = io.BytesIO(dashboard)
        upstream.status = 200
        upstream.headers = {"Content-Type": "text/html; charset=utf-8"}

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"ADMIN_SERVICE_URL": "http://admin.example:5002"}),
            patch.dict(proxy_app.app.config, {"ADMIN_PROXY_SECRET": "admin-proxy-secret"}),
            patch.object(proxy_app.service_http, "open", return_value=upstream) as forward,
        ):
            response = self.client.get("/admin/dashboard")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, dashboard)
        forward.assert_called_once()
        upstream_request = forward.call_args.args[0]
        self.assertEqual(upstream_request.full_url, "http://admin.example:5002/dashboard")
        self.assertEqual(upstream_request.get_method(), "GET")
        self.assertEqual(forward.call_args.kwargs["timeout"], 30)
        self.assertEqual(upstream_request.get_header("X-forwarded-prefix"), "/admin")
        self.assertEqual(upstream_request.get_header("Authorization"), "Bearer admin-proxy-secret")

    def test_administrator_can_open_exam_list_through_portal(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        page = "<h2>Exames agendados</h2><p>Matemática A</p>".encode("utf-8")
        upstream = io.BytesIO(page)
        upstream.status = 200
        upstream.headers = {
            "Content-Type": "text/html; charset=utf-8",
            "Content-Language": "pt-PT",
            "Set-Cookie": "admin_session=test",
        }

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"ADMIN_SERVICE_URL": "http://admin.example:5002/"}),
            patch.object(proxy_app.service_http, "open", return_value=upstream) as forward,
        ):
            home = self.client.get("/")
            self.assertIn(b'href="/admin/exams">Exames agendados</a>', home.data)
            response = self.client.get("/admin/exams", headers={"X-Forwarded-Prefix": "/other"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, page)
        self.assertEqual(response.headers["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(response.headers["Content-Language"], "pt-PT")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn("Set-Cookie", response.headers)
        forward.assert_called_once()
        upstream_request = forward.call_args.args[0]
        self.assertEqual(upstream_request.full_url, "http://admin.example:5002/exams")
        self.assertEqual(upstream_request.get_method(), "GET")
        self.assertEqual(upstream_request.get_header("X-forwarded-prefix"), "/admin")
        self.assertIsNone(upstream_request.get_header("Cookie"))

    def test_administrator_can_open_correction_home_through_portal(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        homepage = b'<a href="/correction/scans">Digitalizacoes</a>'
        upstream = io.BytesIO(homepage)
        upstream.status = 200
        upstream.headers = {"Content-Type": "text/html; charset=utf-8"}

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"CORRECTION_SERVICE_URL": "http://correction.example:5004"}),
            patch.object(proxy_app.service_http, "open", return_value=upstream) as forward,
        ):
            response = self.client.get("/correction/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, homepage)
        forward.assert_called_once()
        upstream_request = forward.call_args.args[0]
        self.assertEqual(upstream_request.full_url, "http://correction.example:5004/")
        self.assertEqual(upstream_request.get_method(), "GET")
        self.assertEqual(upstream_request.get_header("X-forwarded-prefix"), "/correction")

    def test_administrator_can_retry_pending_grades_through_portal(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        correction_url = "http://correction.example:5004"
        retried = HTTPError(
            f"{correction_url}/grades/retry", 303, "See Other", {"Location": "/?grades_retried=1"}, None,
        )

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"CORRECTION_SERVICE_URL": correction_url}),
            patch.object(proxy_app.service_http, "open", side_effect=retried) as forward,
        ):
            response = self.client.post("/correction/grades/retry")

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["Location"], "/correction/?grades_retried=1")
        forward.assert_called_once()
        upstream = forward.call_args.args[0]
        self.assertEqual(upstream.full_url, f"{correction_url}/grades/retry")
        self.assertEqual(upstream.get_method(), "POST")
        signer = URLSafeTimedSerializer(proxy_app.app.config["CORRECTION_PROXY_SECRET"], salt="correction.administrator")
        token = upstream.get_header("Authorization").split()[1]
        self.assertEqual(signer.loads(token, max_age=60), "2001")

    def test_forwarded_pages_require_an_authorized_session(self):
        routes = (
            ("GET", "/admin/"),
            ("GET", "/admin/exams"),
            ("GET", "/admin/exams/schedule"),
            ("POST", "/admin/exams/schedule"),
            ("GET", "/admin/exams/success"),
            ("GET", "/admin/exams/42/enroll"),
            ("POST", "/admin/exams/42/enroll"),
            ("GET", "/admin/enrollments"),
            ("GET", "/admin/enrollments/success?count=1"),
            ("POST", "/admin/exams/42/order-printing"),
            ("GET", "/admin/exams/printing/success"),
            ("GET", "/correction/"),
            ("POST", "/correction/grades/retry"),
            ("GET", "/correction/assignments"),
            ("POST", "/correction/assignments"),
            ("GET", "/correction/assignments/success"),
            ("GET", "/correction/scans/upload"),
            ("POST", "/correction/scans/upload"),
            ("GET", "/correction/scans/success?scan_id=1"),
            ("GET", "/correction/scans"),
            ("GET", "/correction/scans/9/original.pdf"),
            ("GET", "/correction/scans/9/validation.csv"),
        )
        with patch.object(proxy_app.service_http, "open") as forward:
            for method, path in routes:
                anonymous = self.client.open(path, method=method)
                self.assertEqual(anonymous.status_code, 303 if method == "POST" else 302)
                self.assertEqual(anonymous.headers["Location"], "/login")

            self.assertEqual(self.login(self.client, roles=("Student",)).status_code, 303)
            with patch.object(proxy_app, "time", return_value=10_001):
                for method, path in routes:
                    self.assertEqual(self.client.open(path, method=method).status_code, 403)
                self.assertNotIn(b'href="/admin/exams"', self.client.get("/").data)
                self.assertNotIn(b'href="/admin/exams/schedule"', self.client.get("/").data)
                self.assertNotIn(b'href="/admin/enrollments"', self.client.get("/").data)
                self.assertNotIn(b'href="/printing/exams"', self.client.get("/").data)
                self.assertNotIn(b'href="/correction/assignments"', self.client.get("/").data)
                self.assertNotIn(b'href="/correction/scans/upload"', self.client.get("/").data)
                self.assertNotIn(b'href="/correction/scans"', self.client.get("/").data)

            self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
            with patch.object(proxy_app, "time", return_value=10_030):
                self.assertEqual(self.client.get("/admin/exams").status_code, 302)
            forward.assert_not_called()

    def test_administrator_can_submit_exam_schedule_and_follow_confirmation(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        admin_url = "http://admin.example"
        form_page = io.BytesIO(b'<form method="post"><select name="course_id"></select></form>')
        confirmation = io.BytesIO(b"Exame agendado com sucesso.")
        for page in (form_page, confirmation):
            page.status = 200
            page.headers = {"Content-Type": "text/html; charset=utf-8"}
        scheduled = HTTPError(
            f"{admin_url}/exams/schedule", 302, "Found", {"Location": "/exams/success"}, None,
        )
        exam = {
            "course_id": "7", "date": "2027-01-20T10:00",
            "enrollment_deadline": "2027-01-20T09:00",
        }

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"ADMIN_SERVICE_URL": admin_url}),
            patch.object(proxy_app.service_http, "open", side_effect=[form_page, scheduled, confirmation]) as forward,
        ):
            self.assertIn(b'href="/admin/exams/schedule">Agendar exames</a>', self.client.get("/").data)
            form = self.client.get("/admin/exams/schedule")
            self.assertEqual(form.status_code, 200)
            self.assertIn(b'<select name="course_id">', form.data)
            result = self.client.post("/admin/exams/schedule", data=exam, follow_redirects=True)

        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.request.path, "/admin/exams/success")
        self.assertIn(b"Exame agendado com sucesso.", result.data)
        self.assertEqual(result.history[0].status_code, 302)
        self.assertEqual(result.history[0].headers["Location"], "/admin/exams/success")

        requests = [call.args[0] for call in forward.call_args_list]
        self.assertEqual(
            [(upstream.get_method(), upstream.full_url) for upstream in requests],
            [("GET", f"{admin_url}/exams/schedule"), ("POST", f"{admin_url}/exams/schedule"),
             ("GET", f"{admin_url}/exams/success")],
        )
        submitted = requests[1]
        self.assertEqual(submitted.get_header("Content-type"), "application/x-www-form-urlencoded")
        self.assertEqual(parse_qs(submitted.data.decode("ascii")), {field: [value] for field, value in exam.items()})
        self.assertIsNone(submitted.get_header("Cookie"))

    def test_schedule_does_not_forward_unexpected_redirects_to_the_browser(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        unexpected = HTTPError(
            "http://admin.example/exams/schedule", 302, "Found",
            {"Location": "http://admin.example/elsewhere"}, None,
        )
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.object(proxy_app.service_http, "open", side_effect=unexpected) as forward,
        ):
            response = self.client.post("/admin/exams/schedule", data={"course_id": "7"})
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("Location", response.headers)
        forward.assert_called_once()

    def test_administrator_can_upload_enrollment_csv_and_see_import_count(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        admin_url = "http://admin.example"
        form_page = io.BytesIO(b'<form method="post" enctype="multipart/form-data"></form>')
        confirmation = io.BytesIO(b"1 aluno inscrito com sucesso.")
        for page in (form_page, confirmation):
            page.status = 200
            page.headers = {"Content-Type": "text/html; charset=utf-8"}
        enrolled = HTTPError(
            f"{admin_url}/exams/42/enroll", 302, "Found",
            {"Location": "/admin/enrollments/success?count=1"}, None,
        )
        body = (
            b'--adint-csv\r\nContent-Disposition: form-data; name="file"; filename="alunos.csv"\r\n'
            b'Content-Type: text/csv\r\n\r\nstudent_id\r\n2001\r\n\r\n--adint-csv--\r\n'
        )
        content_type = "multipart/form-data; boundary=adint-csv"
        upload_path = "/admin/exams/42/enroll"

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"ADMIN_SERVICE_URL": admin_url}),
            patch.object(proxy_app.service_http, "open", side_effect=[form_page, enrolled, confirmation]) as forward,
        ):
            form = self.client.get(upload_path)
            self.assertEqual(form.status_code, 200)
            self.assertIn(b'enctype="multipart/form-data"', form.data)
            result = self.client.post(upload_path, content_type=content_type, data=body, follow_redirects=True)

        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.history[0].headers["Location"], "/admin/enrollments/success?count=1")
        self.assertIn(b"1 aluno inscrito com sucesso.", result.data)
        requests = [call.args[0] for call in forward.call_args_list]
        self.assertEqual(
            [(upstream.get_method(), upstream.full_url) for upstream in requests],
            [("GET", f"{admin_url}/exams/42/enroll"), ("POST", f"{admin_url}/exams/42/enroll"),
             ("GET", f"{admin_url}/enrollments/success?count=1")],
        )
        self.assertEqual(requests[1].data, body)
        self.assertEqual(requests[1].get_header("Content-type"), content_type)
        self.assertEqual(forward.call_args_list[1].kwargs["timeout"], 15)

    def test_administrator_can_open_enrollment_list_through_portal(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        page = "<h2>Inscrições de alunos</h2>".encode("utf-8")
        upstream = io.BytesIO(page)
        upstream.status = 200
        upstream.headers = {"Content-Type": "text/html; charset=utf-8"}

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"ADMIN_SERVICE_URL": "http://admin.example"}),
            patch.object(proxy_app.service_http, "open", return_value=upstream) as forward,
        ):
            self.assertIn(b'href="/admin/enrollments"', self.client.get("/").data)
            response = self.client.get("/admin/enrollments")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, page)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        forward.assert_called_once()
        self.assertEqual(forward.call_args.args[0].full_url, "http://admin.example/enrollments")
        self.assertEqual(forward.call_args.args[0].get_method(), "GET")

    def test_administrator_can_order_printing_and_follow_confirmation(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        admin_url = "http://admin.example"
        confirmation_path = "/admin/exams/printing/success"
        ordered = HTTPError(
            f"{admin_url}/exams/42/order-printing", 302, "Found", {"Location": confirmation_path}, None,
        )
        confirmation = io.BytesIO("Pedido de impressão enviado com sucesso.".encode("utf-8"))
        confirmation.status = 200
        confirmation.headers = {"Content-Type": "text/html; charset=utf-8"}

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"ADMIN_SERVICE_URL": admin_url}),
            patch.object(proxy_app.service_http, "open", side_effect=[ordered, confirmation]) as forward,
        ):
            result = self.client.post("/admin/exams/42/order-printing", follow_redirects=True)

        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.request.path, confirmation_path)
        self.assertEqual(result.history[0].headers["Location"], confirmation_path)
        self.assertIn("Pedido de impressão enviado com sucesso.", result.text)
        order_call, confirmation_call = forward.call_args_list
        self.assertEqual(order_call.args[0].full_url, f"{admin_url}/exams/42/order-printing")
        self.assertEqual(order_call.args[0].get_method(), "POST")
        self.assertEqual(order_call.kwargs["timeout"], 100)
        self.assertEqual(confirmation_call.args[0].full_url, f"{admin_url}/exams/printing/success")
        self.assertEqual(confirmation_call.args[0].get_method(), "GET")
        self.assertEqual(confirmation_call.kwargs["timeout"], 5)

    def test_printing_pages_are_not_exposed_through_the_proxy(self):
        routes = (
            ("GET", "/printing/"),
            ("GET", "/printing/exams"),
            ("GET", "/printing/exams/42/pdf"),
            ("POST", "/printing/exams/42/pdf/save"),
            ("GET", "/printing/exams/pdf/saved"),
            ("POST", "/printing/RPC2"),
        )
        with patch.object(proxy_app.service_http, "open") as forward:
            for method, path in routes:
                self.assertEqual(self.client.open(path, method=method).status_code, 404)

            self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
            with patch.object(proxy_app, "time", return_value=10_001):
                self.assertNotIn(b'href="/printing/exams"', self.client.get("/").data)
                for method, path in routes:
                    self.assertEqual(self.client.open(path, method=method).status_code, 404)
            forward.assert_not_called()

    def test_original_scan_pdf_preserves_partial_response(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        pdf = io.BytesIO(b"%PDF-")
        pdf.status = 206
        pdf.headers = {
            "Content-Type": "application/pdf",
            "Content-Range": "bytes 0-4/100",
            "Accept-Ranges": "bytes",
            "Content-Length": "5",
        }
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.object(proxy_app.service_http, "open", return_value=pdf) as forward,
            self.client.get("/correction/scans/42/original.pdf", headers={"Range": "bytes=0-4"}) as response,
        ):
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.data, b"%PDF-")
            self.assertEqual(response.headers["Content-Range"], "bytes 0-4/100")
            self.assertEqual(response.headers["Accept-Ranges"], "bytes")
            self.assertEqual(forward.call_args.args[0].get_header("Range"), "bytes=0-4")

    def test_administrator_can_assign_a_professor_and_follow_confirmation(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        correction_url = "http://correction.example:5004"
        path = "/correction/assignments"
        success_path = f"{path}/success"
        form_page = io.BytesIO(f'<form method="post" action="{path}"></form>'.encode())
        confirmation = io.BytesIO("Atribuição do professor guardada com sucesso.".encode("utf-8"))
        for page in (form_page, confirmation):
            page.status = 200
            page.headers = {"Content-Type": "text/html; charset=utf-8"}
        assigned = HTTPError(
            f"{correction_url}/assignments", 302, "Found", {"Location": success_path}, None,
        )
        assignment = {"exam_id": "9223372036854775807", "professor_id": "2001", "question_number": "2"}

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"CORRECTION_SERVICE_URL": correction_url}),
            patch.object(proxy_app.service_http, "open", side_effect=[form_page, assigned, confirmation]) as forward,
        ):
            self.assertIn(f'href="{path}"'.encode(), self.client.get("/").data)
            self.assertEqual(self.client.get(path).status_code, 200)
            result = self.client.post(path, data=assignment, follow_redirects=True)

        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.history[0].headers["Location"], success_path)
        self.assertIn("Atribuição do professor guardada com sucesso.", result.text)
        requests = [call.args[0] for call in forward.call_args_list]
        self.assertEqual(
            [(upstream.get_method(), upstream.full_url) for upstream in requests],
            [("GET", f"{correction_url}/assignments"), ("POST", f"{correction_url}/assignments"),
             ("GET", f"{correction_url}/assignments/success")],
        )
        self.assertEqual(requests[1].get_header("X-forwarded-prefix"), "/correction")
        self.assertEqual(parse_qs(requests[1].data.decode("ascii")), {k: [v] for k, v in assignment.items()})

    def test_administrator_can_upload_scan_and_see_page_count(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        correction_url = "http://correction.example:5004"
        path = "/correction/scans/upload"
        success_path = "/correction/scans/success?scan_id=1"
        form_page = io.BytesIO(b'<form method="post" enctype="multipart/form-data"></form>')
        confirmation = io.BytesIO("PDF carregado com sucesso. 4 páginas prontas para correção.".encode("utf-8"))
        for page in (form_page, confirmation):
            page.status = 200
            page.headers = {"Content-Type": "text/html; charset=utf-8"}
        uploaded = HTTPError(
            f"{correction_url}/scans/upload", 302, "Found", {"Location": success_path}, None,
        )
        body = (
            b'--adint-scan\r\nContent-Disposition: form-data; name="exam_id"\r\n\r\n42\r\n'
            b'--adint-scan\r\nContent-Disposition: form-data; name="file"; filename="scan.pdf"\r\n'
            b'Content-Type: application/pdf\r\n\r\n%PDF-1.7\x00\xff\r\n--adint-scan--\r\n'
        )
        content_type = "multipart/form-data; boundary=adint-scan"

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {
                "CORRECTION_SERVICE_URL": correction_url, "SCAN_UPLOAD_TIMEOUT_SECONDS": 120,
            }),
            patch.object(proxy_app.service_http, "open", side_effect=[form_page, uploaded, confirmation]) as forward,
        ):
            self.assertIn(f'href="{path}"'.encode(), self.client.get("/").data)
            self.assertIn(b'enctype="multipart/form-data"', self.client.get(path).data)
            result = self.client.post(path, content_type=content_type, data=body, follow_redirects=True)

        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.history[0].headers["Location"], success_path)
        self.assertIn("4 páginas prontas para correção.", result.text)
        form_call, upload_call, confirmation_call = forward.call_args_list
        self.assertEqual(form_call.kwargs["timeout"], 5)
        self.assertEqual(upload_call.kwargs["timeout"], 120)
        self.assertEqual(confirmation_call.kwargs["timeout"], 5)
        self.assertEqual(upload_call.args[0].full_url, f"{correction_url}/scans/upload")
        self.assertEqual(upload_call.args[0].data, body)
        self.assertEqual(upload_call.args[0].get_header("Content-type"), content_type)
        self.assertEqual(confirmation_call.args[0].full_url, f"{correction_url}/scans/success?scan_id=1")

    def test_proxy_rejects_scan_upload_over_correction_limit(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.object(proxy_app.service_http, "open") as forward,
        ):
            response = self.client.post(
                "/correction/scans/upload",
                environ_overrides={"CONTENT_LENGTH": str(50 * 1024 * 1024 + 1)},
            )

        self.assertEqual(response.status_code, 413)
        self.assertIn("excede o limite de 50 MB", response.text)
        forward.assert_not_called()

    def test_scan_validation_csv_requires_administrator_and_preserves_download_headers(self):
        path = "/correction/scans/9/validation.csv"
        contents = b"caderno,estado\r\n1,Validado\r\n"
        report = io.BytesIO(contents)
        report.status = 200
        report.headers = {"Content-Type": "text/csv", "Content-Disposition": "attachment; filename=report.csv"}
        self.login(self.client, roles=("Administrator",))
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.object(proxy_app.service_http, "open", return_value=report) as forward,
            self.client.get(path) as response,
        ):
            self.assertEqual(response.data, contents)
            self.assertEqual(response.mimetype, "text/csv")
            self.assertEqual(response.headers["Content-Disposition"], report.headers["Content-Disposition"])
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            upstream = forward.call_args.args[0]
            self.assertTrue(upstream.full_url.endswith("/scans/9/validation.csv"))
            self.assertEqual(upstream.get_header("Accept"), "text/csv")
            signer = URLSafeTimedSerializer(proxy_app.app.config["CORRECTION_PROXY_SECRET"], salt="correction.administrator")
            self.assertEqual(signer.loads(upstream.get_header("Authorization").split()[1], max_age=60), "2001")
        self.login(self.client, roles=("Professor",))
        with patch.object(proxy_app, "time", return_value=10_001), patch.object(proxy_app.service_http, "open") as forward:
            self.assertEqual(self.client.get(path).status_code, 403)
            forward.assert_not_called()

    def test_printed_pdf_is_restricted_to_administrator_and_forwarded_to_admin(self):
        path = "/admin/exams/12/printed.pdf"
        self.assertEqual(self.client.get(path).status_code, 302)
        contents = b"%PDF-1.7\x00\xff"
        pdf = io.BytesIO(contents)
        pdf.status = 200
        pdf.headers = {
            "Content-Type": "application/pdf",
            "Content-Disposition": "inline; filename=exam_12.pdf",
            "Content-Length": str(len(contents)),
        }
        self.login(self.client, roles=("Administrator",))
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.object(proxy_app.service_http, "open", return_value=pdf) as forward,
            self.client.get(path) as response,
        ):
            self.assertEqual(response.data, contents)
            self.assertEqual(response.mimetype, "application/pdf")
            self.assertEqual(response.headers["Content-Disposition"], "inline; filename=exam_12.pdf")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            upstream = forward.call_args.args[0]
            self.assertTrue(upstream.full_url.endswith("/exams/12/printed.pdf"))
            self.assertEqual(upstream.get_header("Authorization"), f"Bearer {proxy_app.app.config['ADMIN_PROXY_SECRET']}")
        for role in ("Professor", "Student", "Exam invigilator"):
            with self.subTest(role=role):
                self.login(self.client, roles=(role,))
                with patch.object(proxy_app, "time", return_value=10_001), patch.object(proxy_app.service_http, "open") as forward:
                    self.assertEqual(self.client.get(path).status_code, 403)
                    forward.assert_not_called()

    def test_administrator_can_list_scans_and_download_original_pdf(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        correction_url = "http://correction.example:5004"
        pdf_path = "/correction/scans/9/original.pdf"
        html = f'<a href="{pdf_path}">scan.pdf</a>'.encode()
        contents = b"%PDF-1.7\x00\xff"
        listing = io.BytesIO(html)
        listing.status = 200
        listing.headers = {"Content-Type": "text/html; charset=utf-8"}
        pdf = io.BytesIO(contents)
        pdf.status = 200
        pdf.headers = {
            "Content-Type": "application/pdf",
            "Content-Disposition": "attachment; filename=scan.pdf",
            "Content-Length": str(len(contents)),
        }

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"CORRECTION_SERVICE_URL": correction_url}),
            patch.object(proxy_app.service_http, "open", side_effect=[listing, pdf]) as forward,
        ):
            self.assertIn(b'href="/correction/scans"', self.client.get("/").data)
            self.assertEqual(self.client.get("/correction/scans").data, html)
            with self.client.get(pdf_path) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, contents)
                self.assertEqual(response.mimetype, "application/pdf")
                self.assertEqual(response.headers["Content-Disposition"], "attachment; filename=scan.pdf")
                self.assertEqual(response.headers["Cache-Control"], "no-store")

        requests = [call.args[0] for call in forward.call_args_list]
        self.assertEqual([upstream.full_url for upstream in requests], [
            f"{correction_url}/scans", f"{correction_url}/scans/9/original.pdf",
        ])
        signer = URLSafeTimedSerializer(proxy_app.app.config["CORRECTION_PROXY_SECRET"], salt="correction.administrator")
        for upstream in requests:
            token = upstream.get_header("Authorization").split()[1]
            self.assertEqual(signer.loads(token, max_age=60), "2001")
        self.assertEqual(requests[1].get_header("Accept"), "application/pdf")
        self.assertTrue(pdf.closed)

        self.assertEqual(self.login(self.client, roles=("Professor",)).status_code, 303)
        with patch.object(proxy_app, "time", return_value=10_001), patch.object(proxy_app.service_http, "open") as forward:
            self.assertEqual(self.client.get("/correction/scans").status_code, 403)
            self.assertEqual(self.client.get(pdf_path).status_code, 403)
            forward.assert_not_called()

    def test_pending_answers_forwards_only_the_signed_professor_from_the_session(self):
        self.assertEqual(self.login(self.client, roles=("Professor",)).status_code, 303)
        secret = "test-correction-secret"
        public_path = "/correction/answers"
        page = io.BytesIO(b"<h2>Respostas por corrigir</h2>")
        page.status = 200
        page.headers = {"Content-Type": "text/html; charset=utf-8"}

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {
                "CORRECTION_SERVICE_URL": "http://correction.example", "CORRECTION_PROXY_SECRET": secret,
            }),
            patch.object(proxy_app.service_http, "open", return_value=page) as forward,
        ):
            self.assertIn(b'href="/correction/answers"', self.client.get("/").data)
            response = self.client.get(
                f"{public_path}?professor_id=3001", headers={"Authorization": "Bearer supplied-by-browser"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        forward.assert_called_once()
        upstream = forward.call_args.args[0]
        self.assertEqual(upstream.full_url, "http://correction.example/answers")
        scheme, _, token = upstream.get_header("Authorization").partition(" ")
        self.assertEqual(scheme, "Bearer")
        signer = URLSafeTimedSerializer(secret, salt="correction.pending-answers")
        self.assertEqual(signer.loads(token, max_age=60), "2001")
        self.assertIsNone(upstream.get_header("Cookie"))

    def test_corrected_answers_forwards_the_signed_professor_from_the_session(self):
        self.assertEqual(self.login(self.client, roles=("Professor",)).status_code, 303)
        secret = "test-correction-secret"
        path = "/correction/answers/corrected"
        page = io.BytesIO(b"<h2>Respostas corrigidas</h2>")
        page.status = 200
        page.headers = {"Content-Type": "text/html; charset=utf-8"}

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {
                "CORRECTION_SERVICE_URL": "http://correction.example", "CORRECTION_PROXY_SECRET": secret,
            }),
            patch.object(proxy_app.service_http, "open", return_value=page) as forward,
        ):
            self.assertIn(f'href="{path}"'.encode(), self.client.get("/").data)
            response = self.client.get(f"{path}?professor_id=3001")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Respostas corrigidas", response.data)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        forward.assert_called_once()
        upstream = forward.call_args.args[0]
        self.assertEqual(upstream.full_url, "http://correction.example/answers/corrected")
        signer = URLSafeTimedSerializer(secret, salt="correction.corrected-answers")
        self.assertEqual(signer.loads(upstream.get_header("Authorization").split()[1], max_age=60), "2001")

    def test_pending_answers_requires_configuration_and_a_professor_session(self):
        path = "/correction/answers"
        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {"CORRECTION_PROXY_SECRET": None}),
            patch.object(proxy_app.service_http, "open") as forward,
        ):
            self.assertEqual(self.client.get(path).status_code, 302)
            self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
            self.assertEqual(self.client.get(path).status_code, 403)
            self.assertEqual(self.login(self.client, roles=("Professor",)).status_code, 303)
            self.assertEqual(self.client.get(path).status_code, 503)
            self.assertEqual(self.client.get("/correction/internal/professors/answers").status_code, 404)
            forward.assert_not_called()

    def test_answer_files_forward_to_correction_with_an_answer_page_signature(self):
        self.assertEqual(self.login(self.client, roles=("Professor",)).status_code, 303)
        secret = "test-correction-secret"
        signer = URLSafeTimedSerializer(secret, salt="correction.answer-page")
        for extension, mimetype, contents in (
            ("pdf", "application/pdf", b"%PDF-1.7"), ("png", "image/png", b"\x89PNG"),
        ):
            page = io.BytesIO(contents)
            page.status = 200
            page.headers = {"Content-Type": mimetype, "Content-Length": str(len(contents))}
            with (
                self.subTest(extension=extension),
                patch.object(proxy_app, "time", return_value=10_001),
                patch.dict(proxy_app.app.config, {
                    "CORRECTION_SERVICE_URL": "http://correction.example", "CORRECTION_PROXY_SECRET": secret,
                }),
                patch.object(proxy_app.service_http, "open", return_value=page) as forward,
            ):
                with self.client.get(f"/correction/answers/317/page.{extension}") as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.is_streamed)
                    self.assertEqual(response.data, contents)
                    self.assertEqual(response.mimetype, mimetype)
                forward.assert_called_once()
                upstream = forward.call_args.args[0]
                self.assertEqual(
                    upstream.full_url, f"http://correction.example/answers/317/page.{extension}",
                )
                self.assertEqual(upstream.get_header("Accept"), mimetype)
                self.assertEqual(signer.loads(upstream.get_header("Authorization").split()[1], max_age=60), "2001")

    def test_professor_can_submit_a_correction_and_follow_its_confirmation(self):
        self.assertEqual(self.login(self.client, roles=("Professor",)).status_code, 303)
        secret = "test-correction-secret"
        correction_url = "http://correction.example"
        path = "/correction/answers/317/correct"
        internal_path = "/answers/317/correct"
        form_page = io.BytesIO(f'<form method="post" action="{path}"></form>'.encode())
        confirmation = io.BytesIO("Correção guardada com sucesso.".encode("utf-8"))
        for page in (form_page, confirmation):
            page.status = 200
            page.headers = {"Content-Type": "text/html; charset=utf-8"}
        saved = HTTPError(
            f"{correction_url}{internal_path}", 303, "See Other", {"Location": f"{internal_path}/success"}, None,
        )

        with (
            patch.object(proxy_app, "time", return_value=10_001),
            patch.dict(proxy_app.app.config, {
                "CORRECTION_SERVICE_URL": correction_url, "CORRECTION_PROXY_SECRET": secret,
            }),
            patch.object(proxy_app.service_http, "open", side_effect=[form_page, saved, confirmation]) as forward,
        ):
            self.assertIn(f'action="{path}"'.encode(), self.client.get(path).data)
            response = self.client.post(path, data={"grade": "0", "comment": "Resposta incompleta"},
                                        follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.path, f"{path}/success")
        self.assertEqual(response.history[0].status_code, 303)
        self.assertIn("Correção guardada com sucesso.", response.text)
        requests = [call.args[0] for call in forward.call_args_list]
        self.assertEqual(
            [(upstream.get_method(), upstream.full_url) for upstream in requests],
            [("GET", f"{correction_url}{internal_path}"), ("POST", f"{correction_url}{internal_path}"),
             ("GET", f"{correction_url}{internal_path}/success")],
        )
        self.assertEqual(parse_qs(requests[1].data.decode("ascii")), {"grade": ["0"], "comment": ["Resposta incompleta"]})
        self.assertEqual(forward.call_args_list[1].kwargs["timeout"], 12)
        signer = URLSafeTimedSerializer(secret, salt="correction.grade-answer")
        for request in requests:
            token = request.get_header("Authorization").split()[1]
            self.assertEqual(signer.loads(token, max_age=60), "2001")

    def test_exam_list_reports_upstream_errors(self):
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        admin_url = "http://admin.example/exams"
        cases = (
            (HTTPError(admin_url, 404, "Not found", {"Content-Type": "text/plain"}, io.BytesIO(b"Admin error")),
             404, "Admin error"),
            (HTTPError(admin_url, 302, "Found", {"Location": "http://admin.example/elsewhere"}, None),
             502, "O serviço de administração devolveu uma resposta inesperada."),
            (URLError("Admin unavailable"), 503, "O serviço de administração está indisponível."),
        )
        for error, status, message in cases:
            with (
                self.subTest(status=status),
                patch.object(proxy_app, "time", return_value=10_001),
                patch.object(proxy_app.service_http, "open", side_effect=error),
            ):
                response = self.client.get("/admin/exams")
                self.assertEqual(response.status_code, status)
                self.assertIn(message, response.text)
                self.assertNotIn("Location", response.headers)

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

    def test_student_resolution_forwards_only_with_service_credentials(self):
        route = "/internal/user/students/resolve"
        payload = {"civil_id_number": "01234567"}
        upstream = io.BytesIO(b'{"student_id":"9223372036854775807","ignored":"value"}')
        upstream.status = 200
        self.assertEqual(self.login(self.client, roles=("Exam invigilator",)).status_code, 303)

        with (
            patch.dict(proxy_app.app.config, {
                "EXAM_PRESENCE_PROXY_SECRET": "test-presence-secret",
                "USER_PROXY_SECRET": "test-user-secret",
                "USER_SERVICE_URL": "http://user.example:5001",
            }),
            patch.object(proxy_app.service_http, "open", return_value=upstream) as forward,
        ):
            for header in ({}, {"Authorization": "Bearer test-user-secret"}):
                rejected = self.client.post(route, json=payload, headers=header)
                self.assertEqual(rejected.status_code, 403)
            forward.assert_not_called()
            headers = {"Authorization": "Bearer test-presence-secret"}
            bad_request = self.client.post(route, json={**payload, "student_id": "1"}, headers=headers)
            self.assertEqual(bad_request.status_code, 400)
            forward.assert_not_called()
            response = self.client.post(route, json=payload, headers=headers)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"student_id": "9223372036854775807"})
        forward.assert_called_once()
        forwarded_request = forward.call_args.args[0]
        self.assertEqual(forwarded_request.full_url, "http://user.example:5001/internal/students/resolve")
        self.assertEqual(forwarded_request.get_method(), "POST")
        self.assertEqual(forwarded_request.get_header("Authorization"), "Bearer test-user-secret")
        self.assertEqual(json.loads(forwarded_request.data), payload)

    def test_student_resolution_distinguishes_invalid_or_unknown_students_from_user_service_errors(self):
        with patch.dict(proxy_app.app.config, {
            "EXAM_PRESENCE_PROXY_SECRET": "test-presence-secret", "USER_PROXY_SECRET": "test-user-secret",
        }):
            for upstream_status, body, expected_status, expected_error in (
                (400, b'{"error":"invalid_request"}', 400, "invalid_request"),
                (404, b'{"error":"student_not_found"}', 404, "student_not_found"),
                (404, b"<html>Not found</html>", 503, "lookup_unavailable"),
                (403, b'{"error":"forbidden"}', 503, "lookup_unavailable"),
            ):
                failure = HTTPError("http://user/internal/students/resolve", upstream_status, "", {}, io.BytesIO(body))
                with (
                    self.subTest(upstream_status=upstream_status, expected_status=expected_status),
                    patch.object(proxy_app.service_http, "open", side_effect=failure),
                ):
                    response = self.client.post(
                        "/internal/user/students/resolve", json={"civil_id_number": "01234567"},
                        headers={"Authorization": "Bearer test-presence-secret"},
                    )
                    self.assertEqual(response.status_code, expected_status)
                    self.assertEqual(response.get_json(), {"error": expected_error})

    def test_students_by_course_are_forwarded_only_for_the_admin_service(self):
        route = "/internal/user/students"
        headers = {"Authorization": "Bearer test-admin-secret"}
        ids = ["10", "20"]
        upstream = io.BytesIO(json.dumps(ids).encode())
        upstream.status = 200
        malformed = io.BytesIO(b'["10","10"]')
        malformed.status = 200
        with (
            patch.dict(proxy_app.app.config, {"USER_SERVICE_URL": "http://user.test/"}),
            patch.object(proxy_app.service_http, "open", side_effect=[upstream, malformed]) as fetch,
        ):
            self.assertEqual(self.client.get(f"{route}?course_id=7", headers={
                "Authorization": "Bearer test-correction-secret",
            }).status_code, 403)
            self.assertEqual(self.client.get(f"{route}?course_id=7&role=Professor", headers=headers).status_code, 400)
            response = self.client.get(f"{route}?course_id=007", headers=headers)
            self.assertEqual((response.status_code, response.get_json()), (200, ids))
            self.assertEqual(self.client.get(f"{route}?course_id=7", headers=headers).status_code, 503)
        self.assertEqual(fetch.call_count, 2)
        outgoing = fetch.call_args_list[0].args[0]
        self.assertEqual(outgoing.full_url, "http://user.test/internal/students?course_id=7")
        self.assertEqual(outgoing.get_method(), "GET")
        self.assertEqual(outgoing.get_header("Authorization"), "Bearer test-user-secret")

    def test_student_eligibility_forwards_admin_lookup_using_user_secret(self):
        route = "/internal/user/eligibility"
        headers = {"Authorization": "Bearer test-admin-secret"}
        payload = {"user_ids": ["001", "5", "15", "999999", "1"], "role": "Student", "course_id": "019"}
        expected = [
            {"user_id": "1", "status": "eligible"},
            {"user_id": "5", "status": "missing_role"},
            {"user_id": "15", "status": "missing_course"},
            {"user_id": "999999", "status": "unknown_user"},
            {"user_id": "1", "status": "eligible"},
        ]
        upstream = io.BytesIO(json.dumps(expected).encode())
        upstream.status = 200
        with (
            patch.dict(proxy_app.app.config, {
                "ADMIN_PROXY_SECRET": "test-admin-secret", "USER_PROXY_SECRET": "test-user-secret",
                "USER_SERVICE_URL": "http://user.example:5001/",
            }),
            patch.object(proxy_app.service_http, "open", return_value=upstream) as forward,
        ):
            response = self.client.post(route, json=payload, headers=headers)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), expected)
        forward.assert_called_once()
        sent = forward.call_args.args[0]
        self.assertEqual(sent.full_url, "http://user.example:5001/internal/users/eligibility")
        self.assertEqual(sent.get_method(), "POST")
        self.assertEqual(sent.get_header("Authorization"), "Bearer test-user-secret")
        self.assertIsNone(sent.get_header("Cookie"))
        self.assertEqual(json.loads(sent.data), {
            "user_ids": [row["user_id"] for row in expected], "role": "Student", "course_id": "19",
        })

    def test_student_eligibility_rejects_untrusted_callers_and_invalid_requests(self):
        route = "/internal/user/eligibility"
        headers = {"Authorization": "Bearer test-admin-secret"}
        payload = {"user_ids": ["1"], "role": "Student", "course_id": "19"}
        self.assertEqual(self.login(self.client, roles=("Administrator",)).status_code, 303)
        settings = {"ADMIN_PROXY_SECRET": "test-admin-secret", "USER_PROXY_SECRET": "test-user-secret"}
        with patch.dict(proxy_app.app.config, settings), patch.object(proxy_app.service_http, "open") as forward:
            for credentials in ({}, {"Authorization": "Bearer test-user-secret"}):
                response = self.client.post(route, headers=credentials, json=payload)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.get_json(), {"error": "forbidden"})
            professor = self.client.post(route, headers=headers, json={**payload, "role": "Professor"})
            self.assertEqual(professor.status_code, 403)
            self.assertEqual(professor.get_json(), {"error": "forbidden"})
            for invalid in (
                {**payload, "user_ids": "1"}, {**payload, "user_ids": [1]},
                {**payload, "user_ids": ["9223372036854775808"]}, {**payload, "course_id": "0"},
                {**payload, "role": "Administrator"}, {**payload, "extra": True},
            ):
                with self.subTest(payload=invalid):
                    response = self.client.post(route, headers=headers, json=invalid)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.get_json(), {"error": "invalid_request"})
            with patch.dict(proxy_app.app.config, {"USER_PROXY_SECRET": None}):
                unavailable = self.client.post(route, headers=headers, json=payload)
                self.assertEqual(unavailable.status_code, 503)
                self.assertEqual(unavailable.get_json(), {"error": "lookup_unavailable"})
        forward.assert_not_called()

    def test_student_eligibility_rejects_incomplete_or_unexpected_user_responses(self):
        route = "/internal/user/eligibility"
        headers = {"Authorization": "Bearer test-admin-secret"}
        payload = {"user_ids": ["1"], "role": "Student", "course_id": "19"}
        settings = {"ADMIN_PROXY_SECRET": "test-admin-secret", "USER_PROXY_SECRET": "test-user-secret"}
        with patch.dict(proxy_app.app.config, settings):
            for body in (
                b"[]", b"not JSON", b'[{"user_id":"2","status":"eligible"}]',
                b'[{"user_id":"1","status":"other"}]',
                b'[{"user_id":"1","status":"eligible","name":"Unexpected"}]',
            ):
                upstream = io.BytesIO(body)
                upstream.status = 200
                with self.subTest(body=body), patch.object(proxy_app.service_http, "open", return_value=upstream):
                    response = self.client.post(route, headers=headers, json=payload)
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.get_json(), {"error": "lookup_unavailable"})

            for failure, status, code in (
                (HTTPError(route, 400, "", {}, io.BytesIO(b'{"error":"invalid_request"}')), 400, "invalid_request"),
                (HTTPError(route, 403, "", {}, io.BytesIO(b'{"error":"forbidden"}')), 503, "lookup_unavailable"),
                (HTTPError(route, 302, "", {"Location": "/other"}, io.BytesIO()), 503, "lookup_unavailable"),
                (URLError("Service unavailable"), 503, "lookup_unavailable"),
            ):
                with self.subTest(failure=failure), patch.object(proxy_app.service_http, "open", side_effect=failure):
                    response = self.client.post(route, headers=headers, json=payload)
                    self.assertEqual(response.status_code, status)
                    self.assertEqual(response.get_json(), {"error": code})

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

    def test_initialization_preserves_session_deadline(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        proxy_app.initialize_database(engine)
        sessions = sessionmaker(bind=engine)
        with sessions.begin() as database:
            database.add(proxy_app.ProxySession(
                token_hash="existing-hash", user_id=2001, roles=["Professor"], expires_at=10_030,
            ))
        proxy_app.initialize_database(engine)
        with sessions() as database:
            session = database.get(proxy_app.ProxySession, "existing-hash")
            self.assertEqual((session.user_id, session.roles, session.expires_at), (2001, ["Professor"], 10_030))


if __name__ == "__main__":
    unittest.main()
