from flask import Flask, render_template, request, send_from_directory
import os

app = Flask(__name__)
a = 0

@app.route("/")
def index():
    global a
    a = a+1
    l_a = [a]*a

    index_dict = {
        "index": a,
        "text": "Hello World"
    }

    return render_template("index.html", 
                           value=a, 
                           list = l_a,
                           index_dict = index_dict)   

if __name__ == "__main__":
    app.run(host='0.0.0.0', port=8000, debug=True)