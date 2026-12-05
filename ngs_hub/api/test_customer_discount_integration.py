"""Rollback-only fixed customer discount checks against the muted WSL2 site."""

import io
import json
import unittest
from unittest.mock import patch

import frappe
from pypdf import PdfReader

from ngs_hub.api import invoicing, order_adjustments, payment_reconciliation, portal, shipments
from ngs_hub.api.order_pricing import order_total
from ngs_hub.api.purchase_authorization import AUTH, money
from ngs_hub.api.test_invoice_completion_integration import _config
from ngs_hub.api.test_phase2_intake_integration import _receive, _rejected, _require_local, _setup
from ngs_hub.api.test_shipments_integration import _balance, _label
from ngs_hub.ngs_hub.doctype.ngs_order import ngs_order


def run_local_simulation():
	_require_local()
	actor = frappe.session.user
	frappe.set_user("Administrator")
	company = invoicing._json({field: "Synthetic " + field for field in (*invoicing.COMPANY_FIELDS, *invoicing.BANK_FIELDS)})
	try:
		with (
			patch.dict(frappe.conf, {"ngs_enable_mock_shipping": 1}),
			patch.object(invoicing, "_company_snapshot", return_value=company),
			patch.object(frappe, "sendmail") as mail,
			patch.object(ngs_order, "sync_ngs_order_to_frappe_crm_deal"),
		):
			context, order, key = _setup()
			_config(order.customer, "Portal")
			edit = order_adjustments.adjust_order

			def load():
				return frappe.get_doc("NGS Order", order.name)

			reason = "Synthetic staff discount"
			frappe.set_user(context["email"])
			_rejected(frappe.PermissionError, edit, order.name, customer_discount_amount=50, reason=reason)
			frappe.set_user("Administrator")

			direct = load()
			direct.customer_discount_amount = 10
			direct.flags.order_adjustment_token = "posted token"
			_rejected(frappe.PermissionError, direct.save)
			for invalid in ("-0.01", "0.001", "NaN", 399, 400):
				_rejected(frappe.ValidationError, edit, order.name, customer_discount_amount=invalid, reason=reason)
			assert not load().customer_discount_amount
			assert _balance(order) == ("399.00", "399.00")

			dispatch = _label(order, "DISC-RETURN-" + key, _receive(order, "DISC-" + key, [1])["samples"])
			shipments.confirm_dispatch(dispatch["name"], 40)
			assert _balance(order) == ("541.00", "541.00")
			_rejected(frappe.ValidationError, edit, order.name, customer_discount_amount="399.01", reason=reason)
			_rejected(frappe.ValidationError, edit, order.name, customer_discount_amount=50, final_total=141, reason=reason)
			with patch.object(order_adjustments, "get_order_currency", return_value="EUR"):
				_rejected(frappe.ValidationError, edit, order.name, customer_discount_amount=50, reason=reason)
			frappe.db.set_value(AUTH, order.purchase_authorization, {"ceiling": "491.00", "per_order_limit": "491.00"})
			_rejected(frappe.ValidationError, edit, order.name, customer_discount_amount="49.99", reason=reason)
			assert _balance(order) == ("541.00", "541.00")
			adjusted = edit(order.name, customer_discount_amount="50.00", final_total="491.00", reason=reason)
			assert adjusted["total_amount"] == 491 and adjusted["customer_discount_amount"] == 50
			assert [row["amount"] for row in adjusted["items"]] == [399, 100, 42]
			assert _balance(order) == ("491.00", "491.00")
			doc = load()
			assert order_total(doc) == money(491)
			erp = frappe.get_doc("Sales Order", doc.erpnext_sales_order)
			assert (erp.docstatus, erp.apply_discount_on, money(erp.discount_amount), money(erp.grand_total)) == (
				0, "Grand Total", money(50), money(491))
			assert [money(row.net_amount) for row in erp.items] == [money(399), money(100), money(42)]
			erp.save()
			erp.reload()
			assert money(erp.grand_total) == money(491) and money(erp.items[-1].net_amount) == money(42)
			assert _receive(order, "DISC-LATER-" + key, [2])["project"]

			cached = frappe.get_all("Comment", filters={"reference_doctype": "NGS Order", "reference_name": order.name},
				fields=["content"])
			assert any('"customer_discount_amount":50.0' in frappe.utils.strip_html(row.content).replace("&quot;", '"')
				for row in cached)
			frappe.set_user(context["email"])
			view = next(row for row in portal.get_portal_context()["orders"] if row.name == order.name)
			assert view.total_amount == 491 and money(view.customer_discount_amount) == money(50)
			pdf_context = portal.order_pdf_context(doc)
			assert pdf_context["total_amount"] == money(491) and pdf_context["customer_discount_amount"] == money(50)
			frappe.set_user("Administrator")

			issued = invoicing.complete_order(order.name)
			invoice = frappe.get_doc("NGS Invoice", issued["name"])
			assert money(invoice.total_amount) == money(491) and money(invoice.customer_discount_amount) == money(50)
			assert sum(money(row["amount"]) for row in json.loads(invoice.items_snapshot)) == money(541)
			pdf = invoicing._stored_pdf(invoice)
			text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages)
			assert "Customer" in text and "Discount" in text and "491.00" in text and "50.00" in text
			_rejected(frappe.ValidationError, edit, order.name, customer_discount_amount="51", reason=reason)
			assert invoicing.complete_order(order.name)["name"] == invoice.name
			assert invoicing._stored_pdf(invoice) == pdf
			invoice.customer_discount_amount = 51
			_rejected(frappe.ValidationError, invoice.save, ignore_permissions=True)
			invoice.reload()
			with patch.object(payment_reconciliation, "invoice_allocated", return_value=money(491)) as allocated:
				_rejected(frappe.ValidationError, invoicing.void_invoice, invoice.name, "Paid in full")
				allocated.assert_called_once_with(invoice.name, for_update=True)
			assert frappe.db.get_value("NGS Invoice", invoice.name, "status") == "Issued"
			invoicing.void_invoice(invoice.name, "Synthetic reissue")
			frappe.db.set_value(AUTH, order.purchase_authorization, {"ceiling": "600", "per_order_limit": "600"})
			revised = edit(order.name, customer_discount_amount=0, final_total="530.00", reason=reason)
			assert revised["total_amount"] == 530 and revised["customer_discount_amount"] == 0
			assert [row["amount"] for row in revised["items"]] == [388, 100, 42]
			reissued = invoicing.complete_order(order.name)
			assert reissued["name"] != invoice.name and reissued["total_amount"] == 530
			assert _balance(order) == ("530.00", "530.00")
			assert invoicing._stored_pdf(frappe.get_doc("NGS Invoice", invoice.name)) == pdf

			_, legacy_order, _ = _setup()
			_config(legacy_order.customer, "Portal")
			legacy_result = invoicing.complete_order(legacy_order.name)
			legacy_invoice = frappe.get_doc("NGS Invoice", legacy_result["name"])
			assert not legacy_invoice.customer_discount_amount and money(legacy_invoice.total_amount) == money(399)
			legacy_invoice.customer_discount_amount = None
			invoicing._check_snapshot(legacy_invoice, invoicing._financial_snapshot(legacy_order))
			_rejected(frappe.ValidationError, edit, legacy_order.name, customer_discount_amount=1, reason=reason)
			assert invoicing.complete_order(legacy_order.name)["name"] == legacy_invoice.name
			mail.assert_not_called()
			return {
				"order_po_erp_portal_invoice_net": "491.00", "discount": "50.00", "fixed_fees": "142.00",
				"cent_over_cap_rejected": True, "direct_or_customer_edit_rejected": True,
				"erp_resave_preserved_fees": True, "void_reissue_net": "530.00",
				"paid_and_legacy_invoice_protected": True, "real_emails": 0,
			}
	finally:
		frappe.db.rollback()
		frappe.set_user(actor)


def run_local_unit_tests():
	_require_local()
	suite = unittest.defaultTestLoader.loadTestsFromNames([
		"ngs_hub.api.test_order_adjustments", "ngs_hub.api.test_invoicing",
	])
	result = unittest.TextTestRunner(verbosity=1).run(suite)
	if not result.wasSuccessful():
		raise AssertionError("Order and invoice regressions failed.")
	return {"tests": result.testsRun}
