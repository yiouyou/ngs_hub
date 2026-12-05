"""Apply verified, explicitly earmarked credits without changing sales or PO totals."""

from decimal import Decimal

import frappe
from frappe.utils import cint, today

from ngs_hub.api.payment_reconciliation import (
	BANK_TRANSACTION, INVOICE, PAYMENT_ALLOCATION, _require_staff, _scope_matches, _write_movement,
	invoice_allocated, payment_unallocated,
)
from ngs_hub.api.purchase_authorization import fingerprint, money

POLICY = "NGS Prepayment Policy"
RECEIPT_FIELDS = ["name", "verified_customer", "currency", "scope_invoice", "scope_po", "scope_project"]
INVOICE_FIELDS = ["name", "customer", "order", "po_number", "currency", "total_amount"]


def queue_customer_prepayment(customer, currency):
	if currency != "USD" or not cint(frappe.conf.get("ngs_enable_prepayment_auto_apply")):
		return
	# Do not acquire ledger locks inside invoice issuance or receipt verification.
	frappe.enqueue(
		"ngs_hub.api.prepayments.apply_verified_prepayments", customers=[customer], enqueue_after_commit=True,
	)


def _receipts(customer, cutoff):
	return frappe.get_all(BANK_TRANSACTION, filters={"verified_customer": customer, "currency": "USD",
		"is_prepayment": 1, "amount": (">", 0), "posting_date": ("<=", cutoff)}, fields=RECEIPT_FIELDS,
		order_by="posting_date asc, name asc")


def available_prepayment(customer, cutoff=None, order=None):
	cutoff = cutoff or today()
	target = None
	if order:
		target = frappe._dict(name=None, order=order.name, po_number=order.po_number)
	return sum((payment_unallocated(row.name, cutoff=cutoff) for row in _receipts(customer, cutoff)
		if target is None or _scope_matches(row, target)), Decimal("0.00"))


def apply_verified_prepayments(customers=None):
	if not cint(frappe.conf.get("ngs_enable_prepayment_auto_apply")):
		return 0
	applied = 0
	filters = {"enabled": 1, "auto_apply": 1}
	if customers is not None:
		filters["customer"] = ("in", customers)
	customers = frappe.get_all(POLICY, filters=filters, pluck="customer", order_by="customer asc")
	for customer in customers:
		receipts = _receipts(customer, today())
		receipts.sort(key=lambda row: (not row.scope_invoice, not row.scope_project, not row.scope_po))
		invoices = frappe.get_all(INVOICE, filters={"customer": customer, "currency": "USD", "status": "Issued"},
			fields=INVOICE_FIELDS, order_by="issue_date asc, name asc")
		for receipt in receipts:
			for invoice in invoices:
				if not _scope_matches(receipt, invoice):
					continue
				if frappe.db.exists(PAYMENT_ALLOCATION, {"bank_transaction": receipt.name,
						"invoice": invoice.name, "movement_type": "Reverse"}):
					continue
				available = payment_unallocated(receipt.name)
				if not available:
					break
				outstanding = money(invoice.total_amount) - invoice_allocated(invoice.name)
				amount = min(available, outstanding)
				if amount <= 0:
					continue
				key = fingerprint("auto-prepayment", receipt.name, invoice.name, str(available), str(outstanding))
				frappe.db.savepoint("ngs_auto_prepayment")
				try:
					_require_staff()
					result = _write_movement(receipt.name, invoice.name, amount, key,
						"Confirmed prepayment policy", automatic=True)
				except frappe.ValidationError:
					# A concurrent allocation or void can change a candidate after the initial read.
					frappe.db.rollback(save_point="ngs_auto_prepayment")
					continue
				applied += int(not result["replayed"])
	return applied
