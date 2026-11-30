try:
    global f
    f= open("file.txt", "w")
    f.write("ola")
    f.close()
    1/0
except Exception as e:
    print (e)
