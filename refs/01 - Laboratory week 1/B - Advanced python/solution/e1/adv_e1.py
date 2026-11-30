
import matplotlib.pyplot as plt
import e1.aux_functions as aux

def get_input_text() -> str:
    text = input("Enter a string: ")
    return text

def plot_2_graphs(text: str):
    letters_dict = aux.count_letter(text)
    digits_dict = aux.count_digit(text)

    letters_dict = dict(sorted(letters_dict.items()))
    digits_dict = dict(sorted(digits_dict.items()))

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
    plot_2_graphs(text)

main()
