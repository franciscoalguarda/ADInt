import csv
import io
import os
import re
from hashlib import sha256
from pathlib import Path
from secrets import compare_digest, token_hex
from tempfile import gettempdir

from flask import Flask, jsonify, redirect, render_template, request, url_for
from sqlalchemy import case, create_engine, event, func, inspect, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import joinedload, selectinload, sessionmaker
from sqlalchemy.exc import IntegrityError
from os import path
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.exceptions import HTTPException

if __package__:
    from .user_data import CIVIL_ID_LENGTH, Base, Course, Role, StudentIdentity, User, UserCourse
else:
    from user_data import CIVIL_ID_LENGTH, Base, Course, Role, StudentIdentity, User, UserCourse

app = Flask(__name__)
app.config["USER_PROXY_SECRET"] = os.environ.get("USER_PROXY_SECRET")

DATABASE_FILE = path.join(path.dirname(path.abspath(__file__)), "users.sqlite")
db_exists = False
if path.exists(DATABASE_FILE):
    db_exists = True
    print("\t database already exists")

engine = create_engine(os.environ.get("USER_DATABASE_URL", 'sqlite:///%s'%(DATABASE_FILE)), echo=False)

# EduQA national upper-secondary exams for 2026/2027, one entry per subject.
# https://eduqa.pt/wp-content/uploads/2026/11/EDUQA_AvExterna_CartaSolicitacao2027.pdf#page=3
NATIONAL_EXAM_COURSES = (
    "Alemão",
    "Biologia e Geologia",
    "Desenho A",
    "Economia A",
    "Espanhol",
    "Filosofia",
    "Física e Química A",
    "Francês",
    "Geografia A",
    "Geometria Descritiva A",
    "História A",
    "História B",
    "História da Cultura e das Artes",
    "Inglês",
    "Italiano",
    "Latim A",
    "Literatura Portuguesa",
    "Mandarim",
    "Matemática A",
    "Matemática Aplicada às Ciências Sociais",
    "Matemática B",
    "Português",
    "Português Língua Não Materna",
    "Português Língua Segunda",
)

# Force foreign key constraints verification in SQLite
@event.listens_for(engine, "connect")
def enable_foreign_keys(connection, _):
    connection.execute("PRAGMA foreign_keys=ON")

def initialize_database(database_engine):
    with database_engine.begin() as connection:
        # Serialize the schema check and upgrade across SQLite processes.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        Base.metadata.create_all(connection)
        connection.execute(
            insert(Course).on_conflict_do_nothing(index_elements=[Course.name]),
            [{"name": name} for name in NATIONAL_EXAM_COURSES],
        )
        schema = inspect(connection)
        columns = schema.get_columns("users")
        if any(column["name"] == "course" for column in columns):
            old_value = connection.exec_driver_sql(
                "SELECT 1 FROM users WHERE trim(course) <> '' LIMIT 1"
            ).scalar()
            if old_value is None:
                connection.exec_driver_sql("ALTER TABLE users DROP COLUMN course")
        if any(column["name"] == "role_id" for column in schema.get_columns("user_courses")):
            connection.exec_driver_sql("ALTER TABLE user_courses RENAME TO user_courses_old")
            UserCourse.__table__.create(connection)
            connection.exec_driver_sql(
                "INSERT INTO user_courses (user_id, course_id) "
                "SELECT DISTINCT user_id, course_id FROM user_courses_old"
            )
            connection.exec_driver_sql("DROP TABLE user_courses_old")

        autoincrement_tables = set(connection.exec_driver_sql(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND upper(sql) LIKE '% AUTOINCREMENT%'"
        ).scalars())
        remove_sequence = not autoincrement_tables and schema.has_table("sqlite_sequence")

    if remove_sequence:
        # SQLite removes the unused internal sequence table when rebuilding the file.
        with database_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql("VACUUM")


initialize_database(engine)

Session = sessionmaker(bind=engine)
# session = Session()

# Database access functions
ROLE_LABELS = {
    "Administrator": "Administrador",
    "Professor": "Professor",
    "Exam invigilator": "Vigilante",
    "Student": "Aluno",
}
ROLES = list(ROLE_LABELS)
CIVIL_ID_PATTERN = rf"[0-9]{{{CIVIL_ID_LENGTH}}}"
UNKNOWN_USER_PASSWORD_HASH = generate_password_hash(token_hex(32))


@app.template_filter("role_label")
def role_label(role):
    return ROLE_LABELS.get(role, role)


# Function to create default roles in the database if they do not already exist.
def create_roles():
    with Session.begin() as session:
        for role_name in ROLES:
            role = session.scalar(
                select(Role).where(Role.name == role_name)
            )

            if role is None:
                session.add(Role(name=role_name))

    print("Default roles verified.")


create_roles()

# User listing
def get_all_users():
    query = select(User).options(
        selectinload(User.roles),
        selectinload(User.course_memberships).joinedload(UserCourse.course),
        joinedload(User.student_identity),
    ).order_by(User.id)

    with Session() as session:
        return session.scalars(query).all()


def get_total_users():
    with Session() as session:
        return session.scalar(select(func.count(User.id)))


def get_role_counts():
    query = (
        select(Role.name, func.count(User.id))
        .outerjoin(Role.users)
        .group_by(Role.id, Role.name)
    )
    with Session() as session:
        role_counts = dict(session.execute(query).all())

    return {role: role_counts.get(role, 0) for role in ROLES}


# User id validation
def validate_user_id(value):
    try:
        user_id = int(str(value).strip())
    except (TypeError, ValueError) as error:
        raise ValueError("invalid_id") from error

    # Require a positive identifier within the signed 64-bit range.
    if user_id <= 0 or user_id > 2**63 - 1:
        raise ValueError("invalid_id_range")

    return user_id


def validate_wire_id(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise ValueError("invalid_id")
    return validate_user_id(value)


# User name and password validation
def validate_user_details(name, password):
    if not name or not password.strip():
        raise ValueError("missing_details")

# Role lookup by user data
def get_role_names(user_data):
    if hasattr(user_data, "getlist"):
        role_values = user_data.getlist("role")
    else:
        role_values = [user_data.get("role") or ""]

    role_names = []
    for value in role_values:
        for role_name in value.split("|"):
            role_name = role_name.strip()
            if role_name not in role_names:
                role_names.append(role_name)

    return role_names

# Role validation
def validate_role_names(role_names):
    if not role_names or role_names == [""]:
        raise ValueError("missing_role")

    for role_name in role_names:
        if role_name not in ROLES:
            raise ValueError("invalid_role")
    if len(role_names) > 1 and set(role_names) != {"Professor", "Exam invigilator"}:
        raise ValueError("incompatible_roles")


def parse_course_names(values):
    return {name.strip() for value in values for name in value.split("|")} - {""}


def get_course_names(user_data, role_names):
    if hasattr(user_data, "getlist"):
        values = user_data.getlist("courses")
    else:
        values = [user_data.get("courses") or ""]
    course_names = parse_course_names(values)
    requires_courses = not {"Student", "Professor"}.isdisjoint(role_names)
    if requires_courses and not course_names:
        raise ValueError("missing_courses")
    if course_names and not requires_courses:
        raise ValueError("courses_not_allowed")
    return course_names


def add_user_courses(user, names, session):
    if not names:
        return

    session.execute(
        insert(Course).on_conflict_do_nothing(index_elements=[Course.name]),
        [{"name": name} for name in sorted(names)],
    )
    course_ids = session.scalars(select(Course.id).where(Course.name.in_(names)))
    user.course_memberships.extend(UserCourse(course_id=course_id) for course_id in course_ids)


def csv_row_matches(user, user_data, civil_id, course_names):
    return (
        user.name == (user_data.get("name") or "").strip()
        and {role.name for role in user.roles} == set(get_role_names(user_data))
        and {member.course.name for member in user.course_memberships} == course_names
        and (not civil_id or (
            user.student_identity is not None and user.student_identity.civil_id_number == civil_id
        ))
        and check_password_hash(user.password, user_data.get("password") or "")
    )


class DuplicateCivilIdError(ValueError):
    def __init__(self, line_number=None):
        super().__init__("duplicate_civil_id" if line_number is None else "duplicate_csv_civil_id")
        self.line_number = line_number


def get_civil_id(user_data, role_names):
    submitted_civil_id = user_data.get("civil_id") or ""
    civil_id = submitted_civil_id.strip()
    if "Student" in role_names:
        if not civil_id:
            raise ValueError("missing_civil_id")
        if not re.fullmatch(CIVIL_ID_PATTERN, submitted_civil_id):
            raise ValueError("invalid_civil_id")
    elif civil_id:
        raise ValueError("civil_id_student_only")
    return civil_id


# User creation and saving
def create_user(user_data, session):
    name = (user_data.get("name") or "").strip()
    password = user_data.get("password") or ""
    role_names = get_role_names(user_data)

    validate_user_details(name, password)
    validate_role_names(role_names)
    civil_id = get_civil_id(user_data, role_names)
    course_names = get_course_names(user_data, role_names)
    if civil_id:
        already_registered = select(StudentIdentity).where(StudentIdentity.civil_id_number == civil_id).exists()
        if session.scalar(select(already_registered)):
            raise DuplicateCivilIdError()

    role_query = select(Role).where(Role.name.in_(role_names))
    roles = session.scalars(role_query).all()
    if len(roles) != len(role_names):
        raise ValueError("unavailable_role")

    user = User(
        name=name,
        password=generate_password_hash(password),
        roles=roles,
    )
    if civil_id:
        user.student_identity = StudentIdentity(civil_id_number=civil_id)
    session.add(user)
    add_user_courses(user, course_names, session)
    session.flush()
    return user

# CSV import
def validate_csv_upload(upload):
    if upload is None or not upload.filename:
        raise ValueError("missing_file")

    if not upload.filename.lower().endswith(".csv"):
        raise ValueError("invalid_csv")

# CSV header validation
def validate_csv_headers(headers):
    required_columns = {"name", "password", "role"}
    allowed_columns = required_columns | {"courses", "civil_id"}
    actual_columns = set(headers)
    duplicate_columns = len(headers) != len(actual_columns)

    if not required_columns <= actual_columns <= allowed_columns or duplicate_columns:
        raise ValueError("invalid_csv_headers")

# CSV reading
def read_users_csv(upload):
    validate_csv_upload(upload)
    contents = upload.read().decode("utf-8-sig")
    stream = io.StringIO(contents, newline="")
    reader = csv.DictReader(stream, strict=True)
    validate_csv_headers(reader.fieldnames or [])
    return reader

# CSV row validation
def validate_csv_row(row, line_number):
    extra_fields = None in row
    missing_fields = None in row.values()

    if extra_fields or missing_fields:
        raise ValueError("invalid_csv_row")

# CSV user row extraction
def get_csv_user_rows(reader):
    for row in reader:
        line_number = reader.line_num
        validate_csv_row(row, line_number)
        if any(value.strip() for value in row.values()):
            yield line_number, row

# CSV user saving
def save_csv_users(reader, session):
    count = 0
    found_rows = False
    for line_number, row in get_csv_user_rows(reader):
        found_rows = True
        role_names = get_role_names(row)
        validate_role_names(role_names)
        civil_id = get_civil_id(row, role_names)
        course_names = get_course_names(row, role_names)
        same_name = session.scalars(select(User).where(User.name == row["name"].strip()))
        if any(csv_row_matches(user, row, civil_id, course_names) for user in same_name):
            continue
        try:
            create_user(row, session)
        except DuplicateCivilIdError as error:
            raise DuplicateCivilIdError(line_number) from error
        count += 1

    if not found_rows:
        raise ValueError("empty_csv")

    return count

# CSV import handling
def import_users_from_csv(upload):
    try:
        reader = read_users_csv(upload)
        with Session.begin() as session:
            # Check duplicates after getting the write lock to serialize overlapping uploads.
            if session.bind.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            return save_csv_users(reader, session)
    except UnicodeDecodeError as error:
        raise ValueError("invalid_csv") from error
    except csv.Error as error:
        raise ValueError("invalid_csv") from error
    except IntegrityError as error:
        raise ValueError("csv_integrity_error") from error


def get_error_message(reason, **details):
    messages = {
        "missing_civil_id": "O número de Cartão de Cidadão é obrigatório para alunos.",
        "invalid_civil_id": f"O número de Cartão de Cidadão deve ter exatamente {CIVIL_ID_LENGTH} algarismos.",
        "duplicate_civil_id": "Este número de Cartão de Cidadão já está registado.",
        "civil_id_student_only": "O número de Cartão de Cidadão só pode ser registado para alunos.",
        "missing_courses": "Indica pelo menos uma disciplina para alunos e professores.",
        "courses_not_allowed": "Apenas alunos e professores podem ter disciplinas associadas.",
        "invalid_role": "Função inválida.",
        "incompatible_roles": "Só é possível combinar as funções de Professor e de Vigilante.",
        "unavailable_role": "Uma ou mais funções selecionadas estão indisponíveis. Tenta novamente mais tarde.",
        "invalid_csv": "Ficheiro CSV inválido.",
        "missing_details": "O nome e a palavra-passe são obrigatórios.",
        "missing_role": "Seleciona pelo menos uma função.",
        "missing_file": "Seleciona um ficheiro CSV.",
        "invalid_csv_headers": (
            "O CSV deve conter as colunas name, password e role. "
            "Inclui courses para alunos e professores e civil_id para alunos."
        ),
        "invalid_csv_row": "O número de campos da linha CSV não corresponde ao cabeçalho.",
        "empty_csv": "O ficheiro CSV não contém utilizadores.",
        "csv_integrity_error": "Ocorreu um erro ao guardar os dados. A importação foi anulada.",
        "user_integrity_error": "Ocorreu um erro ao guardar o utilizador.",
        "duplicate_csv_civil_id": (
            "A linha {line_number} do CSV contém um número de Cartão de Cidadão já registado. "
            "A importação foi anulada."
        ),
    }
    return messages.get(
        reason,
        "Ocorreu um erro ao concluir a operação.",
    ).format(**details)


@app.post("/internal/authenticate")
def authenticate():
    credentials = request.get_json(silent=True)
    if not isinstance(credentials, dict) or credentials.keys() != {"user_id", "password"}:
        return jsonify(error="invalid_request"), 400

    user_id = credentials["user_id"]
    password = credentials["password"]
    if (
        not isinstance(user_id, str)
        or not user_id.isascii()
        or not user_id.isdecimal()
        or not isinstance(password, str)
        or not password
    ):
        return jsonify(error="invalid_request"), 400

    try:
        account_id = validate_user_id(user_id)
    except ValueError:
        return jsonify(error="invalid_request"), 400

    with Session() as session:
        user = session.get(User, account_id)
        # Verify a hash for unknown accounts too, to reduce timing differences.
        stored_hash = user.password if user is not None else UNKNOWN_USER_PASSWORD_HASH
        try:
            password_matches = check_password_hash(stored_hash, password)
        except UnicodeEncodeError:
            return jsonify(error="invalid_request"), 400
        if user is None or not password_matches:
            return jsonify(error="invalid_credentials"), 401

        return jsonify(user_id=str(user.id), roles=sorted(role.name for role in user.roles))


def proxy_access_error():
    secret = app.config["USER_PROXY_SECRET"]
    if not secret:
        workspace = path.normcase(str(Path(__file__).resolve().parents[1]))
        workspace_id = sha256(workspace.encode()).hexdigest()[:24]
        secret_file = Path(gettempdir()) / f"adint-{workspace_id}" / "user-proxy.key"
        try:
            secret = secret_file.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            pass
    if not secret:
        return jsonify(error="lookup_unavailable"), 503
    authorization = request.headers.get("Authorization", "")
    if not compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
        return jsonify(error="forbidden"), 403


@app.get("/internal/courses")
def list_internal_courses():
    if error := proxy_access_error():
        return error

    with Session() as session:
        courses = session.execute(select(Course.id, Course.name).order_by(Course.name, Course.id)).all()
    return jsonify([{"course_id": str(course_id), "course_name": name} for course_id, name in courses])


@app.get("/internal/professors")
def list_internal_professors():
    if error := proxy_access_error():
        return error

    course_ids = request.args.getlist("course_id")
    if len(course_ids) != 1 or len(request.args) != 1:
        return jsonify(error="invalid_request"), 400
    try:
        course_id = validate_wire_id(course_ids[0])
    except ValueError:
        return jsonify(error="invalid_request"), 400

    with Session() as session:
        professors = session.execute(
            select(User.id, User.name).where(
                User.roles.any(Role.name == "Professor"),
                User.course_memberships.any(UserCourse.course_id == course_id),
            ).order_by(User.name, User.id)
        ).all()
    return jsonify([{"professor_id": str(professor_id), "name": name} for professor_id, name in professors])


@app.get("/internal/students")
def list_internal_students():
    if error := proxy_access_error():
        return error

    course_ids = request.args.getlist("course_id")
    if len(course_ids) != 1 or len(request.args) != 1:
        return jsonify(error="invalid_request"), 400
    try:
        course_id = validate_wire_id(course_ids[0])
    except ValueError:
        return jsonify(error="invalid_request"), 400

    with Session() as session:
        student_ids = session.scalars(
            select(User.id).where(
                User.roles.any(Role.name == "Student"),
                User.course_memberships.any(UserCourse.course_id == course_id),
            ).order_by(User.id)
        ).all()
    return jsonify([str(student_id) for student_id in student_ids])


@app.post("/internal/users/eligibility")
def check_user_eligibility():
    if error := proxy_access_error():
        return error

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.keys() != {"user_ids", "role", "course_id"}:
        return jsonify(error="invalid_request"), 400
    role = payload["role"]
    if role not in ("Student", "Professor") or not isinstance(payload["user_ids"], list):
        return jsonify(error="invalid_request"), 400
    try:
        course_id = validate_wire_id(payload["course_id"])
        user_ids = [validate_wire_id(value) for value in payload["user_ids"]]
    except ValueError:
        return jsonify(error="invalid_request"), 400
    if not user_ids:
        return jsonify([])

    status = case(
        (~User.roles.any(Role.name == role), "missing_role"),
        (~User.course_memberships.any(UserCourse.course_id == course_id), "missing_course"),
        else_="eligible",
    )
    query = select(User.id, status)
    unique_ids = list(dict.fromkeys(user_ids))
    batch_size = 900  # Leave room for the other parameters under SQLite's 999-variable limit.
    statuses = {}
    with Session() as session:
        # A read transaction gives all batches the same SQLite snapshot.
        session.connection().exec_driver_sql("BEGIN")
        for start in range(0, len(unique_ids), batch_size):
            batch = unique_ids[start:start + batch_size]
            statuses.update(session.execute(query.where(User.id.in_(batch))).all())

    return jsonify([
        {"user_id": str(user_id), "status": statuses.get(user_id, "unknown_user")}
        for user_id in user_ids
    ])


@app.post("/internal/students/resolve")
def resolve_student():
    if error := proxy_access_error():
        return error

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.keys() != {"civil_id_number"}:
        return jsonify(error="invalid_request"), 400
    civil_id = payload["civil_id_number"]
    if not isinstance(civil_id, str) or not re.fullmatch(CIVIL_ID_PATTERN, civil_id):
        return jsonify(error="invalid_request"), 400

    with Session() as session:
        student_id = session.scalar(
            select(StudentIdentity.student_id)
            .join(User, User.id == StudentIdentity.student_id)
            .where(
                StudentIdentity.civil_id_number == civil_id,
                User.roles.any(Role.name == "Student"),
            )
        )
    if student_id is None:
        return jsonify(error="student_not_found"), 404
    return jsonify(student_id=str(student_id))


# Web application routes
@app.route("/")
def index():
    return render_template(
        "index.html",
        total_users=get_total_users(),
        role_counts=get_role_counts(),
    )

# SU_1 - List users
@app.route("/list_users")
def list_users():
    users = get_all_users()
    return render_template("listUsers.html", users=users)


@app.route("/list_users/sucess")
def list_users_success():
    count = request.args.get("count", type=int)
    success = "Utilizador adicionado com sucesso."
    if count == 0:
        success = "A importação terminou sem novos utilizadores."
    elif count == 1:
        success = "1 utilizador importado com sucesso."
    elif count is not None and count > 1:
        success = f"{count} utilizadores importados com sucesso."

    return render_template("listUsers.html", users=get_all_users(), success=success)


# SU_2 - Add one user
@app.route("/users/add", methods=["GET", "POST"])
def add_user():
    error_message = None
    if request.method == "POST":
        try:
            with Session.begin() as session:
                if session.bind.dialect.name == "sqlite":
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                create_user(request.form, session)
        except ValueError as error:
            error_message = get_error_message(str(error))
        except IntegrityError:
            error_message = get_error_message("user_integrity_error")
        else:
            return redirect(url_for("list_users_success"))

    selected_roles = get_role_names(request.form)
    selected_courses = set()
    if {"Student", "Professor"}.intersection(selected_roles):
        selected_courses = parse_course_names(request.form.getlist("courses"))

    with Session() as session:
        catalog_names = set(session.scalars(select(Course.name)))

    return render_template(
        "addUser.html", roles=ROLES, selected_roles=selected_roles, error=error_message,
        course_options=sorted(catalog_names | selected_courses, key=lambda name: (name.casefold(), name)),
        selected_courses=selected_courses, civil_id_pattern=CIVIL_ID_PATTERN, civil_id_length=CIVIL_ID_LENGTH,
    )

# SU_3 - Bulk add users
@app.route("/users/bulk-add", methods=["GET", "POST"])
def bulk_add_users():
    error_message = None
    if request.method == "POST":
        try:
            count = import_users_from_csv(request.files.get("file"))
        except DuplicateCivilIdError as error:
            error_message = get_error_message(str(error), line_number=error.line_number)
        except ValueError as error:
            error_message = get_error_message(str(error))
        else:
            return redirect(url_for("list_users_success", count=count))

    return render_template("bulkAddUsers.html", error=error_message, civil_id_length=CIVIL_ID_LENGTH)


@app.errorhandler(HTTPException)
def http_error(error):
    response = error.get_response()
    messages = {
        404: "A página pedida não foi encontrada.",
        405: "Método de pedido não permitido.",
    }
    response.set_data(render_template(
        "layout.html", error=messages.get(error.code, "Ocorreu um erro ao processar o pedido."),
    ))
    return response


if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=5001,
        debug=True,
    )
