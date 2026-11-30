import matplotlib.pyplot as plt



def count_letters(s):
    dict_letter = {}
    for c in s:
        if c.isalpha():
            try:
                dict_letter[c] += 1
            except:
                dict_letter[c] = 1
    return dict_letter

def count_digits(s):
    dict_letter = {}
    for c in s:
        if c.isdigit():
            try:
                dict_letter[c] += 1
            except:
                dict_letter[c] = 1
    return dict_letter

d_c = count_letters('aasdf111')
x_legends = d_c.keys()
y_data = d_c.values()
plt.bar(x_legends, y_data)
plt.show()
d_d = count_digits('aasdf111')
x_legends = d_d.keys()
y_data = d_d.values()
plt.bar(x_legends, y_data)
plt.show()
