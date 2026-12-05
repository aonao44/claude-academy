"""買い物かご。"""
from shop.config import DISCOUNT_RATE, CURRENCY


class Cart:
    def __init__(self):
        self.items = []

    def add(self, name, price, qty=1):
        self.items.append({"name": name, "price": price, "qty": qty})

    def subtotal(self):
        return sum(item["price"] * item["qty"] for item in self.items)

    def apply_discount(self, amount):
        return amount * (1 - DISCOUNT_RATE)

    def total(self):
        discounted = self.apply_discount(self.subtotal())
        return round(self.apply_discount(discounted))

    def receipt(self):
        return f"合計 {self.total():,}{CURRENCY}"
