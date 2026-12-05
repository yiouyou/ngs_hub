import unittest
from datetime import date, timedelta
from decimal import Decimal

from ngs_hub.api.finance_reminder_rules import low_balance_trigger, needs_past_due_followup


class FinanceReminderRulesTest(unittest.TestCase):
    def test_only_after_day_45_and_only_with_unpaid_balance(self):
        delivered = date(2026, 1, 12)
        self.assertFalse(needs_past_due_followup(delivered + timedelta(days=45), delivered, Decimal("10")))
        self.assertTrue(needs_past_due_followup(delivered + timedelta(days=46), delivered, Decimal("10")))
        self.assertFalse(needs_past_due_followup(delivered + timedelta(days=46), delivered, Decimal("0")))
        self.assertFalse(needs_past_due_followup(delivered + timedelta(days=100), None, Decimal("10")))

    def test_low_balance_uses_stricter_configured_or_next_order_threshold(self):
        self.assertTrue(low_balance_trigger(110, 100, 120))
        self.assertTrue(low_balance_trigger(80, 100, 75))
        self.assertFalse(low_balance_trigger(120, 100, 120))
