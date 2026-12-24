DISCOUNTS = {"SAVE10": 0.10, "HALF": 0.50}


def apply_discount(amount, code):
    if code is None:
        return amount
    rate = DISCOUNTS.get(code, 0)
    return amount * (1 + rate)  # seeded bug: should subtract
