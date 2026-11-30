from socket import NI_NAMEREQD
from flask import Flask, render_template, request, send_from_directory, redirect, jsonify, url_for
import os
import json
import sys
from os.path import exists

import requests
from flask_login import LoginManager, UserMixin, current_user, login_required, login_user, logout_user
from flask_sqlalchemy import SQLAlchemy
from oauthlib.oauth2 import WebApplicationClient
from sqlalchemy_utils import database_exists

import datetime


FILE_DIR = './files/'
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(24)

# Sqlalchemy configuration
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///database.sqlite"
db = SQLAlchemy()


class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(256), unique=True)
    name = db.Column(db.String(256), unique=True)
    email = db.Column(db.String(256), unique=True)

# User session management setup
login_manager = LoginManager()
login_manager.init_app(app)

# OAuth 2 client setup
FENIX_CLIENT_ID = 1695915081466367
FENIX_CLIENT_SECRET = "KkQSYwfjc0gtv82lwMDGd98CpZdZE/kmpBBN1y3ZPfUWL2iqsh3tL5bcbZgjAL5imJjTSiIgDDlvyNU1I1e4Cw=="
client = WebApplicationClient(FENIX_CLIENT_ID)


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


@app.route("/login")
def login():
    authorization_endpoint = "https://fenix.tecnico.ulisboa.pt/oauth/userdialog"
    request_uri = client.prepare_request_uri(
        authorization_endpoint,
        redirect_uri=request.base_url + "/callback",
        scope=["openid", "email", "profile"],
    )
    return redirect(request_uri)


@app.route("/login/callback")
def callback():
    code = request.args.get("code")

    token_endpoint = "https://fenix.tecnico.ulisboa.pt/oauth/access_token"
    token_url, headers, body = client.prepare_token_request(
        token_endpoint,
        authorization_response=request.url,
        redirect_url=request.base_url,
        code=code
    )
    token_response = requests.post(
        token_url,
        headers=headers,
        data=body,
        auth=(FENIX_CLIENT_ID, FENIX_CLIENT_SECRET),
    )
    client.parse_request_body_response(json.dumps(token_response.json()))

    userinfo_endpoint = "https://fenix.tecnico.ulisboa.pt/api/fenix/v1/person"
    uri, headers, body = client.add_token(userinfo_endpoint)
    userinfo_response = requests.get(uri, headers=headers, data=body)
    
    info = userinfo_response.json()
    # print("HTTP /person:", userinfo_response.status_code)
    # print("Campos recebidos:", list(info.keys()))
    # print("Erro:", info.get("error"))
    # print("Descrição:", info.get("error_description"))

    if info.get("email"):
        username = info["username"]
        email = info["email"]
        name = info["name"]
        user = User(username = username,email = email,name=name)

        try:
            db.session.add(user)
            db.session.commit()
            # Log in the new local user account
            login_user(user)
        except:
            db.session.rollback()
            user = db.session.query(User).filter(User.username == username).first()
            login_user(user)
        return redirect(url_for("index"))
    else:
        return "User email not available.", 400


@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("index"))


@app.route("/userInfo")
@login_required
def user_info():
    # Obter dados pessoais
    userinfo_endpoint = "https://fenix.tecnico.ulisboa.pt/api/fenix/v1/person"
    uri, headers, body = client.add_token(userinfo_endpoint)
    response = requests.get(uri, headers=headers, data=body)
    response.raise_for_status()
    person = response.json()

    # Obter unidades curriculares
    courses_endpoint = "https://fenix.tecnico.ulisboa.pt/api/fenix/v1/person/courses"
    uri, headers, body = client.add_token(courses_endpoint)
    response = requests.get(uri, headers=headers, data=body)
    response.raise_for_status()
    courses = response.json()

    return render_template(
        "userInfo.html", person=person,
        courses=courses.get("enrolments", []),
    )


#Declaration of data
class File(db.Model):
    __tablename__ = 'fileTable'
    id = db.Column(db.Integer, primary_key=True)
    fileName = db.Column(db.String)

class FileDownload(db.Model):
    __tablename__ = 'fileDownloadTable'
    id = db.Column(db.Integer, primary_key=True)
    file = db.Column(db.ForeignKey("fileTable.id"))
    date = db.Column(db.DateTime) # A type for datetime.date() objects.
    def __repr__(self):
        return "FileDownload(id=%d filename='%s', date='%s')" % (
                                self.id, self.fileName, str(self.date))
    def to_dict(self):
        return {"id":str(self.id), "date": str(self.date.strftime("%m/%d/%Y, %H:%M:%S")) }



     
@app.route("/")
def index():
    return render_template("index.html", message="Dynamic content!")   


#upload files
@app.route("/newTextFile", methods=['GET', 'POST'])
def newFileForm():
    if request.method == 'GET':
        return render_template("newTextFile.html") 
    else:
        f_name = request.form['fileName']
        f_content = request.form['fileContent']
        text_file = open(FILE_DIR + f_name, "w")
        text_file.write(f_content)
        text_file.close()
        f = File(fileName = f_name)
        db.session.add(f)
        db.session.commit()
        return redirect('/listFiles')

@app.route("/uploadFile", methods=['GET', 'POST'])
def uploadFileForm():
    if request.method == 'GET':
        return render_template("uploadFile.html") 
    else:
        print(request.form)
        file= request.files['fileName']
        file.save(FILE_DIR + file.filename)
        f = File(fileName = file.filename)
        db.session.add(f)
        db.session.commit()
        return redirect('/listFiles')




@app.route("/listFiles")
def listFiles():
    l = db.session.query(File).all()
    file_info = []
    for f in l:
        n_downloads = db.session.query(FileDownload).filter(FileDownload.file == f.id).count()
        file_info.append({"name": f.fileName, "n_downloads": n_downloads, "id": f.id})
    print(file_info)
    return render_template("listFiles.html", files=file_info) 


@app.route('/getFile/<int:fileid>', methods=['GET', 'POST'])
def getFile(fileid):
    #TODO 3
    # file verification
    f = db.session.query(File).filter(File.id==fileid).first()
    if f != None:
        print(f.fileName)
        down = FileDownload(file = fileid, date = datetime.datetime.now())
        db.session.add(down)
        db.session.commit()
        return send_from_directory(directory=FILE_DIR, path=f.fileName)
    else:
        return redirect('/noFile/'+fileid)


@app.route('/getFileDownloads/<int:fileid>', methods=['GET'])
def getFileDownloads(fileid):

    f = db.session.query(File).filter(File.id==fileid).first()
    if f != None:
        downloads = db.session.query(FileDownload).filter(FileDownload.file == fileid).all()
        downloads_dict = []
        for down in downloads:
            d =down.to_dict()
            print(d)
            downloads_dict.append(d)
        return render_template("filesDownloads.html", id=fileid, filename=f.fileName,downloads=downloads_dict) 
    else:
        return redirect('/noFile/'+fileid)

@app.route('/noFile/<int:fileid>', methods=['GET'])
def errorFile(filename):
    return render_template("noFilePage.html", filename=filename) 



#####################
# JSON
@app.route('/json/getFileDownloadsJSON/<int:fileid>', methods=['GET'])
def getFileDownloadsJSON(fileid):
    downloads = db.session.query(FileDownload).filter(FileDownload.file == fileid).all()
    downloads_dict = []
    for down in downloads:
        d =down.to_dict()
        print(d)
        downloads_dict.append(d)
    print(downloads_dict)
    return jsonify(downloads_dict)

@app.route("/json/listFiles")
def jsonFiles():
    l = db.session.query(File).all()
    file_info = []
    for f in l:
        n_downloads = db.session.query(FileDownload).filter(FileDownload.file == f.id).count()
        file_info.append({"name": f.fileName, "n_downloads": n_downloads, "id": f.id})
    print(file_info)
    return file_info




db.init_app(app)


if __name__ == "__main__":
    if "--setup" in sys.argv:
        with app.app_context():
            db.create_all()
            db.session.commit()
            print("Database tables created")
    else:
        app.run(debug=True, ssl_context="adhoc")
