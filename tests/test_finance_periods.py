import unittest
from datetime import date
from decimal import Decimal

from ngs_hub.api.finance_periods import summarize


class FinancePeriodTest(unittest.TestCase):
    def test_order_invoice_cash_and_open_balances_are_independent(self):
        rows = summarize(date(2026, 2, 1), date(2026, 3, 31), "Month", [
            (date(2026, 1, 15), "outstanding_delta", 300),
            (date(2026, 2, 1), "orders_confirmed", 3000),
            (date(2026, 2, 4), "order_adjustments", -100),
            (date(2026, 2, 4), "shipping_change", 100),
            (date(2026, 2, 4), "discount_change", 200),
            (date(2026, 2, 10), "invoiced_net", 2900),
            (date(2026, 2, 10), "outstanding_delta", 2900),
            (date(2026, 2, 11), "outstanding_delta", -1000),
            (date(2026, 3, 1), "bank_net", 1900),
            (date(2026, 3, 1), "outstanding_delta", -1900),
        ])
        february, march = rows
        self.assertEqual(february["opening_unpaid"], Decimal("300.00"))
        self.assertEqual(february["closing_unpaid"], Decimal("2200.00"))
        self.assertEqual(february["orders_confirmed"], Decimal("3000.00"))
        self.assertEqual(february["order_adjustments"], Decimal("-100.00"))
        self.assertEqual(february["discount_change"], Decimal("200.00"))
        self.assertEqual(february["invoiced_net"], Decimal("2900.00"))
        self.assertEqual(march["bank_net"], Decimal("1900.00"))
        self.assertEqual(march["closing_unpaid"], Decimal("300.00"))

    def test_week_and_year_boundaries_are_inclusive(self):
        week = summarize(date(2026, 12, 30), date(2027, 1, 6), "Week", [])
        self.assertEqual(week[0]["to_date"], date(2027, 1, 3))
        self.assertEqual(week[1]["from_date"], date(2027, 1, 4))
        year = summarize(date(2026, 12, 30), date(2027, 1, 6), "Year", [])
        self.assertEqual(year[0]["to_date"], date(2026, 12, 31))
        self.assertEqual(year[1]["from_date"], date(2027, 1, 1))
        with self.assertRaises(ValueError):
            summarize(date(2027, 1, 1), date(2026, 12, 31), "Month", [])
