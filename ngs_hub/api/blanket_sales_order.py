"""Only a verified NGS blanket authorization can cover several ERP sales orders."""

from contextlib import contextmanager
from contextvars import ContextVar

import frappe
from frappe import _

from ngs_hub.api.order_pricing import order_total
from ngs_hub.api.purchase_authorization import AUTH, ORDER, check_use, money

_sync = ContextVar("ngs_sales_order_sync", default=None)


@contextmanager
def syncing_sales_order(sales_order, source):
	# During insert the reverse link is not persisted until Sales Order.save() returns.
	token = _sync.set((sales_order, source))
	try:
		yield
	finally:
		_sync.reset(token)


def _deny():
	frappe.throw(_("This customer PO is already in use. Only orders covered by the same valid blanket PO can share it."))


def _linked_orders(names):
	table = frappe.qb.DocType(ORDER)
	return (frappe.qb.from_(table)
		.select(table.name, table.erpnext_sales_order, table.purchase_authorization, table.customer, table.po_number)
		.where(table.erpnext_sales_order.isin(names))
		.for_update().run(as_dict=True))


def _verify_blanket(sales, siblings, source):
	# Locking reads see commitments from the preceding request, even under repeatable read.
	linked = _linked_orders([*siblings, sales.name])
	peers = {row.erpnext_sales_order for row in linked}
	if len(peers) != len(linked) or not set(siblings).issubset(peers):
		_deny()
	if not source:
		source = next((row.name for row in linked if row.erpnext_sales_order == sales.name), None)
	if not source:
		_deny()
	order = frappe.get_doc(ORDER, source, for_update=True)
	if (not order.purchase_authorization or order.status == "Cancelled" or order.docstatus == 2
			or order.po_number != sales.po_no or sales.currency != "USD"
			or (order.erpnext_sales_order or None) != (None if sales.is_new() else sales.name)
			or frappe.db.get_value("NGS Customer", order.customer, "erpnext_customer") != sales.customer):
		_deny()
	for row in linked:
		if (row.purchase_authorization != order.purchase_authorization or row.customer != order.customer
				or row.po_number != sales.po_no or (row.erpnext_sales_order == sales.name and row.name != source)):
			_deny()
	auth = frappe.db.get_value(AUTH, order.purchase_authorization, "*", as_dict=True, for_update=True)
	if not auth or auth.kind != "Blanket" or auth.po_number != sales.po_no or not auth.identity_key:
		_deny()
	amount = money(order.po_commitment)
	if amount != money(order_total(order)) or amount != money(sales.grand_total):
		_deny()
	# reserve() already posted this order's commitment. Recheck terms without charging twice.
	check_use(auth, order.customer, order.quote, order.get("items"), amount, previous=amount, order_name=source)


class BlanketSalesOrderMixin:
	def validate_po(self):
		context = _sync.get()
		source = context[1] if context and context[0] is self else None
		if not source and not self.is_new():
			previous = self.get_doc_before_save()
			if previous and frappe.db.exists(ORDER, {"erpnext_sales_order": self.name, "purchase_authorization": ("is", "set")}):
				if _commercial_terms(self) != _commercial_terms(previous):
					frappe.throw(_("Change the PO or pricing through the linked NGS order."))
		if not self.po_no or not self.customer:
			return super().validate_po()
		# Serialize concurrent sales orders for this customer, including ordinary manual entries.
		frappe.db.get_value("Customer", self.customer, "name", for_update=True)
		table = frappe.qb.DocType("Sales Order")
		siblings = (frappe.qb.from_(table).select(table.name)
			.where((table.customer == self.customer) & (table.po_no == self.po_no)
				& (table.name != self.name) & (table.docstatus < 2))
			.for_update().run(pluck=True))
		if not siblings:
			return super().validate_po()
		if self.is_new() and not source:
			_deny()
		_verify_blanket(self, siblings, source)
		# In ERPNext v16 the date check shares this hook with the duplicate-number check.
		# Keep the upstream date check and restore the original number even on failure.
		number = self.po_no
		try:
			self.po_no = None
			return super().validate_po()
		finally:
			self.po_no = number


def _commercial_terms(doc):
	return (doc.customer, doc.company, doc.po_no, doc.currency, doc.grand_total, doc.discount_amount,
		[(row.item_code, row.qty, row.uom, row.conversion_factor, row.rate, row.amount) for row in doc.get("items")])
