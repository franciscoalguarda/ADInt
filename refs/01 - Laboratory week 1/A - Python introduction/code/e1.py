def average(num1, num2):
    try:
        if not isinstance(num1, (int, float)) or not isinstance(num2, (int, float)):
            raise ValueError("Both inputs must be numbers.")
        return (num1 + num2) / 2
    except ValueError as e:
        print(e)
        return None
    
    

def input_numbers():
    check = True

    while check:
        try:
            num1 = float(input("Enter first number: "))
            num2 = float(input("Enter second number: "))
            check = False
        except ValueError:
            print("Invalid input. Please enter valid numbers.")
    return num1, num2

def main():
    num1, num2 = input_numbers()
    result = average(num1, num2)
    if result is not None:
        print("Average:", result)

main()