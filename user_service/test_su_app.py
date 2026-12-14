import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from werkzeug.security import check_password_hash

with patch.dict(os.environ, {"USER_DATABASE_URL": "sqlite:///:memory:"}):
    if __package__:
        from . import us_app as user_service
    else:
        import us_app as user_service


class UserServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "users.sqlite"
        self.engine = create_engine(f"sqlite:///{database_path.as_posix()}")
        event.listen(self.engine, "connect", user_service.enable_foreign_keys)
        user_service.Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine)
        self.original_session = user_service.Session
        user_service.Session = self.session_factory
        with self.session_factory.begin() as session:
            session.add_all(
                user_service.Role(name=name) for name in user_service.ROLES
            )
        user_service.app.testing = True
        self.client = user_service.app.test_client()
        self.enterContext(patch.object(user_service, "gettempdir", return_value=self.temp_dir.name))

    def tearDown(self):
        user_service.Session = self.original_session
        self.engine.dispose()
        self.temp_dir.cleanup()

    '''
        Verify that all user pages load without a secret key
        or initial success and error messages.
    '''
    def test_user_pages_are_available(self):
        self.assertIsNone(user_service.app.secret_key)
        pages = (
            ("/", "Gestão de utilizadores", "Início"),
            ("/list_users", "Utilizadores registados", "Visualizar"),
            ("/users/add", "Adicionar utilizador", "Adicionar"),
            ("/users/bulk-add", "Importar utilizadores", "Importar"),
        )
        for route, heading, active_label in pages:
            with self.subTest(route=route):
                response = self.client.get(route)
                self.assertEqual(response.status_code, 200)
                self.assertIn('<html lang="pt-PT">', response.text)
                self.assertIn(" — Serviço de utilizadores</title>", response.text)
                self.assertIn(f">{heading}<", response.text)
                self.assertIn(f'href="{route}" aria-current="page">{active_label}</a>', response.text)
                self.assertEqual(response.text.count(' aria-current="page">'), 1)
                self.assertNotIn(b'class="message error"', response.data)
                self.assertNotIn(b'class="message success"', response.data)
                self.assertNotIn("Set-Cookie", response.headers)

    def test_authenticate_returns_account_id_and_all_assigned_roles(self):
        user_id = "9223372036854775807"
        password = "  exame-ç  "
        with self.session_factory.begin() as session:
            roles = session.scalars(select(user_service.Role).where(
                user_service.Role.name.in_(["Professor", "Exam invigilator"]),
            )).all()
            session.add(user_service.User(
                id=int(user_id), name="Multi-role User",
                password=user_service.generate_password_hash(password), roles=roles,
            ))

        response = self.client.post("/internal/authenticate", json={
            "user_id": user_id, "password": password,
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            "user_id": user_id,
            "roles": ["Exam invigilator", "Professor"],
        })
        self.assertNotIn("Set-Cookie", response.headers)

    def test_authenticate_rejects_wrong_password_and_unknown_account_identically(self):
        with self.session_factory.begin() as session:
            user = user_service.create_user({
                "name": "Test Student", "password": "student-password",
                "role": "Student", "civil_id": "00000001", "courses": "Matemática A",
            }, session)
            student_id = str(user.id)
            stored_hash = user.password

        attempts = (
            (student_id, "wrong-password", stored_hash),
            ("1002", "student-password", user_service.UNKNOWN_USER_PASSWORD_HASH),
        )
        for user_id, password, expected_hash in attempts:
            with self.subTest(user_id=user_id):
                with patch.object(user_service, "check_password_hash", wraps=check_password_hash) as verify:
                    response = self.client.post("/internal/authenticate", json={
                        "user_id": user_id, "password": password,
                    })
                    verify.assert_called_once_with(expected_hash, password)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.get_json(), {"error": "invalid_credentials"})
                self.assertNotIn("Set-Cookie", response.headers)

    def test_authenticate_rejects_invalid_json_fields(self):
        valid = {"user_id": "1001", "password": "test-password"}
        cases = (
            ("array", [valid]),
            ("missing ID", {"password": "test-password"}),
            ("missing password", {"user_id": "1001"}),
            ("extra role", {**valid, "role": "Administrator"}),
            ("numeric ID", {**valid, "user_id": 1001}),
            ("non-decimal ID", {**valid, "user_id": "1_001"}),
            ("zero ID", {**valid, "user_id": "0"}),
            ("out-of-range ID", {**valid, "user_id": "9223372036854775808"}),
            ("numeric password", {**valid, "password": 123}),
            ("empty password", {**valid, "password": ""}),
            ("invalid Unicode password", {**valid, "password": "\ud800"}),
        )
        for name, payload in cases:
            with self.subTest(case=name):
                response = self.client.post("/internal/authenticate", json=payload)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json(), {"error": "invalid_request"})

    def test_authenticate_rejects_missing_or_malformed_json_body(self):
        cases = (
            ("missing body", {"content_type": "application/json"}),
            ("malformed JSON", {"data": "{", "content_type": "application/json"}),
            ("form data", {"data": {"user_id": "1001", "password": "test-password"}}),
        )
        for name, options in cases:
            with self.subTest(case=name):
                response = self.client.post("/internal/authenticate", **options)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json(), {"error": "invalid_request"})

    def test_student_resolution_requires_proxy_credentials_and_returns_only_student_id(self):
        with self.session_factory.begin() as session:
            student = user_service.create_user({
                "name": "Test Student", "password": "student-password",
                "role": "Student", "civil_id": "01234567", "courses": "Matemática A",
            }, session)
            student_id = str(student.id)
            professor = user_service.create_user({
                "name": "Test Professor", "password": "professor-password",
                "role": "Professor", "courses": "Matemática A",
            }, session)
            professor.student_identity = user_service.StudentIdentity(civil_id_number="12345678")

        route = "/internal/students/resolve"
        with patch.dict(user_service.app.config, {"USER_PROXY_SECRET": "test-proxy-secret"}):
            unauthorized = self.client.post(route, json={"civil_id_number": "01234567"})
            self.assertEqual(unauthorized.status_code, 403)
            headers = {"Authorization": "Bearer test-proxy-secret"}
            for number, status, expected in (
                ("01234567", 200, {"student_id": student_id}),
                ("12345678", 404, {"error": "student_not_found"}),
                ("00000000", 404, {"error": "student_not_found"}),
                ("1234567", 400, {"error": "invalid_request"}),
                ("01234567 ", 400, {"error": "invalid_request"}),
                ("\u06612345678", 400, {"error": "invalid_request"}),
                (12345678, 400, {"error": "invalid_request"}),
            ):
                with self.subTest(number=number):
                    response = self.client.post(route, json={"civil_id_number": number}, headers=headers)
                    self.assertEqual(response.status_code, status)
                    self.assertEqual(response.get_json(), expected)

    def test_professor_list_filters_by_role_and_course_and_orders_by_name(self):
        with self.session_factory.begin() as session:
            rita = user_service.create_user({
                "name": "Rita", "password": "test-password", "role": "Professor",
                "courses": "Matemática A",
            }, session)
            ana = user_service.create_user({
                "name": "Ana", "password": "test-password", "role": "Professor|Exam invigilator",
                "courses": "Matemática A|Física e Química A",
            }, session)
            user_service.create_user({
                "name": "Bruno", "password": "test-password", "role": "Professor",
                "courses": "Física e Química A",
            }, session)
            user_service.create_user({
                "name": "Carla", "password": "test-password", "role": "Student",
                "courses": "Matemática A", "civil_id": "00000001",
            }, session)
            maths_id = session.scalar(
                select(user_service.Course.id).where(user_service.Course.name == "Matemática A")
            )
            expected = [
                {"professor_id": str(ana.id), "name": "Ana"},
                {"professor_id": str(rita.id), "name": "Rita"},
            ]

        headers = {"Authorization": "Bearer test-proxy-secret"}
        with patch.dict(user_service.app.config, {"USER_PROXY_SECRET": "test-proxy-secret"}):
            response = self.client.get(f"/internal/professors?course_id={maths_id}", headers=headers)
            empty = self.client.get("/internal/professors?course_id=9223372036854775807", headers=headers)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), expected)
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.get_json(), [])

    def test_professor_list_requires_proxy_credentials_and_one_valid_course_id(self):
        route = "/internal/professors"
        headers = {"Authorization": "Bearer test-proxy-secret"}
        with patch.dict(user_service.app.config, {"USER_PROXY_SECRET": None}):
            unavailable = self.client.get(f"{route}?course_id=1", headers=headers)
        self.assertEqual(unavailable.status_code, 503)
        self.assertEqual(unavailable.get_json(), {"error": "lookup_unavailable"})

        with patch.dict(user_service.app.config, {"USER_PROXY_SECRET": "test-proxy-secret"}):
            forbidden = self.client.get(f"{route}?course_id=1")
            self.assertEqual(forbidden.status_code, 403)
            self.assertEqual(forbidden.get_json(), {"error": "forbidden"})
            for query in ("", "?course_id=0", "?course_id=abc", "?course_id=9223372036854775808",
                          "?course_id=1&course_id=2", "?course_id=1&role=Student"):
                with self.subTest(query=query):
                    response = self.client.get(route + query, headers=headers)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.get_json(), {"error": "invalid_request"})

    def test_student_list_returns_only_ids_of_students_in_the_requested_course(self):
        with self.session_factory.begin() as session:
            eligible = user_service.create_user({
                "name": "Ana", "password": "test-password", "role": "Student",
                "courses": "Matemática A|Português", "civil_id": "00000001",
            }, session).id
            user_service.create_user({
                "name": "Rita", "password": "test-password", "role": "Student",
                "courses": "Português", "civil_id": "00000002",
            }, session)
            user_service.create_user({
                "name": "Rui", "password": "test-password", "role": "Professor",
                "courses": "Matemática A",
            }, session)
            course_id = session.scalar(select(user_service.Course.id).where(user_service.Course.name == "Matemática A"))

        route = f"/internal/students?course_id={course_id}"
        headers = {"Authorization": "Bearer test-proxy-secret"}
        with patch.dict(user_service.app.config, {"USER_PROXY_SECRET": "test-proxy-secret"}):
            self.assertEqual(self.client.get(route).status_code, 403)
            self.assertEqual(self.client.get(f"{route}&course_id=1", headers=headers).status_code, 400)
            response = self.client.get(route, headers=headers)
            empty = self.client.get("/internal/students?course_id=9223372036854775807", headers=headers)
        self.assertEqual((response.status_code, response.get_json()), (200, [str(eligible)]))
        self.assertEqual((empty.status_code, empty.get_json()), (200, []))

    def test_eligibility_reports_existence_role_and_course_in_input_order(self):
        with self.session_factory.begin() as session:
            student = user_service.create_user({
                "name": "Ana", "password": "test-password", "role": "Student",
                "courses": "Matemática A", "civil_id": "00000001",
            }, session)
            other_student = user_service.create_user({
                "name": "Rita", "password": "test-password", "role": "Student",
                "courses": "Física e Química A", "civil_id": "00000002",
            }, session)
            professor = user_service.create_user({
                "name": "Eva", "password": "test-password", "role": "Professor|Exam invigilator",
                "courses": "Matemática A",
            }, session)
            student_id = str(student.id)
            other_student_id = str(other_student.id)
            professor_id = str(professor.id)
            course_id = str(student.course_memberships[0].course_id)

        missing_id = "9223372036854775807"
        route = "/internal/users/eligibility"
        headers = {"Authorization": "Bearer test-proxy-secret"}
        with patch.dict(user_service.app.config, {"USER_PROXY_SECRET": "test-proxy-secret"}):
            response = self.client.post(route, headers=headers, json={
                "user_ids": [missing_id, other_student_id, professor_id, student_id, "0" + student_id],
                "role": "Student", "course_id": course_id,
            })
            response_professor = self.client.post(route, headers=headers, json={
                "user_ids": [professor_id], "role": "Professor", "course_id": course_id,
            })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), [
            {"user_id": missing_id, "status": "unknown_user"},
            {"user_id": other_student_id, "status": "missing_course"},
            {"user_id": professor_id, "status": "missing_role"},
            {"user_id": student_id, "status": "eligible"},
            {"user_id": student_id, "status": "eligible"},
        ])
        self.assertEqual(response_professor.status_code, 200)
        self.assertEqual(response_professor.get_json(), [{"user_id": professor_id, "status": "eligible"}])

    def test_eligibility_requires_proxy_credentials_and_valid_json(self):
        route = "/internal/users/eligibility"
        headers = {"Authorization": "Bearer test-proxy-secret"}
        valid = {"user_ids": ["1"], "role": "Student", "course_id": "1"}
        with patch.dict(user_service.app.config, {"USER_PROXY_SECRET": None}):
            unavailable = self.client.post(route, headers=headers, json=valid)
            self.assertEqual(unavailable.status_code, 503)
            self.assertEqual(unavailable.get_json(), {"error": "lookup_unavailable"})

        with patch.dict(user_service.app.config, {"USER_PROXY_SECRET": "test-proxy-secret"}):
            forbidden = self.client.post(route, json=valid)
            self.assertEqual(forbidden.status_code, 403)
            self.assertEqual(forbidden.get_json(), {"error": "forbidden"})
            invalid_payloads = (
                [valid], {"user_ids": ["1"], "role": "Student"},
                {**valid, "password": "unexpected"}, {**valid, "role": "Administrator"},
                {**valid, "user_ids": "1"}, {**valid, "user_ids": [1]},
                {**valid, "user_ids": ["1", "9223372036854775808"]},
                {**valid, "course_id": "0"}, {**valid, "course_id": "\u0661"},
            )
            for payload in invalid_payloads:
                with self.subTest(payload=payload):
                    invalid = self.client.post(route, headers=headers, json=payload)
                    self.assertEqual(invalid.status_code, 400)
                    self.assertEqual(invalid.get_json(), {"error": "invalid_request"})

    def test_eligibility_handles_more_than_one_sqlite_batch(self):
        with self.session_factory.begin() as session:
            student_role = session.scalar(select(user_service.Role).where(user_service.Role.name == "Student"))
            membership = user_service.UserCourse(course=user_service.Course(name="Matemática A"))
            session.add(user_service.User(
                id=1200, name="Last Student", password="unused-hash",
                roles=[student_role], course_memberships=[membership],
            ))
            session.flush()
            course_id = str(membership.course_id)
        user_ids = [str(user_id) for user_id in range(1, 1201)]
        with patch.dict(user_service.app.config, {"USER_PROXY_SECRET": "test-proxy-secret"}):
            response = self.client.post("/internal/users/eligibility", headers={
                "Authorization": "Bearer test-proxy-secret",
            }, json={"user_ids": user_ids, "role": "Student", "course_id": course_id})

        self.assertEqual(response.status_code, 200)
        expected = [{"user_id": user_id, "status": "unknown_user"} for user_id in user_ids[:-1]]
        expected.append({"user_id": "1200", "status": "eligible"})
        self.assertEqual(response.get_json(), expected)

    '''
        Verify that two connections from the service engine both enforce SQLite foreign keys.
    '''
    def test_foreign_keys_are_enabled_on_every_service_connection(self):
        with user_service.engine.connect() as first, user_service.engine.connect() as second:
            for connection in (first, second):
                self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_keys").scalar(), 1)

    def test_initialization_adds_course_tables_to_an_existing_database(self):
        legacy_engine = create_engine("sqlite:///:memory:")
        self.addCleanup(legacy_engine.dispose)
        with legacy_engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE users (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, "
                "password VARCHAR NOT NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO users (id, name, password) VALUES (1, 'Legacy User', 'original-hash')"
            )

        user_service.initialize_database(legacy_engine)
        with sessionmaker(bind=legacy_engine)() as session:
            user = session.get(user_service.User, 1)
            self.assertEqual(user.name, "Legacy User")
            self.assertEqual(user.password, "original-hash")
            self.assertEqual(user.course_memberships, [])
        self.assertEqual(
            {column["name"] for column in inspect(legacy_engine).get_columns("users")},
            {"id", "name", "password"},
        )

    def test_initialization_seeds_national_exam_courses_with_stable_ids(self):
        user_service.initialize_database(self.engine)
        course_query = select(user_service.Course.name, user_service.Course.id)
        with self.session_factory() as session:
            courses = dict(session.execute(course_query).all())

        self.assertEqual(len(courses), 24)
        self.assertTrue({
            "Espanhol", "Física e Química A", "História A", "História B", "Matemática A",
            "Português Língua Não Materna", "Português Língua Segunda",
        }.issubset(courses))

        user_service.initialize_database(self.engine)
        with self.session_factory() as session:
            self.assertEqual(dict(session.execute(course_query).all()), courses)

    def test_initialization_merges_course_associations_and_preserves_roles(self):
        legacy_engine = create_engine("sqlite:///:memory:")
        self.addCleanup(legacy_engine.dispose)
        event.listen(legacy_engine, "connect", user_service.enable_foreign_keys)
        with legacy_engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE users (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, "
                "password VARCHAR NOT NULL, course VARCHAR)"
            )
            user_service.Role.__table__.create(connection)
            user_service.Course.__table__.create(connection)
            user_service.Base.metadata.tables["user_roles"].create(connection)
            connection.exec_driver_sql(
                "CREATE TABLE user_courses (user_id INTEGER REFERENCES users(id), "
                "course_id INTEGER REFERENCES courses(id), role_id INTEGER REFERENCES roles(id), "
                "PRIMARY KEY (user_id, course_id, role_id), "
                "FOREIGN KEY (user_id, role_id) REFERENCES user_roles (user_id, role_id) ON DELETE CASCADE)"
            )
            connection.exec_driver_sql(
                "INSERT INTO users (id, name, password, course) VALUES (1, 'Student', 'hash', NULL)"
            )
            connection.exec_driver_sql("INSERT INTO roles (id, name) VALUES (1, 'Student'), (2, 'Professor')")
            connection.exec_driver_sql("INSERT INTO user_roles (user_id, role_id) VALUES (1, 1), (1, 2)")
            connection.exec_driver_sql("INSERT INTO courses (id, name) VALUES (5, 'Biologia'), (6, 'Matemática A')")
            connection.exec_driver_sql(
                "INSERT INTO user_courses (user_id, course_id, role_id) VALUES (1, 5, 1), (1, 5, 2), (1, 6, 2)"
            )

        user_service.initialize_database(legacy_engine)
        user_service.initialize_database(legacy_engine)
        with sessionmaker(bind=legacy_engine)() as session:
            user = session.get(user_service.User, 1)
            self.assertEqual({role.name for role in user.roles}, {"Student", "Professor"})
            self.assertEqual({member.course_id for member in user.course_memberships}, {5, 6})
        self.assertEqual(
            {column["name"] for column in inspect(legacy_engine).get_columns("users")},
            {"id", "name", "password"},
        )
        self.assertEqual(
            {column["name"] for column in inspect(legacy_engine).get_columns("user_courses")},
            {"user_id", "course_id"},
        )

    def test_user_courses_support_multiple_courses_independently_of_roles(self):
        with self.session_factory.begin() as session:
            user = user_service.create_user({
                "name": "Dual Role", "password": "secret-password",
                "role": "Professor|Exam invigilator", "courses": "Matemática A|Física e Química A",
            }, session)
            user_id = user.id

        with self.session_factory.begin() as session:
            user = session.get(user_service.User, user_id)
            self.assertEqual(
                {member.course.name for member in user.course_memberships},
                {"Matemática A", "Física e Química A"},
            )
            user.roles.remove(next(role for role in user.roles if role.name == "Exam invigilator"))

        with self.session_factory() as session:
            user = session.get(user_service.User, user_id)
            self.assertEqual(
                {member.course.name for member in user.course_memberships},
                {"Matemática A", "Física e Química A"},
            )

    def test_course_membership_rejects_duplicates_and_unknown_courses(self):
        with self.session_factory.begin() as session:
            user = user_service.create_user({
                "name": "Student", "password": "secret-password",
                "role": "Student", "courses": "Matemática A", "civil_id": "00000001",
            }, session)
            student_id = user.id
            course_id = session.scalars(select(user_service.Course.id)).one()

        for candidate_id in (course_id, course_id + 1):
            with self.subTest(course=candidate_id), self.assertRaises(IntegrityError):
                with self.session_factory.begin() as session:
                    session.add(user_service.UserCourse(user_id=student_id, course_id=candidate_id))

    '''
        Verify that foreign keys reject associations with missing users or roles
        and direct deletion of referenced records, preserving the valid association.
    '''
    def test_database_rejects_orphaned_user_role_associations(self):
        with self.session_factory.begin() as session:
            user = user_service.create_user({
                "name": "Existing Student", "password": "test-password",
                "role": "Student", "civil_id": "00000001", "courses": "Matemática A",
            }, session)
            student_id = user.id
            role_id = session.scalar(select(user_service.Role.id).where(
                user_service.Role.name == "Student"
            ))
        associations = user_service.Base.metadata.tables["user_roles"]
        statements = (
            associations.insert().values(user_id=student_id + 1, role_id=role_id),
            associations.insert().values(user_id=student_id, role_id=999999),
            user_service.User.__table__.delete().where(user_service.User.id == student_id),
            user_service.Role.__table__.delete().where(user_service.Role.id == role_id),
        )
        for index, statement in enumerate(statements):
            with self.subTest(statement=index):
                with self.assertRaises(IntegrityError):
                    with self.engine.begin() as connection:
                        connection.execute(statement)
        with self.session_factory() as session:
            user = session.get(user_service.User, student_id)
            self.assertEqual([role.name for role in user.roles], ["Student"])
            self.assertEqual(len(session.execute(select(associations)).all()), 1)

    '''
        Verify that unavailable roles prevent any user or role association from
        being saved, preserve non-password form fields, and allow creation once restored.
    '''
    def test_missing_database_role_prevents_user_creation_and_preserves_form(self):
        with self.session_factory.begin() as session:
            session.delete(session.scalar(select(user_service.Role).where(
                user_service.Role.name == "Professor"
            )))
        form = {"name": "Missing Role User", "password": "temporary-password", "courses": "Matemática A"}
        for roles in (["Professor"], ["Exam invigilator", "Professor"]):
            with self.subTest(roles=roles):
                response = self.client.post("/users/add", data={**form, "role": roles})
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Location", response.headers)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertIn("Uma ou mais funções selecionadas estão indisponíveis.", response.text)
                self.assertIn(b'value="Missing Role User"', response.data)
                self.assertNotIn(b"temporary-password", response.data)
                for role in roles:
                    self.assertRegex(response.data, f'value="{role}"\\s+checked'.encode())
                with self.session_factory() as session:
                    self.assertIsNone(session.scalar(select(user_service.User.id)))
                    self.assertEqual(session.execute(select(
                        user_service.Base.metadata.tables["user_roles"]
                    )).all(), [])
        user_service.create_roles()
        self.assertEqual(self.client.post("/users/add", data={
            **form, "role": ["Exam invigilator", "Professor"],
        }).status_code, 302)
        with self.session_factory() as session:
            self.assertEqual({role.name for role in session.scalars(select(user_service.User)).one().roles},
                             {"Exam invigilator", "Professor"})

    '''
        Verify that a missing role rolls back every new user in a CSV import
        while preserving users and role associations that already existed.
    '''
    def test_missing_database_role_rolls_back_the_entire_csv_import(self):
        with self.session_factory.begin() as session:
            session.delete(session.scalar(select(user_service.Role).where(
                user_service.Role.name == "Professor"
            )))
            existing = user_service.create_user({
                "name": "Existing Student", "password": "existing-password",
                "role": "Student", "civil_id": "00000001", "courses": "Matemática A",
            }, session)
            student_id = existing.id
        contents = (
            "name,password,role,courses,civil_id\n"
            "Valid Student,first-password,Student,Matemática A,00000002\n"
            "Missing Role,second-password,Exam invigilator|Professor,Matemática A,\n"
        )
        response = self.client.post("/users/bulk-add", data={
            "file": (io.BytesIO(contents.encode()), "users.csv"),
        }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Location", response.headers)
        self.assertIn("Uma ou mais funções selecionadas estão indisponíveis.", response.text)
        with self.session_factory() as session:
            self.assertEqual(session.scalars(select(user_service.User.id)).all(), [student_id])
            self.assertEqual([role.name for role in session.get(user_service.User, student_id).roles], ["Student"])

    '''
        Verify empty and populated dashboard counts, counting each user once
        overall and once per assigned role, with navigation links and no exposed password.
    '''
    def test_home_counts_users_once_and_includes_each_assigned_role(self):
        empty = self.client.get("/")
        self.assertIn(b'id="total-users">0</dd>', empty.data)
        for role in user_service.ROLES:
            count_id = f'role-{role.lower().replace(" ", "-")}-count'
            self.assertIn(f'id="{count_id}">0</dd>'.encode(), empty.data)

        with self.session_factory.begin() as session:
            user_service.create_user({
                "name": "First User", "password": "first-password",
                "role": "Professor|Exam invigilator", "courses": "Matemática A",
            }, session)
            user_service.create_user({
                "name": "Second User", "password": "second-password",
                "role": "Student", "civil_id": "00000002", "courses": "Matemática A",
            }, session)

        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'id="total-users">2</dd>', response.data)
        self.assertIn(b'id="role-professor-count">1</dd>', response.data)
        self.assertIn(b'id="role-student-count">1</dd>', response.data)
        self.assertIn(b'id="role-administrator-count">0</dd>', response.data)
        self.assertIn(b'id="role-exam-invigilator-count">1</dd>', response.data)
        for label in ("Administrador", "Professor", "Vigilante", "Aluno"):
            self.assertIn(f"<dt>{label}</dt>", response.text)
        self.assertIn(b'href="/list_users"', response.data)
        self.assertIn(b'href="/users/add"', response.data)
        self.assertIn(b'href="/users/bulk-add"', response.data)
        self.assertNotIn(b"first-password", response.data)

    '''
        Verify that adding a user stores a verifiable password hash and displays
        the user and role on a refreshable confirmation page.
    '''
    def test_add_user_hashes_password_and_lists_role(self):
        response = self.client.post(
            "/users/add",
            data={
                "name": "Test Professor",
                "password": "temporary-password",
                "role": "Professor",
                "courses": "  Matemática A  ",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.history), 1)
        self.assertEqual(response.history[0].status_code, 302)
        self.assertEqual(response.request.path, "/list_users/sucess")
        self.assertNotIn("Set-Cookie", response.history[0].headers)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertIn("Utilizador adicionado com sucesso.", response.text)
        self.assertIn(b"Test Professor", response.data)
        self.assertIn(b"Professor", response.data)
        self.assertIn("Matemática A".encode(), response.data)
        self.assertIn("<th>Cartão de Cidadão</th>", response.text)
        self.assertIn("<td>—</td>", response.text)
        self.assertIn('href="/list_users" aria-current="page">Visualizar</a>', response.text)

        refreshed = self.client.get(response.request.full_path)
        self.assertEqual(refreshed.status_code, 200)
        self.assertIn("Utilizador adicionado com sucesso.", refreshed.text)

        with self.session_factory() as session:
            user = session.get(user_service.User, 1)
            self.assertIsNotNone(user)
            self.assertNotEqual(user.password, "temporary-password")
            self.assertTrue(check_password_hash(user.password, "temporary-password"))
            self.assertEqual(
                [member.course.name for member in user.course_memberships],
                ["Matemática A"],
            )

    def test_student_registration_generates_internal_ids_and_lists_civil_numbers(self):
        form = self.client.get("/users/add")
        self.assertLess(form.data.index(b'</fieldset>'), form.data.index(b'name="civil_id"'))
        self.assertLess(form.data.index(b'name="civil_id"'), form.data.index(b'name="courses"'))
        self.assertLess(form.data.index(b'name="courses"'), form.data.index(b'<button type="submit"'))
        self.assertIn(b'<div id="civil-id-field" hidden>', form.data)
        self.assertIn(b'inputmode="numeric" pattern="[0-9]{8}"', form.data)
        self.assertIn(b'<div id="courses-field" hidden>', form.data)
        self.assertNotIn(b'name="id"', form.data)
        for name, number in (("Ana", "00123456"), ("Bruno", "00123457")):
            response = self.client.post("/users/add", data={
                "name": name, "password": "test-password", "role": "Student", "civil_id": number,
                "courses": "Matemática A",
            }, follow_redirects=True)
            self.assertIn("Utilizador adicionado com sucesso.", response.text)
            self.assertIn("<td>Aluno</td>", response.text)
            self.assertIn(f"<td>{number}</td>", response.text)
        listing = self.client.get("/list_users")
        self.assertIn("<td>00123456</td>", listing.text)
        self.assertIn("<td>00123457</td>", listing.text)
        with self.session_factory() as session:
            identities = session.scalars(select(user_service.StudentIdentity).order_by(
                user_service.StudentIdentity.student_id,
            )).all()
            self.assertEqual([(entry.student_id, entry.civil_id_number) for entry in identities], [
                (1, "00123456"), (2, "00123457"),
            ])
            self.assertFalse(inspect(session.connection()).has_table("sqlite_sequence"))
        logged_in = self.client.post("/internal/authenticate", json={"user_id": "1", "password": "test-password"})
        self.assertEqual(logged_in.get_json(), {"user_id": "1", "roles": ["Student"]})
        rejected = self.client.post("/internal/authenticate", json={
            "user_id": "00123456", "password": "test-password",
        })
        self.assertEqual(rejected.status_code, 401)

    def test_registration_saves_new_and_existing_courses_from_the_picker(self):
        course_names = ["Matemática A", "Física e Química A", "História, Cultura e Artes"]
        with self.session_factory.begin() as session:
            session.add_all(user_service.Course(name=name) for name in course_names)

        form = self.client.get("/users/add").text
        self.assertIn('<select id="courses" name="courses" multiple', form)
        self.assertIn('<option value="Matemática A">Matemática A</option>', form)
        self.assertLess(form.index('value="Física e Química A"'), form.index('value="Matemática A"'))

        new_course = "Geometria Descritiva A"
        selected_courses = [course_names[0], course_names[2], new_course]
        data = {"name": "Ana", "password": "", "role": "Professor", "courses": selected_courses}
        invalid = self.client.post("/users/add", data=data).text
        for name in selected_courses:
            self.assertIn(f'<option value="{name}" selected>{name}</option>', invalid)
        self.assertNotIn('<option value="Física e Química A" selected>', invalid)
        with self.session_factory() as session:
            self.assertEqual(set(session.scalars(select(user_service.Course.name))), set(course_names))

        saved = self.client.post("/users/add", data={**data, "password": "test-password"})
        self.assertEqual(saved.status_code, 302)
        with self.session_factory() as session:
            user = session.scalars(select(user_service.User)).one()
            self.assertEqual({member.course.name for member in user.course_memberships}, set(selected_courses))
            self.assertEqual(set(session.scalars(select(user_service.Course.name))), set(course_names) | {new_course})
        self.assertIn(f'<option value="{new_course}">{new_course}</option>', self.client.get("/users/add").text)

    def test_registration_restores_only_fields_applicable_to_selected_roles(self):
        cases = (
            (("Student",), True, True),
            (("Professor",), False, True),
            (("Professor", "Exam invigilator"), False, True),
            (("Exam invigilator",), False, False),
            (("Administrator",), False, False),
            ((), False, False),
        )
        for roles, civil_visible, courses_visible in cases:
            with self.subTest(roles=roles):
                response = self.client.post("/users/add", data={
                    "name": "", "password": "test-password", "role": list(roles),
                    "civil_id": "00123456", "courses": "Matemática A",
                })
                self.assertEqual(response.status_code, 200)
                self.assertIn("O nome e a palavra-passe são obrigatórios.", response.text)
                for role in roles:
                    self.assertRegex(response.text, rf'value="{role}"\s+checked')
                civil_hidden = "" if civil_visible else " hidden"
                courses_hidden = "" if courses_visible else " hidden"
                self.assertIn(f'<div id="civil-id-field"{civil_hidden}>', response.text)
                self.assertIn(f'<div id="courses-field"{courses_hidden}>', response.text)
                civil_attribute = "required" if civil_visible else "disabled"
                self.assertRegex(response.text, rf'id="civil_id"[^>]*\s{civil_attribute}>')
                courses_attribute = "required" if courses_visible else "disabled"
                self.assertRegex(response.text, rf'id="courses"[^>]*\s{courses_attribute}>')
                self.assertEqual('value="Matemática A"' in response.text, courses_visible)
                self.assertNotIn("00123456", response.text)

    def test_registration_validates_student_civil_id(self):
        form = {
            "name": "Student", "password": "test-password", "role": "Student",
            "civil_id": "00123456", "courses": "Matemática A",
        }
        self.assertEqual(self.client.post("/users/add", data=form).status_code, 302)
        invalid_format = "O número de Cartão de Cidadão deve ter exatamente 8 algarismos."
        cases = (
            ({"civil_id": ""}, "O número de Cartão de Cidadão é obrigatório para alunos."),
            ({"civil_id": "1234567"}, invalid_format),
            ({"civil_id": "123456789"}, invalid_format),
            ({"civil_id": "1234567A"}, invalid_format),
            ({"civil_id": "1234567８"}, invalid_format),
            ({"civil_id": " 00123456 "}, invalid_format),
            ({"name": "Another student"}, "Este número de Cartão de Cidadão já está registado."),
            ({"role": "Professor"}, "O número de Cartão de Cidadão só pode ser registado para alunos."),
        )
        for changes, message in cases:
            with self.subTest(changes=changes):
                rejected = self.client.post("/users/add", data={**form, **changes})
                self.assertEqual(rejected.status_code, 200)
                self.assertIn(message, rejected.text)
                self.assertNotIn(b"00123456", rejected.data)
        with self.session_factory() as session:
            self.assertEqual(session.scalars(select(user_service.User.id)).all(), [1])

    def test_bulk_add_rejects_an_invalid_civil_id_without_saving_any_users(self):
        for invalid_number in ("1234567", "123456789", "1234567A"):
            with self.subTest(civil_id=invalid_number):
                csv_contents = (
                    "name,password,role,courses,civil_id\n"
                    "Valid Student,test-password,Student,Biologia,00000001\n"
                    f"Invalid Student,test-password,Student,Biologia,{invalid_number}\n"
                )
                response = self.client.post("/users/bulk-add", data={
                    "file": (io.BytesIO(csv_contents.encode()), "users.csv"),
                })
                self.assertEqual(response.status_code, 200)
                self.assertIn("O número de Cartão de Cidadão deve ter exatamente 8 algarismos.", response.text)
                with self.session_factory() as session:
                    self.assertEqual(session.scalars(select(user_service.User.id)).all(), [])

    def test_bulk_add_rejects_internal_id_column(self):
        contents = b"id,name,password,role,civil_id\n42,Student,test-password,Student,00123456\n"
        response = self.client.post("/users/bulk-add", data={
            "file": (io.BytesIO(contents), "users.csv"),
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("O CSV deve conter as colunas name, password e role.", response.text)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(user_service.User.id)))

    '''
        Verify that multiple roles are saved and the ID is generated by SQLite
        even when a form submission includes an ID.
    '''
    def test_add_user_accepts_multiple_roles_and_ignores_supplied_id(self):
        form = {
            "id": "42",
            "name": "Multi-role User",
            "password": "temporary-password",
            "role": ["Professor", "Exam invigilator"],
            "courses": "Matemática A",
        }
        response = self.client.post("/users/add", data=form)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/list_users/sucess")
        self.assertNotIn("Set-Cookie", response.headers)

        with self.session_factory() as session:
            user = session.get(user_service.User, 1)
            self.assertEqual(
                {role.name for role in user.roles},
                {"Professor", "Exam invigilator"},
            )
            self.assertEqual([member.course.name for member in user.course_memberships], ["Matemática A"])
            self.assertEqual(session.scalars(select(user_service.User.id)).all(), [1])

    def test_registration_rejects_courses_for_ineligible_roles(self):
        for role in ("Administrator", "Exam invigilator"):
            with self.subTest(role=role):
                response = self.client.post("/users/add", data={
                    "name": "New User", "password": "temporary-password",
                    "role": role, "courses": "Matemática A",
                })
                self.assertEqual(response.status_code, 200)
                self.assertIn("Apenas alunos e professores podem ter disciplinas associadas.", response.text)

        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(user_service.User.id)))
            self.assertIsNone(session.scalar(select(user_service.Course.id)))

    def test_registration_requires_courses_for_students_and_professors(self):
        cases = (
            ("Student", "01000001"),
            ("Professor", ""),
            ("Professor|Exam invigilator", ""),
        )
        message = "Indica pelo menos uma disciplina para alunos e professores."
        for role, civil_id in cases:
            with self.subTest(role=role):
                form = self.client.post("/users/add", data={
                    "name": "Sem disciplina", "password": "temporary-password", "role": role,
                    "civil_id": civil_id, "courses": " |  | ",
                })
                self.assertEqual(form.status_code, 200)
                self.assertIn(message, form.text)

                contents = (
                    "name,password,role,courses,civil_id\n"
                    "Gestor,first-password,Administrator,,\n"
                    f"Sem disciplina,temporary-password,{role},,{civil_id}\n"
                )
                imported = self.client.post("/users/bulk-add", data={
                    "file": (io.BytesIO(contents.encode()), "users.csv"),
                })
                self.assertEqual(imported.status_code, 200)
                self.assertIn(message, imported.text)
                with self.session_factory() as session:
                    self.assertIsNone(session.scalar(select(user_service.User.id)))

    def test_registration_rejects_incompatible_roles_in_form_and_csv(self):
        cases = (
            ("Student", "Professor"),
            ("Student", "Exam invigilator"),
            ("Student", "Administrator"),
            ("Administrator", "Professor"),
            ("Administrator", "Exam invigilator"),
            ("Professor", "Exam invigilator", "Administrator"),
        )
        message = "Só é possível combinar as funções de Professor e de Vigilante."
        for roles in cases:
            with self.subTest(roles=roles):
                civil_id = "01000001" if "Student" in roles else ""
                form = self.client.post("/users/add", data={
                    "civil_id": civil_id, "name": "Incompatible Roles", "password": "temporary-password",
                    "role": list(roles),
                })
                self.assertEqual(form.status_code, 200)
                self.assertIn(message, form.text)

                contents = (
                    "civil_id,name,password,role,courses\n"
                    ",Valid First Row,first-password,Professor|Exam invigilator,Matemática A\n"
                    f"{civil_id},Incompatible Roles,temporary-password,{'|'.join(roles)},\n"
                )
                imported = self.client.post("/users/bulk-add", data={
                    "file": (io.BytesIO(contents.encode()), "users.csv"),
                })
                self.assertEqual(imported.status_code, 200)
                self.assertIn(message, imported.text)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(user_service.User.id)))

    def test_bulk_add_rejects_courses_for_ineligible_roles_atomically(self):
        for role in ("Administrator", "Exam invigilator"):
            with self.subTest(role=role):
                csv_contents = (
                    "name,password,role,courses\n"
                    "Valid First,first-password,Professor|Exam invigilator,Matemática A\n"
                    f"Invalid Second,second-password,{role},Biologia\n"
                )
                response = self.client.post("/users/bulk-add", data={
                    "file": (io.BytesIO(csv_contents.encode("utf-8")), "users.csv"),
                })
                self.assertEqual(response.status_code, 200)
                self.assertIn("Apenas alunos e professores podem ter disciplinas associadas.", response.text)

        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(user_service.User.id)))
            self.assertIsNone(session.scalar(select(user_service.Course.id)))

    def test_bulk_add_validates_courses_before_skipping_identical_legacy_rows(self):
        with self.session_factory.begin() as session:
            user = user_service.create_user({
                "name": "Existing User", "password": "temporary-password", "role": "Administrator",
            }, session)
            user_service.add_user_courses(user, {"Matemática A"}, session)

        csv_contents = (
            "name,password,role,courses\n"
            "Existing User,temporary-password,Administrator,Matemática A\n"
        )
        response = self.client.post("/users/bulk-add", data={
            "file": (io.BytesIO(csv_contents.encode("utf-8")), "users.csv"),
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("Apenas alunos e professores podem ter disciplinas associadas.", response.text)

    '''
        Verify that CSV import confirms the imported count, lists both users,
        and saves pipe-separated roles with a verifiable password hash.
    '''
    def test_bulk_add_imports_csv_users_and_multiple_roles(self):
        csv_contents = (
            "civil_id,name,password,role,courses\n"
            "00000001,Student One,student-password,Student,Matemática A | Biologia | Biologia\n"
            ",Professor Two,professor-password,Professor|Exam invigilator,  Biologia  \n"
        )
        response = self.client.post(
            "/users/bulk-add",
            data={
                "file": (io.BytesIO(csv_contents.encode("utf-8")), "users.csv")
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.history), 1)
        self.assertEqual(response.history[0].status_code, 302)
        self.assertEqual(response.request.path, "/list_users/sucess")
        self.assertEqual(response.request.args.get("count"), "2")
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertIn("2 utilizadores importados com sucesso.", response.text)
        self.assertIn(b"Student One", response.data)
        self.assertIn(b"Professor Two", response.data)
        self.assertIn(b"Biologia", response.data)

        with self.session_factory() as session:
            student = session.get(user_service.User, 1)
            user = session.get(user_service.User, 2)
            biology = user.course_memberships[0].course
            self.assertEqual(biology.name, "Biologia")
            self.assertEqual(
                {member.course.name for member in student.course_memberships},
                {"Matemática A", "Biologia"},
            )
            self.assertIn(biology, [member.course for member in student.course_memberships])
            self.assertEqual(
                {role.name for role in user.roles},
                {"Professor", "Exam invigilator"},
            )
            self.assertTrue(
                check_password_hash(user.password, "professor-password")
            )

        same_users = (
            "name,password,role,courses,civil_id\n"
            "Student One,student-password,Student,Biologia|Matemática A,00000001\n"
            "Professor Two,professor-password,Exam invigilator|Professor,Biologia,\n"
        )
        response = self.client.post("/users/bulk-add", data={
            "file": (io.BytesIO(same_users.encode()), "users.csv"),
        }, follow_redirects=True)
        self.assertIn("A importação terminou sem novos utilizadores.", response.text)

    '''
        Verify that an invalid role in a later CSV row rejects the whole batch,
        including earlier valid users and skipped duplicate rows, and displays
        the error on the upload form.
    '''
    def test_bulk_add_rejects_invalid_batch_atomically(self):
        csv_contents = (
            "name,password,role,courses\n"
            "Valid First,first-password,Professor,Matemática A\n"
            "Valid First,first-password,Professor,Matemática A\n"
            "Invalid Second,second-password,Not a role,\n"
        )
        response = self.client.post(
            "/users/bulk-add",
            data={
                "file": (io.BytesIO(csv_contents.encode("utf-8")), "users.csv")
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.path, "/users/bulk-add")
        self.assertNotIn("Location", response.headers)
        self.assertIn(b'enctype="multipart/form-data"', response.data)
        self.assertIn("Função inválida.", response.text)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(user_service.User.id)))

    '''
        Verify that repeated staff rows are skipped and staff with the same name
        and different account details receive separate IDs.
    '''
    def test_bulk_add_skips_identical_staff_rows_and_allows_homonyms(self):
        duplicate_csv = (
            "name,password,role,courses\n"
            "Alex Silva,first-password,Exam invigilator,\n"
            "Alex Silva,first-password,Exam invigilator,\n"
            "Alex Silva,second-password,Professor,Matemática A\n"
        )
        response = self.client.post(
            "/users/bulk-add",
            data={
                "file": (io.BytesIO(duplicate_csv.encode("utf-8")), "users.csv")
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.history[0].status_code, 302)
        self.assertEqual(response.request.path, "/list_users/sucess")
        self.assertEqual(response.request.args.get("count"), "2")
        self.assertIn("2 utilizadores importados com sucesso.", response.text)
        with self.session_factory() as session:
            first, second = session.scalars(select(user_service.User).order_by(user_service.User.id)).all()
            self.assertEqual((first.id, second.id), (1, 2))
            self.assertEqual(first.name, second.name)
            self.assertTrue(check_password_hash(first.password, "first-password"))
            self.assertTrue(check_password_hash(second.password, "second-password"))
            self.assertEqual([role.name for role in first.roles], ["Exam invigilator"])
            self.assertEqual([role.name for role in second.roles], ["Professor"])

    '''
        Verify that matching existing users are skipped, ignoring surrounding
        whitespace and role order, while new users are imported and stored data is preserved.
    '''
    def test_bulk_add_skips_existing_users_and_preserves_their_data(self):
        with self.session_factory.begin() as session:
            existing = user_service.create_user({
                "name": "Existing User", "password": "original-password",
                "role": "Professor|Exam invigilator", "courses": "Biologia",
            }, session)
            original_hash = existing.password
        contents = (
            "civil_id,name,password,role,courses\n"
            "00000002,New First,first-password,Student,Matemática A\n"
            ", Existing User ,original-password, Professor|Exam invigilator|Professor ,Biologia\n"
            ",Existing User,original-password,Exam invigilator|Professor,Biologia\n"
            ",New Last,last-password,Professor,Matemática A\n"
        )
        response = self.client.post("/users/bulk-add", data={
            "file": (io.BytesIO(contents.encode()), "users.csv"),
        }, content_type="multipart/form-data", follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.path, "/list_users/sucess")
        self.assertEqual(response.request.args.get("count"), "2")
        self.assertIn("2 utilizadores importados com sucesso.", response.text)
        with self.session_factory() as session:
            self.assertEqual(session.scalars(select(user_service.User.id).order_by(user_service.User.id)).all(),
                             [1, 2, 3])
            existing = session.get(user_service.User, 1)
            self.assertEqual(existing.name, "Existing User")
            self.assertEqual(existing.password, original_hash)
            self.assertEqual(
                [member.course.name for member in existing.course_memberships],
                ["Biologia"],
            )
            self.assertEqual({role.name for role in existing.roles}, {"Professor", "Exam invigilator"})

    '''
        Verify that name, password, or course conflicts with an earlier CSV reject
        the entire later import, report the line, and preserve existing users
        and role associations while keeping civil IDs and passwords private.
    '''
    def test_bulk_add_conflicts_with_an_earlier_csv_reject_the_entire_batch(self):
        first_csv = (
            "civil_id,name,password,role,courses\n"
            "00000001,Henrique Matias,original-secret,Student,Biologia\n"
        )
        response = self.client.post("/users/bulk-add", data={
            "file": (io.BytesIO(first_csv.encode()), "first.csv"),
        }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 302)
        with self.session_factory() as session:
            original_hash = session.get(user_service.User, 1).password

        cases = (
            ("name", "Leonardo", "original-secret", "Biologia"),
            ("password", "Henrique Matias", "replacement-secret", "Biologia"),
            ("course", "Henrique Matias", "original-secret", "Fisica"),
        )
        for field, name, password, course in cases:
            with self.subTest(field=field):
                second_csv = (
                    "civil_id,name,password,role,courses\n"
                    ",New Before,new-before-secret,Professor,Matemática A\n"
                    f"00000001,{name},{password},Student,{course}\n"
                    ",New After,new-after-secret,Professor,Matemática A\n"
                )
                response = self.client.post("/users/bulk-add", data={
                    "file": (io.BytesIO(second_csv.encode()), "second.csv"),
                }, content_type="multipart/form-data")

                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Location", response.headers)
                self.assertIn(
                    "A linha 3 do CSV contém um número de Cartão de Cidadão já registado. "
                    "A importação foi anulada.", response.text,
                )
                self.assertNotIn(b'class="message success"', response.data)
                self.assertNotIn(b"original-secret", response.data)
                self.assertNotIn(b"replacement-secret", response.data)
                self.assertNotIn(b"new-before-secret", response.data)
                self.assertNotIn(b"00000001", response.data)
                with self.session_factory() as session:
                    self.assertEqual(session.scalars(select(user_service.User.id)).all(), [1])
                    existing = session.get(user_service.User, 1)
                    self.assertEqual(existing.name, "Henrique Matias")
                    self.assertEqual(existing.password, original_hash)
                    self.assertEqual(
                        [member.course.name for member in existing.course_memberships],
                        ["Biologia"],
                    )
                    self.assertEqual({role.name for role in existing.roles}, {"Student"})
                    associations = user_service.Base.metadata.tables["user_roles"]
                    self.assertEqual(len(session.execute(select(associations)).all()), 1)

    '''
        Verify that importing the same users again adds no records, preserves
        existing data, and shows a repeatable zero-import confirmation.
    '''
    def test_bulk_add_only_existing_users_reports_no_new_imports(self):
        contents = b"name,password,role,courses,civil_id\nFirst User,first-password,Student,Biologia,00000001\n"
        for expected_count in ("1", "0"):
            response = self.client.post("/users/bulk-add", data={
                "file": (io.BytesIO(contents), "users.csv"),
            }, content_type="multipart/form-data", follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.history[0].status_code, 302)
            self.assertEqual(response.request.path, "/list_users/sucess")
            self.assertEqual(response.request.args.get("count"), expected_count)
            self.assertNotIn("Set-Cookie", response.history[0].headers)
            self.assertNotIn("Set-Cookie", response.headers)
            with self.session_factory() as session:
                user = session.get(user_service.User, 1)
                current = (user.name, user.password, {role.name for role in user.roles})
                self.assertEqual(session.scalars(select(user_service.User.id)).all(), [1])
            if expected_count == "1":
                self.assertIn("1 utilizador importado com sucesso.", response.text)
                original = current
            else:
                self.assertEqual(current, original)
        self.assertIn("A importação terminou sem novos utilizadores.", response.text)
        self.assertNotIn("Utilizador adicionado com sucesso.", response.text)
        self.assertNotIn(b'class="message error"', response.data)
        refreshed = self.client.get(response.request.full_path)
        self.assertIn("A importação terminou sem novos utilizadores.", refreshed.text)

    '''
        Verify that every occurrence of a student's civil ID is checked, so a matching
        row cannot hide a later name or password conflict in the same CSV.
        The complete new batch must be rejected without altering existing users.
    '''
    def test_repeated_civil_ids_cannot_hide_conflicting_data(self):
        first_csv = b"name,password,role,courses,civil_id\nHenrique Matias,original-secret,Student,Biologia,00000001\n"
        self.assertEqual(self.client.post("/users/bulk-add", data={
            "file": (io.BytesIO(first_csv), "first.csv"),
        }).status_code, 302)
        cases = (
            ("Leonardo", "original-secret"),
            ("Henrique Matias", "replacement-secret"),
        )
        for name, password in cases:
            with self.subTest(name=name, changed_password=password != "original-secret"):
                contents = (
                    "name,password,role,courses,civil_id\n"
                    "Henrique Matias,original-secret,Student,Biologia,00000001\n"
                    "New User,new-secret,Professor,Biologia,\n"
                    f"{name},{password},Student,Biologia,00000001\n"
                )
                response = self.client.post("/users/bulk-add", data={
                    "file": (io.BytesIO(contents.encode()), "second.csv"),
                })
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Location", response.headers)
                self.assertIn(
                    "A linha 4 do CSV contém um número de Cartão de Cidadão já registado.",
                    response.text,
                )
                self.assertIn("A importação foi anulada.", response.text)
                with self.session_factory() as session:
                    self.assertEqual(session.scalars(select(user_service.User.id)).all(), [1])
                    existing = session.get(user_service.User, 1)
                    self.assertEqual(existing.name, "Henrique Matias")
                    self.assertTrue(check_password_hash(existing.password, "original-secret"))
                    self.assertEqual([assigned.name for assigned in existing.roles], ["Student"])

    '''
        Verify that files without user rows remain invalid, rather than being
        mistaken for valid imports containing only existing users.
    '''
    def test_bulk_add_rejects_files_without_users(self):
        for contents in (b"name,password,role\n", b"name,password,role\n\n,,\n"):
            with self.subTest(contents=contents):
                response = self.client.post("/users/bulk-add", data={
                    "file": (io.BytesIO(contents), "empty.csv"),
                }, content_type="multipart/form-data")
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Location", response.headers)
                self.assertIn("O ficheiro CSV não contém utilizadores.", response.text)
                with self.session_factory() as session:
                    self.assertIsNone(session.scalar(select(user_service.User.id)))

    '''
        Verify that the confirmation URL displays success while the normal user
        listing displays neither success nor error feedback.
    '''
    def test_success_route_displays_confirmation(self):
        success = self.client.get("/list_users/sucess")
        self.assertEqual(success.status_code, 200)
        self.assertIn("Utilizador adicionado com sucesso.", success.text)
        listing = self.client.get("/list_users")
        self.assertNotIn(b'class="message success"', listing.data)
        self.assertNotIn(b'class="message error"', listing.data)

    '''
        Verify that missing details and invalid or missing roles
        display specific form errors without redirects or password disclosure.
    '''
    def test_add_user_renders_form_with_validation_messages(self):
        form = {
            "name": "Test User", "password": "test-password",
            "role": "Professor",
        }
        cases = (
            ({"name": ""}, "O nome e a palavra-passe são obrigatórios."),
            ({"role": ""}, "Seleciona pelo menos uma função."),
            ({"role": "Unknown"}, "Função inválida."),
        )
        for changes, message in cases:
            with self.subTest(changes=changes):
                response = self.client.post("/users/add", data={**form, **changes})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.request.path, "/users/add")
                self.assertNotIn("Location", response.headers)
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertIn(message, response.text)
                self.assertIn(b'<form method="post"', response.data)
                self.assertNotIn(b"test-password", response.data)

    '''
        Verify that a CSV with invalid UTF-8 bytes displays an error on the
        upload form without redirecting.
    '''
    def test_bulk_add_renders_form_with_invalid_csv_message(self):
        response = self.client.post(
            "/users/bulk-add",
            data={"file": (io.BytesIO(b"\xff"), "users.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.path, "/users/bulk-add")
        self.assertNotIn("Location", response.headers)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertIn(b'enctype="multipart/form-data"', response.data)
        self.assertRegex(response.text, r'<button type="button" id="csv-file-button"[^>]*>Escolher ficheiro</button>')
        self.assertIn(">Importar utilizadores</button>", response.text)
        self.assertIn("Ficheiro CSV inválido.", response.text)

    '''
        Verify that malformed, empty, and negative counts do not display
        a successful bulk-import message.
    '''
    def test_success_route_handles_invalid_import_counts(self):
        for count in ("invalid", "", "-1"):
            with self.subTest(count=count):
                response = self.client.get(
                    "/list_users/sucess", query_string={"count": count}
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn("Utilizador adicionado com sucesso.", response.text)


if __name__ == "__main__":
    unittest.main()
