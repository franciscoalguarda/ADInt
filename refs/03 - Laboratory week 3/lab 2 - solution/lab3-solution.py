from flask import Flask, render_template, request, send_from_directory, redirect, jsonify
import os
from os.path import exists

FILE_DIR = './files/'
app = Flask(__name__)
     
@app.route("/")
def index():
    return render_template("index.html", message="Dynamic content!")   

@app.route("/listFiles")
def listFiles():
    # TODO 1
    #get dir listing
    l = os.listdir(FILE_DIR)
    return render_template("listFiles.html", files=l) 

@app.route('/getFile/<path:filename>', methods=['GET', 'POST'])
def getFile(filename):
    #TODO 3
    # file verification
    if (exists(FILE_DIR+filename)): 
        print('Y '+filename)
        #TODO 5  
        return send_from_directory(directory=FILE_DIR, path=filename)
    else:
        return redirect('/noFile/'+filename)

#TODO 4
@app.route('/noFile/<path:filename>', methods=['GET'])
def errorFile(filename):
    return render_template("noFilePage.html", filename=filename) 


# TODO 6
#/files
@app.route("/files")
def jsonFiles():
    l = os.listdir(FILE_DIR)
    return jsonify(l)
#TODO 6



#TODO 7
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
        return redirect('/listFiles')
        return 'C'


#TODO 8
#upload files
@app.route("/uploadFile", methods=['GET', 'POST'])
def uploadFileForm():
    if request.method == 'GET':
        return render_template("uploadFile.html") 
    else:
        print(request.form)
        file= request.files['fileName']
        file.save(FILE_DIR + file.filename)
        return redirect('/listFiles')


if __name__ == "__main__":
    app.run(host='0.0.0.0', port=8000, debug=True)