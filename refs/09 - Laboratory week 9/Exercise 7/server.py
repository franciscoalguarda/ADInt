from os import path

from flask import Flask, abort, request
from Video_DB import DATABASE_FILE, db, getVideoDICT, listVideosDICT, newVideo, newVideoView

app = Flask(__name__)
app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{path.abspath(DATABASE_FILE)}"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
db.init_app(app)

with app.app_context():
    db.create_all()

@app.route("/API/videos/", methods=['GET'])
def returnsVideosJSON():
    return {"videos": listVideosDICT()}


@app.route("/API/videos/<int:id>/")
def returnSingleVideoJSON(id):
    try:
        v = getVideoDICT(id)
        return v
    except:
        abort(404)


@app.route("/API/videos/", methods=['POST'])
def createNewVideo():
    j = request.get_json()
    print (type(j))
    ret = False
    try:
        print(j["description"])
        ret = newVideo(j["description"], j['url'])
    except:
        abort(400)
        #the arguments were incorrect
    if ret:
        return {"id": ret}
    else:
        abort(409)
    #if there is an erro return ERROR 409


@app.route("/API/videos/<int:id>/views", methods=['PUT', 'PATCH'])
def newView(id):
    try:
        return {"id":id, "views": newVideoView(id)}
    except:
        abort(404)
    



@app.route("/")
def index():
    return app.send_static_file('index.html')
    
if __name__ == "__main__":
   app.run(host='0.0.0.0', port=8000, debug=True)