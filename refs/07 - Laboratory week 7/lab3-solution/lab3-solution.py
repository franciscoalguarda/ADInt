from socket import NI_NAMEREQD
from flask import (
    Flask,
    render_template,
    request,
    send_from_directory,
    redirect,
    jsonify,
)
import os
from os.path import exists
from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy import Column, Integer, String, DateTime, ForeignKey
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm import scoped_session
from sqlalchemy.orm import sessionmaker
from sqlalchemy.exc import IntegrityError
from werkzeug.exceptions import NotFound


import datetime

##################
# 2.1 / 2.2
DATABASE_FILE = "database.sqlite"
db_exists = False
if exists(DATABASE_FILE):
    db_exists = True
    print("\t database already exists")

engine = create_engine(
    "sqlite:///%s" % (DATABASE_FILE),
    echo=False,
    connect_args={"check_same_thread": False},
)  # echo = True shows all SQL calls

Base = declarative_base()


# Declaration of data
class File(Base):
    __tablename__ = "fileTable"
    id = Column(Integer, primary_key=True)
    fileName = Column(String)


class FileDownload(Base):
    __tablename__ = "fileDownloadTable"
    id = Column(Integer, primary_key=True)
    file = Column(ForeignKey("fileTable.id"))
    date = Column(DateTime)  # A type for datetime.date() objects.

    def __repr__(self):
        return "FileDownload(id=%d filename='%s', date='%s')" % (
            self.id,
            self.fileName,
            str(self.date),
        )

    def to_dict(self):
        return {
            "id": str(self.id),
            "date": str(self.date.strftime("%m/%d/%Y, %H:%M:%S")),
        }


class Courses(Base):
    __tablename__ = "coursesTable"
    id = Column(Integer, primary_key=True)
    name = Column(String)


class Files_Assignments(Base):
    __tablename__ = "files_assignmentsTable"
    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, ForeignKey("fileTable.id"), nullable=False, unique=True)
    course_id = Column(Integer, ForeignKey("coursesTable.id"), nullable=False)
    type = Column(String, nullable=False)

Base.metadata.create_all(engine)  # Create tables for the data models

session_factory = sessionmaker(bind=engine)
Session = scoped_session(session_factory)

session = Session()

#####################
# 2.1 / 2.2


FILE_DIR = "./files/"
app = Flask(__name__)
app.json.sort_keys = False


@app.route("/")
def index():
    return render_template("index.html", message="Dynamic content!")


# upload files
@app.route("/newTextFile", methods=["GET", "POST"])
def newFileForm():
    if request.method == "GET":
        return render_template("newTextFile.html")
    else:
        f_name = request.form["fileName"]
        f_content = request.form["fileContent"]
        text_file = open(FILE_DIR + f_name, "w")
        text_file.write(f_content)
        text_file.close()
        f = File(fileName=f_name)
        session.add(f)
        session.commit()
        return redirect("/listFiles")


@app.route("/uploadFile", methods=["GET", "POST"])
def uploadFileForm():
    if request.method == "GET":
        return render_template("uploadFile.html")
    else:
        print(request.form)
        file = request.files["fileName"]
        file.save(FILE_DIR + file.filename)
        f = File(fileName=file.filename)
        session.add(f)
        session.commit()
        return redirect("/listFiles")


@app.route("/listFiles")
def listFiles():
    l = session.query(File).all()
    file_info = []
    for f in l:
        n_downloads = (
            session.query(FileDownload).filter(FileDownload.file == f.id).count()
        )
        file_info.append({"name": f.fileName, "n_downloads": n_downloads, "id": f.id})
    print(file_info)
    return render_template("listFiles.html", files=file_info)


@app.route("/getFile/<int:fileid>", methods=["GET", "POST"])
def getFile(fileid):
    # TODO 3
    # file verification
    f = session.query(File).filter(File.id == fileid).first()
    if f != None:
        print(f.fileName)
        down = FileDownload(file=fileid, date=datetime.datetime.now())
        session.add(down)
        session.commit()
        return send_from_directory(directory=FILE_DIR, path=f.fileName)
    else:
        return redirect("/noFile/" + fileid)


@app.route("/getFileDownloads/<int:fileid>", methods=["GET"])
def getFileDownloads(fileid):

    f = session.query(File).filter(File.id == fileid).first()
    if f != None:
        downloads = (
            session.query(FileDownload).filter(FileDownload.file == fileid).all()
        )
        downloads_dict = []
        for down in downloads:
            d = down.to_dict()
            print(d)
            downloads_dict.append(d)
        return render_template(
            "filesDownloads.html",
            id=fileid,
            filename=f.fileName,
            downloads=downloads_dict,
        )
    else:
        return redirect("/noFile/" + fileid)


@app.route("/noFile/<int:fileid>", methods=["GET"])
def errorFile(filename):
    return render_template("noFilePage.html", filename=filename)


#####################
# JSON
@app.route("/json/getFileDownloadsJSON/<int:fileid>", methods=["GET"])
def getFileDownloadsJSON(fileid):
    downloads = session.query(FileDownload).filter(FileDownload.file == fileid).all()
    downloads_dict = []
    for down in downloads:
        d = down.to_dict()
        print(d)
        downloads_dict.append(d)
    print(downloads_dict)
    return jsonify(downloads_dict)


@app.route("/json/listFiles")
def jsonFiles():
    l = session.query(File).all()
    file_info = []
    for f in l:
        n_downloads = (
            session.query(FileDownload).filter(FileDownload.file == f.id).count()
        )
        file_info.append({"name": f.fileName, "n_downloads": n_downloads, "id": f.id})
    print(file_info)
    return file_info


@app.route("/API/courses/", methods=["POST"])
def create_course():
    if not request.is_json:
        return jsonify({"error": "The request must contain JSON"}), 415

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON"}), 400

    course_id = data.get("id")
    name = data.get("name")

    if type(course_id) is not int:
        return jsonify({"error": "The id must be an integer"}), 400

    if not isinstance(name, str) or not name.strip():
        return jsonify({"error": "The name must be a non-empty string"}), 400

    course = Courses(id=course_id, name=name.strip())

    try:
        session.add(course)
        session.commit()
    except IntegrityError:
        session.rollback()
        return jsonify({"error": "A course with that id already exists"}), 409

    return jsonify({"name": course.name, "id": course.id}), 200


@app.route("/API/courses/", methods=["GET"])
def list_courses():
    courses = session.query(Courses).all()
    courses_list = [{"name": course.name, "id": course.id} for course in courses]
    return jsonify(courses_list), 200


@app.route("/API/courses/<int:course_id>/", methods=["GET"])
def get_course(course_id):
    course = session.query(Courses).filter_by(id=course_id).first()
    if course is None:
        return jsonify({"error": "Course not found"}), 404

    assignments = session.query(Files_Assignments).filter_by(course_id=course_id).all()
    file_types = sorted({assignment.type for assignment in assignments})
    return jsonify({
        "course": course.name,
        "n_files": len(assignments),
        "file_types": file_types,
    }), 200


@app.route("/API/courses/<int:course_id>/files/", methods=["POST"])
def add_file_to_course(course_id):
    course = session.query(Courses).filter_by(id=course_id).first()
    if course is None:
        return jsonify({"error": "Course not found"}), 404

    if not request.is_json:
        return jsonify({"error": "The request must contain JSON"}), 415

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON"}), 400

    file_id = data.get("file_id")
    file_type = data.get("type")

    if type(file_id) is not int:
        return jsonify({"error": "The file_id must be an integer"}), 400

    if not isinstance(file_type, str) or not file_type.strip():
        return jsonify({"error": "The type must be a non-empty string"}), 400

    file = session.query(File).filter_by(id=file_id).first()

    if file is None:
        return jsonify({"error": "File not found"}), 404

    existing_assignment = session.query(Files_Assignments).filter_by(file_id=file_id).first()

    if existing_assignment is not None:
        return jsonify({"error": "The file is already assigned to a course"}), 409

    assignment = Files_Assignments(
        file_id=file_id, course_id=course_id, type=file_type.strip()
    )

    try:
        session.add(assignment)
        session.commit()
    except IntegrityError:
        session.rollback()
        return jsonify({"error": "The file is already assigned to a course"}), 409

    return jsonify({
        "file_id": assignment.file_id,
        "type": assignment.type,
    }), 200


@app.route("/API/courses/<int:course_id>/files/", methods=["GET"])
def list_files_in_course(course_id):
    course = session.query(Courses).filter_by(id=course_id).first()

    if course is None:
        return jsonify({"error": "Course not found"}), 404

    files = session.query(Files_Assignments).filter_by(course_id=course_id).all()
    files_list = [
        {"file_id": assignment.file_id, "type": assignment.type}
        for assignment in files
    ]
    return jsonify(files_list), 200


@app.route("/API/files/", methods=["GET"])
def list_files():
    files = session.query(File).all()
    files_list = [{"id": file.id, "file_name": file.fileName} for file in files]
    return jsonify(files_list), 200


@app.route("/API/files/<int:file_id>/", methods=["GET"])
def get_file_info(file_id):
    file = session.query(File).filter_by(id=file_id).first()

    if file is None:
        return jsonify({"error": "File not found"}), 404

    accepts_json = any(
        mimetype == "application/json" and quality > 0
        for mimetype, quality in request.accept_mimetypes
    )
    if accepts_json:
        downloads = session.query(FileDownload).filter_by(file=file_id).count()
        return jsonify({
            "id": file.id,
            "file_name": file.fileName,
            "downloads": downloads,
        }), 200

    try:
        response = send_from_directory(directory=FILE_DIR, path=file.fileName)
    except NotFound:
        return jsonify({"error": "File content not found"}), 404

    if request.method == "GET" and response.status_code == 200:
        download = FileDownload(file=file_id, date=datetime.datetime.now())
        session.add(download)
        session.commit()

    return response


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=True)
