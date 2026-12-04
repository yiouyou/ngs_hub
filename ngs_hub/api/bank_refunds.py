"""Associate a posted debit with unallocated funds; never initiate a bank transfer."""

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import getdate, today

from ngs_hub.api.payment_reconciliation import (
	BANK_TRANSACTION, _cash_eligible, _checked_doc, _net_allocation, _require_staff, lock_payment_ledger,
)
from ngs_hub.api.purchase_authorization import fingerprint, money

REFUND = "NGS Bank Refund"
REFUND_TOKEN = object()


def refunded_amount(receipt, cutoff=None, *, for_update=False):
	filters = {"receipt": receipt}
	if cutoff is not None:
		filters["posting_date"] = ("<=", getdate(cutoff))
	values = frappe.db.get_values(REFUND, filters, "amount", pluck=True, for_update=for_update)
	return sum((money(value) for value in values), Decimal("0.00"))


@frappe.whitelist(methods=["POST"])
def confirm_bank_refund(debit, receipt, reason):
	_require_staff()
	if debit == receipt or not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 2000:
		frappe.throw(_("Select a posted debit, its original receipt and a reason."))
	lock_payment_ledger()
	incoming = _checked_doc(BANK_TRANSACTION, receipt, lock=True)
	outgoing = _checked_doc(BANK_TRANSACTION, debit, lock=True)
	key = "BRF-" + fingerprint(outgoing.name)
	existing = frappe.db.get_value(REFUND, key, ["receipt", "reason", "amount"], as_dict=True, for_update=True)
	if existing:
		if existing.receipt != incoming.name or existing.reason != reason.strip():
			frappe.throw(_("This bank debit already has a different refund decision."))
		return {"name": key, "amount": str(money(existing.amount)), "replayed": True}
	if (Decimal(str(outgoing.amount)) >= 0 or Decimal(str(incoming.amount)) <= 0 or not incoming.verified_customer
			or outgoing.currency != incoming.currency or outgoing.bank_account_key != incoming.bank_account_key
			or not _cash_eligible(incoming) or not _cash_eligible(outgoing)
			or not incoming.posting_date <= outgoing.posting_date <= getdate(today())):
		frappe.throw(_("Refunds need a verified receipt and an unambiguous later debit in the same account and currency."))
	amount = money(-Decimal(str(outgoing.amount)))
	balance = (money(incoming.amount) - _net_allocation({"bank_transaction": incoming.name}, lock=True)
		- refunded_amount(incoming.name, for_update=True))
	if amount > balance:
		frappe.throw(_("Reverse existing allocations before linking a refund that exceeds unallocated funds."))
	refund = frappe.get_doc({"doctype": REFUND, "receipt": incoming.name, "debit": outgoing.name,
		"customer": incoming.verified_customer, "currency": outgoing.currency, "amount": float(amount),
		"posting_date": outgoing.posting_date, "reason": reason.strip(), "recorded_by": frappe.session.user})
	refund.flags.bank_refund_token = REFUND_TOKEN
	refund.insert(ignore_permissions=True, set_name=key)
	return {"name": refund.name, "amount": str(amount), "replayed": False}
