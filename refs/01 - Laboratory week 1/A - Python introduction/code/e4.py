import numpy
import statistics

def read_numbers():
    numbers = []
    try:
        f = open('data.txt','r')
        v1 = f.readlines()
        f.close()
        for s in v1:
            if s.strip().isnumeric(): #Retirar para versão 1
                print(s)
                numbers.append(float(s))

        count = len(numbers)
        average = sum(numbers)/count
        deviation = (sum((x - average) ** 2 for x in numbers) / count) ** 0.5 #https://en.wikipedia.org/wiki/Standard_deviation
        dev_numpy = numpy.std(numbers)                                        #https://www.w3schools.com/Python/python_ml_standard_deviation.asp
        dev_statistics = statistics.pstdev(numbers)                            #https://www.w3schools.com/python/ref_stat_pstdev.asp
        return average, deviation, dev_numpy, dev_statistics
    except OSError:
        print("Error reading the file")

def main():
    average, deviation, dev_numpy, dev_statistics = read_numbers()
    print(average)
    print(deviation)
    print(dev_numpy)
    print(dev_statistics)

main()

