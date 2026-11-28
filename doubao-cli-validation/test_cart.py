"""total_cents / apply_tax_cents 的单元测试。"""

import unittest

from cart import apply_tax_cents, total_cents


class TotalCentsTest(unittest.TestCase):
    def test_normal_sum(self):
        self.assertEqual(total_cents([1200, 350, 700]), 2250)

    def test_discount_floor_at_zero(self):
        self.assertEqual(total_cents([500], 900), 0)
        self.assertEqual(total_cents([500, 300], 200), 600)

    def test_empty_prices(self):
        self.assertEqual(total_cents([]), 0)
        self.assertEqual(total_cents([], 800), 0)


class ApplyTaxCentsTest(unittest.TestCase):
    def test_exact_half_cent_rounds_up(self):
        # 1 分 × 50% = 0.5 分，半分向上 → 1
        self.assertEqual(apply_tax_cents(1, 5000), 2)
        # 3 分 × 50% = 1.5 分 → 税额 2，合计 5
        self.assertEqual(apply_tax_cents(3, 5000), 5)
        # 5 分 × 10% = 0.5 分 → 1；正是银行家舍入会误判成 0 的点
        self.assertEqual(apply_tax_cents(5, 1000), 6)

    def test_below_half_cent_rounds_down(self):
        # 1 分 × 49.99% ≈ 0.4999 分 → 0
        self.assertEqual(apply_tax_cents(1, 4999), 1)
        # 3 分 × 49.99% ≈ 1.4997 分 → 1
        self.assertEqual(apply_tax_cents(3, 4999), 4)
        # 7 分 × 7.14%（714 基点）= 0.4998 分 → 0
        self.assertEqual(apply_tax_cents(7, 714), 7)

    def test_regular_tax_and_zero(self):
        self.assertEqual(apply_tax_cents(12345, 600), 12345 + 741)
        self.assertEqual(apply_tax_cents(1000, 0), 1000)
        self.assertEqual(apply_tax_cents(0, 1300), 0)


if __name__ == "__main__":
    unittest.main()
