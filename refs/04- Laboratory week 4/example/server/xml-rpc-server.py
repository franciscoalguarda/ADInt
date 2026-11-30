from flask import Flask
from flask_xmlrpcre.xmlrpcre import *

app = Flask(__name__)

handler = XMLRPCHandler('api')
handler.connect(app, '/api')

@handler.register
def hello():
    print("Received an hello call")

@handler.register
def hello_times(n):
    i = 0
    while i< n:
        print("Hello!")
        i+=1
    if n%2 ==0:
        return n
    else:
        return str(n)
app.run()