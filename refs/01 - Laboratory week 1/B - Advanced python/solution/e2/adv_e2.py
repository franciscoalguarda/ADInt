
import rpncalculator as rpn_calc

c = rpn_calc.rpncalculator()
c.pushValue(12)
c.pushValue(2)
c.add()
print(c.popValue())