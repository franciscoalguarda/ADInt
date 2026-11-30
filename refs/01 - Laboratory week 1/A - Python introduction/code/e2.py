def ask_20_numbers(): #Lista de 20 números
	numbers = []
	for i in range(20):
		num = float(input("Enter the " + str(i+1) + "° number: "))
		numbers.append(num)
		#print(numbers)
	return numbers

def average_20_numbers(): #Media de 20 números
	sum = 0
	for i in range(20):
		num = float(input("Enter the " + str(i+1) + "° number: ")) 
		sum += num
		#print(numbers)
	average = sum/20
	return average

def main ():
	#numbers = ask_20_numbers()
	#sum = 0
	#for num in numbers:
		#sum += num
	#average = sum/20
	average = average_20_numbers()
	print(average)
	
main()