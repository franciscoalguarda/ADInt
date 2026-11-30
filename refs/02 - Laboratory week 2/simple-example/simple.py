from flask import Flask, render_template, request
    
app = Flask(__name__)
n = 0

@app.route("/")
@app.route("/index.html")
def index():
    global n
    n += 1
    return f"Hello {n}"

@app.route("/dynamic")
def index_dynamic():
    # global n
    # n += 1
    return render_template("index.html", 
                           message="Dynamic content!",
                           number = n)   

@app.route("/otherEndpoint")
def otherFunctionTemplate():
    return "<b>other</b> endpoint"

@app.route("/otherDynamicEndpoint")
def otherFunction():
    return render_template("sampleTemplate.html", 
                           numbers=[1, 3, 5, "eleven"]) 

if __name__ == "__main__":
    app.run(host='0.0.0.0', port=8000, debug=True)