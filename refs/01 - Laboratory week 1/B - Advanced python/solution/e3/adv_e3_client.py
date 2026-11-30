# from socket import *

# s =socket(AF_INET,SOCK_STREAM)
# s_host = '127.0.0.1'
# s_port = 12350
# s.connect((s_host, s_port))
# l = s.recv(1024)
# print (l)
# c.send(b'Ola')
# s.close

from socket import *

HOST = "127.0.0.1"
PORT = 5000

def get_input_text() -> str:
    return input("Enter a string: ")

def main():
    text = get_input_text()

    client_socket = socket(AF_INET, SOCK_STREAM)

    client_socket.connect((HOST, PORT))

    client_socket.sendall(text.encode("utf-8"))

    response = client_socket.recv(1024).decode("utf-8")
    print(response)

    client_socket.close()

if __name__ == "__main__":
    main()
