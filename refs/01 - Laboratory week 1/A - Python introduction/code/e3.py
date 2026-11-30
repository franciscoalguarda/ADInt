def read_numbers():
    sum = 0
    count = 0
    try:
        f = open('data.txt','r')
        v1 = f.readlines()
        f.close()
        for s in v1:
            if s.strip().isnumeric(): #Retirar para versão 1
                print(s)
                sum += float(s)
                count += 1
        return sum/count
    except OSError:
        print("Error reading the file")

def main():
    average = read_numbers()
    print(average)

main()