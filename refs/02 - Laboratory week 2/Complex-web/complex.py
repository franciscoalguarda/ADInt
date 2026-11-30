from flask import Flask, render_template, request, send_from_directory, redirect, url_for, jsonify
import os

app = Flask(__name__)
     
@app.route("/")
def index():
    return render_template("index.html", message="Dynamic content!")   

@app.route("/listFiles")
def listFiles():
    # TODO 1
    #get dir listing
    files = os.listdir("files")
    return render_template("listFiles.html", files=files)

@app.route('/getFile/<path:filename>')
def getFile(filename):
    # TODO 3
    # file verification
    filepath = os.path.join("files", filename)

    if not os.path.isfile(filepath):
        return redirect(url_for("fileNotFound", filename=filename))

    # TODO 5
    # send file
    return send_from_directory("files", filename)

# TODO 4
# redirected page
@app.route("/fileNotFound/<path:filename>")
def fileNotFound(filename):
    return render_template("fileNotFound.html", filename=filename)

@app.route("/newFile", methods=['GET', 'POST'])
@app.route("/createFile", methods=['GET', 'POST'])
def newFileForm():
    # TODO 6
    # createFile

    if request.method == "POST":
        fileName = request.form["fileName"]
        fileContent = request.form["fileContent"]

        file = open("files/" + fileName, "w")
        file.write(fileContent)
        file.close()

        return redirect("/listFiles")

    return render_template("newFile.html")


# TODO 7
# upload files
@app.route("/upload", methods=['GET', 'POST'])
def uploadFile():
    if request.method == "POST":
        uploaded_file = request.files.get("file")

        if uploaded_file is not None and uploaded_file.filename:
            filename = uploaded_file.filename
            uploaded_file.save(os.path.join("files", filename))

        return redirect(url_for("listFiles"))

    return render_template("upload.html")


# TODO 8
# /files_json
@app.route("/files_json")
def files_json():
    files = os.listdir("files")
    return jsonify(files)


if __name__ == "__main__":
    app.run(host='0.0.0.0', port=8000, debug=True)