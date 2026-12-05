"""Guarded, rollback-only Phase 3 test on the muted local v16 database."""

import io
import unittest
from decimal import Decimal
from unittest.mock import patch

import frappe
from pypdf import PdfReader

from ngs_hub.api import invoice_delivery, invoicing, payment_reconciliation, shipments
from ngs_hub.api.test_phase2_intake_integration import _receive, _rejected, _require_local, _setup
from ngs_hub.api.test_shipments_integration import _label
from ngs_hub.ngs_hub.doctype.ngs_order import ngs_order


def _config(customer, method):
	frappe.db.set_value("NGS Customer", customer, {
		"billing_category": "Academic",
		"invoice_delivery_method": method,
		"invoice_email_address": "qa-billing@example.invalid" if method != "Portal" else "",
		"customer_portal_url": "https://purchasing.example.invalid/invoices" if method != "Email" else "",
		"portal_submission_rules": "Use the synthetic PO number.",
	})


def run_local_simulation():
	_require_local()
	actor = frappe.session.user
	frappe.set_user("Administrator")
	company = invoicing._json({
		field: "Synthetic " + field for field in (*invoicing.COMPANY_FIELDS, *invoicing.BANK_FIELDS)
	})
	try:
		with (
			patch.dict(frappe.conf, {"ngs_enable_mock_shipping": 1}),
			patch.object(invoicing, "_company_snapshot", return_value=company),
			patch.object(frappe, "sendmail") as mail,
			patch.object(ngs_order, "sync_ngs_order_to_sales_order"),
			patch.object(ngs_order, "sync_ngs_order_to_frappe_crm_deal"),
		):
			context, order, key = _setup()
			_config(order.customer, "Portal")
			frappe.db.set_value("NGS Order", order.name, "purchase_authorization", None)
			_rejected(frappe.ValidationError, invoicing.generate_invoice, order.name)
			_rejected(frappe.ValidationError, invoicing.complete_order, order.name)
			assert not frappe.db.exists("NGS Invoice", {"order": order.name})
			frappe.db.set_value("NGS Order", order.name, "purchase_authorization", order.purchase_authorization)
			sample = _receive(order, "P3-TEST-" + key, [1])["samples"][0]
			label = _label(order, "P3-RETURN-" + key, [sample])
			frappe.db.set_value("NGS Order", order.name, "po_commitment", "398.99")
			_rejected(frappe.ValidationError, invoicing.complete_order, order.name)
			frappe.db.set_value("NGS Order", order.name, "po_commitment", "399.00")
			frappe.db.set_value("NGS Purchase Authorization", order.purchase_authorization, "status", "Revoked")
			_rejected(frappe.ValidationError, invoicing.complete_order, order.name)
			frappe.db.set_value("NGS Purchase Authorization", order.purchase_authorization, "status", "Active")
			frappe.set_user(context["email"])
			_rejected(frappe.PermissionError, invoicing.complete_order, order.name)
			frappe.set_user("Administrator")
			first = invoicing.complete_order(order.name)
			assert first["pending_shipments"] == [label["name"]] and first["completion_status"] == "Pending Freight"
			assert frappe.db.get_value("NGS Order", order.name, "status") == "Completed"
			assert not frappe.db.exists("NGS Invoice", {"order": order.name})
			assert invoicing.complete_order(order.name) == first
			shipments.confirm_dispatch(label["name"], 40)
			result = invoicing.complete_order(order.name)
			invoice = frappe.get_doc("NGS Invoice", result["name"])
			assert result["completion_status"] == "Invoiced" and result["total_amount"] == 541
			assert invoicing.complete_order(order.name)["name"] == invoice.name
			assert frappe.db.count("NGS Invoice", {"order": order.name}) == 1
			task = invoice_delivery._handoff_name(invoice)
			assert frappe.db.get_value("ToDo", task, "status") == "Open"
			assert frappe.db.get_value("ToDo", task, "allocated_to") == "Administrator"
			assert frappe.db.count("ToDo", {"reference_type": "NGS Invoice", "reference_name": invoice.name}) == 1
			content = invoicing._stored_pdf(invoice)
			assert invoice.pdf_url.startswith("/private/files/") and PdfReader(io.BytesIO(content)).pages
			_rejected(frappe.ValidationError, invoicing.resend_invoice, invoice.name)
			assert not invoice.delivery_succeeded_at and mail.call_count == 0

			args = (invoice.name, "submit-1")
			event = invoice_delivery.record_portal_submission(*args)
			attempt = event["open_attempt"]
			assert event["status"] == "Submitted" and event == invoice_delivery.record_portal_submission(*args)
			assert frappe.db.get_value("ToDo", task, "status") == "Closed"
			_rejected(frappe.ValidationError, invoice_delivery.record_portal_submission, invoice.name, "conflict")
			_rejected(frappe.PermissionError, frappe.delete_doc, invoice_delivery.EVENT, attempt, ignore_permissions=True)
			frappe.set_user(context["email"])
			_rejected(frappe.PermissionError, invoice_delivery.portal_history, invoice.name)
			_rejected(frappe.PermissionError, invoicing.download_invoice, invoice.name)
			frappe.set_user("Administrator")
			assert invoice_delivery.record_portal_decision(
				invoice.name, attempt, "Rejected", "reject-1", "Synthetic rejected receipt",
			)["status"] == "Rejected"
			assert frappe.db.get_value("ToDo", task, "status") == "Open"
			assert not frappe.db.get_value("NGS Invoice", invoice.name, "delivery_succeeded_at")
			second = invoice_delivery.record_portal_submission(invoice.name, "submit-2")["open_attempt"]
			args = (invoice.name, second, "Accepted", "accept-2")
			event = invoice_delivery.record_portal_decision(*args)
			assert event["status"] == "Accepted" and event == invoice_delivery.record_portal_decision(*args)
			assert [row.event for row in event["events"]] == ["Submitted", "Rejected", "Submitted", "Accepted"]
			stored = frappe.get_doc("NGS Invoice", invoice.name)
			assert stored.delivery_succeeded_at == stored.portal_accepted_at and stored.portal_accepted_at
			assert not stored.email_sent_at and mail.call_count == 0

			with patch.object(payment_reconciliation, "invoice_allocated", return_value=Decimal("1.00")) as balance:
				_rejected(frappe.ValidationError, invoicing.void_invoice, invoice.name, "Allocated")
				balance.assert_called_once_with(invoice.name, for_update=True)
			with patch.object(frappe.db, "table_exists", return_value=False):
				_rejected(frappe.ValidationError, invoicing._assert_unallocated, invoice)
			assert invoicing.void_invoice(invoice.name, "Synthetic reissue")["status"] == "Void"
			assert frappe.db.get_value("ToDo", task, "status") == "Cancelled"
			assert invoicing._stored_pdf(frappe.get_doc("NGS Invoice", invoice.name)) == content
			_rejected(frappe.ValidationError, invoice_delivery.record_portal_submission, invoice.name, "no-write")

			_config(order.customer, "Both")
			reissued = invoicing.complete_order(order.name)
			assert reissued["name"] != invoice.name and mail.call_count == 1
			assert mail.call_args.kwargs["delayed"] is True and mail.call_args.kwargs["now"] is False
			assert not frappe.db.get_value("NGS Invoice", reissued["name"], "email_sent_at")
			invoice_delivery.record_email_sent(reissued["name"])  # Simulated SMTP success only.
			assert not frappe.db.get_value("NGS Invoice", reissued["name"], "delivery_succeeded_at")
			new_attempt = invoice_delivery.record_portal_submission(reissued["name"], "new-submit")["open_attempt"]
			invoice_delivery.record_portal_decision(reissued["name"], new_attempt, "Accepted", "new-accept")
			assert frappe.db.get_value("NGS Invoice", reissued["name"], "delivery_succeeded_at")

			_context, email_order, key = _setup()
			_config(email_order.customer, "Email")
			_receive(email_order, "P3-PREFERENCE-" + key, [1])  # Yes without a shipment is not a blocker.
			email = invoicing.complete_order(email_order.name)
			assert email["completion_status"] == "Invoiced" and mail.call_count == 2
			invoice_delivery.record_email_sent(email["name"])
			email_times = frappe.db.get_value(
				"NGS Invoice", email["name"], ["email_sent_at", "delivery_succeeded_at"], as_dict=True,
			)
			assert email_times.email_sent_at and email_times.email_sent_at == email_times.delivery_succeeded_at
			invoice_delivery.record_email_sent(email["name"])
			assert frappe.db.get_value("NGS Invoice", email["name"], "email_sent_at") == email_times.email_sent_at
		return {"invoice_channels": 3, "freight_deferral": True, "exact_po_required": True, "genuine_private_pdf": True,
			"portal_events": 4, "portal_reissue_after_void": True, "allocated_void_blocked": True, "smtp_calls": 0}
	finally:
		frappe.db.rollback()
		frappe.set_user(actor)


def run_local_unit_tests():
	_require_local()
	suite = unittest.defaultTestLoader.loadTestsFromName("ngs_hub.api.test_invoicing")
	result = unittest.TextTestRunner(verbosity=1).run(suite)
	if not result.wasSuccessful():
		raise AssertionError("Invoice unit regressions failed.")
	return {"tests": result.testsRun}
