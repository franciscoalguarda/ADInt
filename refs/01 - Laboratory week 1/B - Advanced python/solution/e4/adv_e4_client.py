
from socket import *
import matplotlib.pyplot as plt
import json

HOST = "127.0.0.1"
PORT = 5000

def get_input_text() -> str:
    return input("Enter a string: ")

def plot_2_graphs(data: dict):
    letters_dict = data["Letters"]
    digits_dict = data["Digits"]

    letters = list(letters_dict.keys())
    letter_counts = list(letters_dict.values())

    digits = list(digits_dict.keys())
    digit_counts = list(digits_dict.values())

    fig, axs = plt.subplots(1, 2, figsize=(16, 8))

    axs[0].bar(letters, letter_counts)
    axs[0].set_xlabel("Letters")
    axs[0].set_ylabel("Count")
    axs[0].set_title("Letter Count")

    axs[1].bar(digits, digit_counts)
    axs[1].set_xlabel("Digits")
    axs[1].set_ylabel("Count")
    axs[1].set_title("Digit Count")

    plt.tight_layout()
    plt.show()

def main():
    text = get_input_text()

    client_socket = socket(AF_INET, SOCK_STREAM)

    client_socket.connect((HOST, PORT))

    client_socket.sendall(text.encode("utf-8"))

    response = client_socket.recv(1024).decode("utf-8")
    response = json.loads(response)
    
    print(f"Letters: {response['Letters']}")
    print(f"Digits: {response['Digits']}")

    plot_2_graphs(response)

    client_socket.close()

if __name__ == "__main__":
    main()
