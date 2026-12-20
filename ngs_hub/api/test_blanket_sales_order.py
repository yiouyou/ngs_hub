"""Transactional tests against real ERPNext Sales Order validation, not a mocked save."""

from uuid import uuid4

import frappe
from frappe.utils import add_days, today

from ngs_hub.api import portal
from ngs_hub.api.blanket_sales_order import BlanketSalesOrderMixin, _sync
from ngs_hub.api.order_adjustments import adjust_order
from ngs_hub.api.purchase_authorization import AUTH, ORDER
from ngs_hub.api.test_acceptance_fixes import _input_file
from ngs_hub.api.test_phase2_intake_integration import _require_local
from ngs_hub.api.test_po_browser_fixture import prepare


def _assert_denied(fn, reason=None):
	frappe.db.savepoint("invalid_order")
	try:
		try:
			fn()
		except frappe.ValidationError as exc:
			assert not reason or reason in str(exc), exc
		else:
			raise AssertionError("Expected the transaction to be rejected")
	finally:
		frappe.db.rollback(save_point="invalid_order")
	assert _sync.get() is None


def _manual_copy(sales, skip=False):
	doc = frappe.copy_doc(frappe.get_doc("Sales Order", sales))
	doc.skip_delivery_note = skip
	doc.insert()


def run_local_regression():
	_require_local()
	assert not frappe.get_single_value("Selling Settings", "allow_against_multiple_purchase_orders")
	actor = frappe.session.user
	frappe.set_user("Administrator")
	frappe.db.savepoint("blanket_sales")
	try:
		client = prepare()
		key = uuid4().hex[:12]
		first, second = client["quotes"]
		auth = frappe.get_doc(AUTH, client["blanket"])
		frappe.set_user(client["email"])
		regs = [_input_file(f"{key}-{i}.csv", f"sample\n{key}-{i}\n").file_url for i in range(2)]

		def place(quote, authorization=auth.name):
			return portal.create_order({"quote": quote, "purchase_authorization": authorization,
				"sample_registration_form": regs[0 if quote == first else 1]})["name"]

		one = place(first)
		_assert_denied(lambda: place(first, "another-authorization"), "different purchase authorization")
		so1 = frappe.db.get_value(ORDER, one, "erpnext_sales_order")
		frappe.set_user("Administrator")
		assert isinstance(frappe.get_doc("Sales Order", so1), BlanketSalesOrderMixin)
		for skip in (False, True):
			_assert_denied(lambda: _manual_copy(so1, skip), "same valid blanket PO")
		# Same buyer-facing PO number, different authorization. Neither kind may mix with the first.
		for kind in ("Standard", "Blanket"):
			different = frappe.get_doc({
				"doctype": AUTH, "kind": kind, "issuer": key + kind, "po_number": auth.po_number,
				"source_file": auth.source_file, "status": "Active", "customer": auth.customer,
				"quote": second if kind == "Standard" else None, "authorized_services": "WGS_30X",
				"ceiling": 5000, "valid_from": today(), "valid_until": auth.valid_until,
				"currency": "USD", "review_notes": "Synthetic identity conflict",
			}).insert()
			frappe.set_user(client["email"])
			_assert_denied(lambda: place(second, different.name), "same valid blanket PO")
			assert not frappe.db.get_value(AUTH, different.name, "used_amount")
			frappe.set_user("Administrator")
		for field, invalid in (
			("status", "Revoked"), ("status", "Pending"), ("valid_until", add_days(today(), -1)),
			("valid_from", add_days(today(), 1)), ("currency", "EUR"), ("per_order_limit", 398),
			("ceiling", 797.99), ("authorized_services", "NOT_WGS"),
		):
			frappe.db.set_value(AUTH, auth.name, field, invalid)
			frappe.set_user(client["email"])
			_assert_denied(lambda: place(second))
			frappe.set_user("Administrator")
			frappe.db.set_value(AUTH, auth.name, field, auth.get(field))
			assert not frappe.db.get_value("NGS Quote", second, "order")
			assert frappe.db.get_value(AUTH, auth.name, "used_amount") == 399
		frappe.db.set_value(AUTH, auth.name, "ceiling", 798)
		frappe.set_user(client["email"])
		two = place(second)
		assert place(second) == two
		frappe.set_user("Administrator")
		so2 = frappe.db.get_value(ORDER, two, "erpnext_sales_order")
		assert so1 and so2 and so1 != so2 and _sync.get() is None
		assert frappe.db.get_value(AUTH, auth.name, "used_amount") == 798
		for name in (so1, so2):
			sales = frappe.get_doc("Sales Order", name)
			assert sales.po_no == auth.po_number
			sales.save()
			sales.po_date = add_days(sales.items[0].delivery_date, 1)
			_assert_denied(sales.validate_po, "Expected Delivery Date")
			assert sales.po_no == auth.po_number
		sales = frappe.get_doc("Sales Order", so2)
		sales.po_no = "different"
		_assert_denied(sales.save)
		sales = frappe.get_doc("Sales Order", so2)
		sales.items[0].qty += 1
		_assert_denied(sales.save)
		frappe.db.set_value(AUTH, auth.name, "status", "Revoked")
		_assert_denied(frappe.get_doc("Sales Order", so2).validate_po)
		frappe.db.set_value(AUTH, auth.name, "status", "Active")
		adjust_order(two, customer_discount_amount=25, reason="Synthetic adjustment")
		assert frappe.db.get_value(AUTH, auth.name, "used_amount") == 773
		assert frappe.db.get_value("Sales Order", so2, "grand_total") == 374
		assert not frappe.get_single_value("Selling Settings", "allow_against_multiple_purchase_orders")
		return "PASS: real ERP duplicates, identity, limits, dates, scope, rollback, exact ceiling, replay, discount"
	finally:
		frappe.set_user(actor)
		frappe.db.rollback(save_point="blanket_sales")
