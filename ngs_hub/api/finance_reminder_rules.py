"""Business-calendar boundaries for finance follow-up."""

from datetime import timedelta


def needs_past_due_followup(today, delivered, unpaid):
	return bool(delivered and unpaid > 0 and today > delivered + timedelta(days=45))


def low_balance_trigger(balance, minimum, next_commitment):
	return balance < max(minimum, next_commitment)
