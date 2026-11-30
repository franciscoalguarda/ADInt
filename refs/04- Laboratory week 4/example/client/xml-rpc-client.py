from xmlrpc import client

proxy = client.ServerProxy("http://localhost:5000/api")
try:
    ret_1 = proxy.hello() 
    print(ret_1)

    ret_2 = proxy.hello_times(2) 
    print(type(ret_2))
    print(ret_2)

    ret_2 = proxy.hello_times(3) 
    print(type(ret_2))
    print(ret_2)

except client.ProtocolError as err:
    print("A protocol error occurred")
    print("URL: %s" % err.url)
    print("HTTP/HTTPS headers: %s" % err.headers)
    print("Error code: %d" % err.errcode)
    print("Error message: %s" % err.errmsg)
except client.Fault as err:
    print("RPC error occurred")
    print("Error code: %d" % err.faultCode)
    print("Error message: %s" % err.faultString)
    pass