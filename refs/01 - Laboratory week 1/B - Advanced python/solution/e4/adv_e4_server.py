
from socket import *
import json
import aux_functions as aux

HOST = "127.0.0.1"
PORT = 5000

def main():
    server_socket = socket(AF_INET, SOCK_STREAM)

    server_socket.bind((HOST, PORT))
    server_socket.listen(5)

    print("Server waiting for connection...")

    client_socket, client_address = server_socket.accept()

    print(f"Connected by {client_address}")

    text = client_socket.recv(1024).decode("utf-8")

    letters = aux.count_letter(text)
    digits = aux.count_digit(text)

    letters = dict(sorted(letters.items()))
    digits = dict(sorted(digits.items()))

    response = {
        "Letters": letters, 
        "Digits": digits
    }

    client_socket.sendall(json.dumps(response).encode("utf-8"))

    client_socket.close()
    server_socket.close()

if __name__ == "__main__":
    main()
