import unittest

from shop.cart import Cart


class TestCart(unittest.TestCase):
    def test_subtotal(self):
        cart = Cart()
        cart.add("りんご", 300, qty=2)
        cart.add("パン", 400)
        self.assertEqual(cart.subtotal(), 1000)

    def test_total_with_discount(self):
        cart = Cart()
        cart.add("りんご", 300, qty=2)
        cart.add("パン", 400)
        self.assertEqual(cart.total(), 900)   # 1000円の 10% 引き


if __name__ == "__main__":
    unittest.main()
