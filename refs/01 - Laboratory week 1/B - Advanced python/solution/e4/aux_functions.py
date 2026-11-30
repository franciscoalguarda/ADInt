
def count_letter(text: str) -> dict[str, int]:
    letters_dict = {}
    for letter in text:
        if letter.isalpha():
            letter = letter.lower()
            letters_dict[letter] = letters_dict.get(letter, 0) + 1

    return letters_dict


def count_digit(text: str) -> dict[str, int]:
    digits_dict = {}
    for digit in text:
        if digit.isdigit():
            digits_dict[digit] = digits_dict.get(digit, 0) + 1

    return digits_dict
    