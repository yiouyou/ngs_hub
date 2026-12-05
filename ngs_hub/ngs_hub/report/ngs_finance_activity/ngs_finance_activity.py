import json
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_months, getdate, today

from ngs_hub.api.bank_refunds import REFUND
from ngs_hub.api.finance_periods import summarize
from ngs_hub.api.invoicing import require_invoice_staff
from ngs_hub.api.order_value_events import DOCTYPE as ORDER_EVENT
from ngs_hub.api.payment_reconciliation import BANK_TRANSACTION, INVOICE, PAYMENT_ALLOCATION, _cash_eligible

ORDER_FIELDS = {
	"Confirmed": "orders_confirmed",
	"Adjusted": "order_adjustments",
	"Cancelled": "order_cancellations",
}


def execute(filters=None):
	require_invoice_staff()
	filters = frappe._dict(filters or {})
	last = getdate(filters.to_date or today())
	first = getdate(filters.from_date or add_months(last, -1))
	customers = {}
	if filters.customer:
		customers["name"] = filters.customer
	if filters.account_owner:
		customers["account_owner"] = filters.account_owner
	permitted = frappe.get_list("NGS Customer", filters=customers, pluck="name", limit_page_length=0)
	include_unassigned = not customers and "System Manager" in frappe.get_roles()
	order_only = bool(filters.order_category or filters.service)
	try:
		data = summarize(first, last, filters.period or "Month", _events(last, permitted, include_unassigned, filters))
	except ValueError as error:
		frappe.throw(str(error))
	columns = [
		_column("Period Start", "from_date", "Date"),
		_column("Period End", "to_date", "Date"),
		_column("Confirmed Orders", "orders_confirmed"),
		_column("Order Adjustments", "order_adjustments"),
		_column("Order Cancellations", "order_cancellations"),
		_column("Shipping Changes", "shipping_change"),
		_column("Discount Changes", "discount_change"),
	]
	if order_only:
		return columns, data
	return [*columns,
		_column("Invoiced Net", "invoiced_net"),
		_column("Posted Bank Net", "bank_net"),
		_column("Opening Unpaid", "opening_unpaid"),
		_column("Closing Unpaid", "closing_unpaid"),
	], data


def _column(label, field, fieldtype="Currency"):
	return {"label": _(label), "fieldname": field, "fieldtype": fieldtype, "width": 140}


def _events(cutoff, customers, include_unassigned, filters):
	people = {"customer": ("in", customers)}
	order_only = bool(filters.order_category or filters.service)
	if customers:
		for row in frappe.get_all(ORDER_EVENT, filters={**people, "event_date": ("<=", cutoff)},
			fields=["event_date", "event_kind", "signed_amount", "shipping_delta", "discount_delta", "dimensions"]):
			if order_only:
				for part in json.loads(row.dimensions or "[]"):
					if filters.order_category and part["category"] != filters.order_category:
						continue
					if filters.service and (part["category"] != "Service" or part["name"] != filters.service):
						continue
					amount = Decimal(part["amount"])
					yield getdate(row.event_date), ORDER_FIELDS[row.event_kind], amount
					if part["category"] == "Shipping":
						yield getdate(row.event_date), "shipping_change", amount
					if part["category"] == "Discount":
						yield getdate(row.event_date), "discount_change", -amount
			else:
				yield getdate(row.event_date), ORDER_FIELDS[row.event_kind], row.signed_amount or 0
				yield getdate(row.event_date), "shipping_change", row.shipping_delta or 0
				yield getdate(row.event_date), "discount_change", row.discount_delta or 0
		if order_only:
			return
		for row in frappe.get_all(INVOICE, filters={**people, "issue_date": ("<=", cutoff), "currency": "USD"},
			fields=["name", "issue_date", "total_amount", "status", "voided_at"]):
			amount = Decimal(str(row.total_amount or 0))
			if amount <= 0 or row.status not in ("Issued", "Void"):
				continue
			for metric in ("invoiced_net", "outstanding_delta"):
				yield getdate(row.issue_date), metric, amount
				if row.status == "Void" and row.voided_at:
					yield getdate(row.voided_at), metric, -amount
		for row in frappe.get_all(PAYMENT_ALLOCATION, filters={**people, "posting_date": ("<=", cutoff), "currency": "USD"},
			fields=["posting_date", "amount"]):
			yield getdate(row.posting_date), "outstanding_delta", -Decimal(str(row.amount))
	if order_only:
		return
	bank = {"posting_date": ("<=", cutoff), "currency": "USD"}
	if include_unassigned or customers:
		refund_customers = {row.debit: row.customer for row in frappe.get_all(REFUND, filters=bank,
			fields=["debit", "customer"])}
		for row in frappe.get_all(BANK_TRANSACTION, filters=bank,
			fields=["name", "posting_date", "amount", "possible_duplicate", "duplicate_review_status", "verified_customer"]):
			customer = row.verified_customer or refund_customers.get(row.name)
			if (customer in customers or (include_unassigned and not customer)) and _cash_eligible(row):
				yield getdate(row.posting_date), "bank_net", row.amount
