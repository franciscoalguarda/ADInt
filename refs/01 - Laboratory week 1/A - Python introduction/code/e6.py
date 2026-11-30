# Implement a program that reads a text file and show at the 
# end of the execution the number of times each character appeared

def read_file():
    chars_dictionary = {}
    try:
        f = open('data.txt','r')
        text = f.read()
        f.close()
        for char in text:
            if char.isalnum():
                chars_dictionary[char] = chars_dictionary.get(char, 0) + 1
    except OSError:
        print("Error reading the file")
    return chars_dictionary

def main():
    chars_dictionary = read_file()
    print("Characters and their frequencies:")
    #print(sorted(chars_dictionary.items()))
    for char, count in sorted(chars_dictionary.items()):
        print(f"'{char}': {count}")

main()