"""购物车合计工具：以「分」为单位做加总与折扣扣减。"""


def total_cents(prices, discount_cents=0):
    """返回商品总价（分）扣减折扣（分）后的应付金额，最低为 0。

    prices: 一组非负整数分，例如 [1200, 350]。
    discount_cents: 非负整数分折扣，默认 0。
    """
    subtotal = 0
    for price in prices:
        if not isinstance(price, int) or isinstance(price, bool):
            raise TypeError("prices 只能包含整数分值")
        if price < 0:
            raise ValueError("prices 不能包含负数")
        subtotal += price

    if not isinstance(discount_cents, int) or isinstance(discount_cents, bool):
        raise TypeError("discount_cents 必须是整数分值")
    if discount_cents < 0:
        raise ValueError("discount_cents 不能为负数")

    return max(subtotal - discount_cents, 0)


def apply_tax_cents(total, basis_points):
    """给非负整数分的金额加税，返回含税金额（分）。

    total: 非负整数分。
    basis_points: 税率，单位基点（1 基点 = 0.01%，10000 基点 = 100%）。
    税额按最近的分四舍五入，恰好半分时向上取整。
    """
    if not isinstance(total, int) or isinstance(total, bool):
        raise TypeError("total 必须是整数分值")
    if total < 0:
        raise ValueError("total 不能为负数")
    if not isinstance(basis_points, int) or isinstance(basis_points, bool):
        raise TypeError("basis_points 必须是整数")
    if basis_points < 0:
        raise ValueError("basis_points 不能为负数")

    # 全整数运算：total * 基点 / 10000 分，乘以 100 分之单位为分子，
    # 分子跨过半分即进位，等价于「四舍五入、半分向上」，也躲开了浮点误差。
    tax = (total * basis_points + 5000) // 10000
    return total + tax
