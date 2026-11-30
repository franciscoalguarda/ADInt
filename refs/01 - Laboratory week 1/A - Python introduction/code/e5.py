def read_file():
    chars_distinct = set()
    chars_all = []
    try:
        f = open('data.txt','r')
        text = f.read()
        f.close()
        for char in text:
            if char.isalnum():
                chars_distinct.add(char)
                chars_all.append(char)
    except OSError:
        print("Error reading the file")
    return chars_distinct, chars_all

def main():
    chars_distinct, chars_all = read_file()
    print("Distinct characters:", sorted(chars_distinct), sep="\n")
    print("All characters:", sorted(chars_all), chars_all, sep="\n")

main()
