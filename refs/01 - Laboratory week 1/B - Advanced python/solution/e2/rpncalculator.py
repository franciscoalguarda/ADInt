
class rpncalculator:

    def __init__(self):
        self.stack = []

    def pushValue(self, value):
        self.stack.append(value)

    def popValue(self):
        return self.stack.pop()

    def add(self):
        b = self.popValue()
        a = self.popValue()
        self.pushValue(a + b)

    def sub(self):
        b = self.popValue()
        a = self.popValue()
        self.pushValue(a - b)