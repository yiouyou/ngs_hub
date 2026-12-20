"""Local finance workflow exercises real PDFs and ledger updates without external services."""

from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.email.doctype.email_account.email_account import EmailAccount
from frappe.email.doctype.email_queue.email_queue import EmailQueue
from frappe.utils import add_days, getdate, today

from ngs_hub.api import bank_refunds, finance_notices, invoice_delivery, invoicing, order_adjustments
from ngs_hub.api import payment_reconciliation, portal, prepayments
from ngs_hub.api.test_phase2_intake_integration import _rejected, _require_local, _setup
from ngs_hub.api.test_po_browser_fixture import prepare
from ngs_hub.api.test_shipments_integration import _label
from ngs_hub.ngs_hub.doctype.ngs_order import ngs_order
from ngs_hub.ngs_hub.report.ngs_finance_activity.ngs_finance_activity import execute as report


def _config(context, key):
	frappe.db.set_value("NGS Customer", context["customer"], {"billing_category": "Academic",
		"billing_address": "123 Synthetic Test Road", "invoice_email_address": f"invoice-{key}@example.invalid",
		"invoice_delivery_method": "Portal", "customer_portal_url": "https://example.invalid/vendor",
		"portal_submission_rules": "Use the Purchase Order number for this synthetic invoice."})


def _bank_customer(context, key):
	csv = f"date,amount,id,memo\n{today()},600,deposit-{key},Confirmed prepay\n{today()},-60,debit-{key},Refund\n"
	mapping = {"posting_date": "date", "amount": "amount", "bank_transaction_id": "id", "memo": "memo"}
	account = f"qa-bank-{key}"
	preview = payment_reconciliation.preview_bank_csv(account, csv, mapping, "USD")
	assert payment_reconciliation.import_bank_csv(account, csv, mapping, "USD",
		expected_sha256=preview["file_sha256"])["inserted_count"] == 2
	receipt, debit = (row["name"] for row in preview["rows"])
	payment_reconciliation.verify_bank_transaction(receipt, context["customer"], "Verified synthetic bank receipt", 1)
	return receipt, debit


def run_website_order_value_regression():
	_require_local()
	actor = frappe.session.user
	frappe.set_user("Administrator")
	frappe.db.savepoint("website_order_value")
	try:
		context = prepare()
		frappe.set_user(context["email"])
		with patch.object(EmailQueue, "send", side_effect=AssertionError("No mail transport allowed")):
			file = frappe.get_doc({"doctype": "File", "file_name": f"{context['customer']}-value-test.csv",
				"content": "sample\nvalue-test\n", "is_private": 1}).insert(ignore_permissions=True)
			payload = {"quote": context["quotes"][0], "purchase_authorization": context["blanket"],
				"sample_registration_form": file.file_url}
			order = portal.create_order(payload)["name"]
			assert portal.create_order(payload)["name"] == order
			assert frappe.db.get_value("NGS Order", order, "erpnext_sales_order")

			frappe.set_user("Administrator")
			order_adjustments.adjust_order(order, customer_discount_amount=25, reason="Synthetic discount")
			events = frappe.get_all("NGS Order Value Event", filters={"order": order},
				fields=["event_kind", "signed_amount"], order_by="creation asc")
			assert [(event.event_kind, event.signed_amount) for event in events] == [
				("Confirmed", 399), ("Adjusted", -25)]
			_, totals = report({"from_date": today(), "to_date": today(), "period": "Month",
				"customer": context["customer"]})
			assert (totals[0]["orders_confirmed"], totals[0]["order_adjustments"]) == (399, -25)
		return {"website_order_with_erp_sync": True, "confirmed_once": "399.00", "adjustment": "-25.00"}
	finally:
		frappe.set_user(actor)
		frappe.db.rollback(save_point="website_order_value")


def _followup_boundary():
	context, order, key = _setup()
	_config(context, key)
	owner = frappe.get_doc({"doctype": "User", "email": f"owner-fin-{key}@example.test", "first_name": "Finance QA",
		"user_type": "System User", "send_welcome_email": 0, "roles": [{"role": "NGS Internal Staff"}],
	}).insert(ignore_permissions=True)
	frappe.db.set_value("NGS Customer", context["customer"], "account_owner", owner.name)
	number = invoicing.complete_order(order.name)["name"]
	event = invoice_delivery.record_portal_submission(number, "mock-proof-of-submission", None)
	attempt = event["open_attempt"]
	frappe.db.set_value(invoice_delivery.EVENT, attempt, "recorded_at", add_days(today(), -45))
	assert finance_notices._scan_invoices(getdate(today()), [context["customer"]]) == 0
	frappe.db.set_value(invoice_delivery.EVENT, attempt, "recorded_at", add_days(today(), -46))
	assert finance_notices._scan_invoices(getdate(today()), [context["customer"]]) == 1
	assert finance_notices._scan_invoices(getdate(today()), [context["customer"]]) == 0
	notice = frappe.db.get_value(finance_notices.NOTICE, {"customer": context["customer"], "category": finance_notices.PAST_DUE},
		["recipient", "email_queue"], as_dict=True)
	assert set(notice.recipient.split(", ")) == {"finance-qa@example.test", owner.email}
	receipt, _ = _bank_customer(context, key)
	payment_reconciliation.apply_payment(receipt, number, 399, "mock-settled", "Verified posted receipt")
	frappe.get_doc("Email Queue", notice.email_queue).send(force_send=True)
	assert frappe.db.get_value("Email Queue", notice.email_queue, "status") == "Error"
	assert finance_notices._scan_invoices(getdate(today()), [context["customer"]]) == 0


def run_local_simulation():
	_require_local()
	actor = frappe.session.user
	frappe.set_user("Administrator")
	frappe.db.savepoint("ngs_finance_smoke")
	company = invoicing._json({field: "Synthetic " + field for field in (*invoicing.COMPANY_FIELDS, *invoicing.BANK_FIELDS)})
	try:
		with (patch.dict(frappe.conf, {"ngs_enable_mock_shipping": 1, "ngs_enable_prepayment_auto_apply": 1,
			"ngs_enable_finance_reminders": 1, "ngs_finance_followup_email": "finance-qa@example.test"}),
			patch.object(invoicing, "_company_snapshot", return_value=company),
			patch.object(ngs_order, "sync_ngs_order_to_sales_order"),
			patch.object(ngs_order, "sync_ngs_order_to_frappe_crm_deal")):
			context, order, key = _setup(queue_mail=True)
			_config(context, key)
			inbound = _label(order, f"QAFIN-{key}")
			deferred = invoicing.complete_order(order.name)
			assert deferred["completion_status"] == "Pending Freight"
			assert not frappe.db.exists("NGS Invoice", {"active_order": order.name})
			assert frappe.db.get_value("NGS Order", order.name, "status") == "Completed"
			from ngs_hub.api.shipments import confirm_dispatch

			confirm_dispatch(inbound["name"], 40)
			with patch.object(frappe, "enqueue") as queue:
				issued = invoicing.complete_order(order.name)
				assert invoicing.complete_order(order.name)["name"] == issued["name"]
				target = "ngs_hub.api.prepayments.apply_verified_prepayments"
				requests = [call.kwargs for call in queue.call_args_list if call.args and call.args[0] == target]
				assert requests == [{"customers": [context["customer"]], "enqueue_after_commit": True}]
			number = issued["name"]
			assert issued["completion_status"] == "Invoiced" and issued["total_amount"] == 441
			assert invoicing.complete_order(order.name)["name"] == number
			assert not frappe.db.exists("Email Queue", {"reference_doctype": "NGS Invoice", "reference_name": number})
			invoicing.download_invoice(number)
			assert frappe.local.response.filecontent.startswith(b"%PDF-")
			with patch.dict(frappe.conf, {"ngs_invoice_ach_instructions": "Sample ACH & routing text",
					"ngs_invoice_card_payment_url": "https://pay.example.invalid/hosted"}):
				mail = invoice_delivery.invoice_email_message(frappe._dict(name=number))
				assert all(fragment in mail for fragment in (
					number, "ACH", "Sample ACH &amp; routing text", "https://pay.example.invalid/hosted"))
			with patch.dict(frappe.conf, {"ngs_invoice_card_payment_url": "javascript:bad()"}):
				assert "javascript:" not in invoice_delivery.invoice_email_message(frappe._dict(name=number))

			event = invoice_delivery.record_portal_submission(number, "mock-submission-1", None)
			attempt = event["open_attempt"]
			invoice_delivery.record_portal_decision(number, attempt, "Rejected", "mock-rejection",
				"Mock vendor rejected the original PO line")
			with patch.object(frappe, "enqueue") as queue:
				payer, debit = _bank_customer(context, key)
				requests = [call.kwargs for call in queue.call_args_list if call.args and call.args[0] == target]
				assert requests == [{"customers": [context["customer"]], "enqueue_after_commit": True}]
			frappe.get_doc({"doctype": prepayments.POLICY, "customer": context["customer"], "enabled": 1,
				"auto_apply": 1, "minimum_balance": 150}).insert(ignore_permissions=True)
			assert prepayments.apply_verified_prepayments([context["customer"]]) == 1
			assert prepayments.apply_verified_prepayments([context["customer"]]) == 0
			assert payment_reconciliation.invoice_allocated(number) == Decimal("441.00")
			assert prepayments.available_prepayment(context["customer"]) == Decimal("159.00")
			assert frappe.db.get_value("NGS Order", order.name, "po_commitment") == 441
			_rejected(frappe.ValidationError, invoicing.void_invoice, number, "Cannot void an allocated invoice")
			refund = bank_refunds.confirm_bank_refund(debit, payer, "Verified refund of excess prepayment")
			assert refund["amount"] == "60.00" and not refund["replayed"]
			assert bank_refunds.confirm_bank_refund(debit, payer, "Verified refund of excess prepayment")["replayed"]
			assert prepayments.available_prepayment(context["customer"]) == Decimal("99.00")

			account = frappe.get_doc({"doctype": "Email Account", "name": "Mock finance outgoing account",
				"email_id": "sender@example.invalid", "enable_outgoing": 1})
			with (patch.object(frappe, "are_emails_muted", return_value=False),
				patch.object(EmailAccount, "find_outgoing", return_value=account),
				patch.object(EmailQueue, "send", side_effect=AssertionError("No mail transport allowed")) as transport):
				assert finance_notices._scan_invoices(getdate(today()), [context["customer"]]) == 1
				assert finance_notices._scan_invoices(getdate(today()), [context["customer"]]) == 0
				assert finance_notices._scan_prepayments(getdate(today()), [context["customer"]]) == 1
				assert finance_notices._scan_prepayments(getdate(today()), [context["customer"]]) == 0
				_followup_boundary()
				transport.assert_not_called()
			notices = frappe.get_all(finance_notices.NOTICE, filters={"customer": context["customer"]},
				fields=["category", "recipient", "email_queue"])
			assert {row.category: row.recipient for row in notices} == {
				finance_notices.FAILURE: "finance-qa@example.test",
				finance_notices.LOW: context["email"],
			}

			event = invoice_delivery.record_portal_submission(number, "mock-submission-2", None)
			invoice_delivery.record_portal_decision(number, event["open_attempt"], "Accepted", "mock-acceptance", None)
			_, totals = report({"from_date": today(), "to_date": today(), "period": "Month",
				"customer": context["customer"]})
			row, = totals
			assert row["orders_confirmed"] == Decimal("399.00") and row["order_adjustments"] == Decimal("42.00")
			assert row["invoiced_net"] == Decimal("441.00") and row["bank_net"] == Decimal("540.00")
			assert row["closing_unpaid"] == Decimal("0.00")
			order_columns, orders = report({"from_date": today(), "to_date": today(), "period": "Month",
				"customer": context["customer"], "order_category": "Shipping"})
			assert orders[0]["order_adjustments"] == Decimal("42.00")
			assert not any(c["fieldname"] in ("bank_net", "invoiced_net") for c in order_columns)

			# Website users cannot open the finance report or perform reconciliation.
			frappe.set_user(context["email"])
			_rejected(frappe.PermissionError, report, {"from_date": today(), "to_date": today()})
			_rejected(frappe.PermissionError, bank_refunds.confirm_bank_refund, debit, payer, "Unauthorized")
		return {"deferred_then_invoiced": True, "pdf": True, "invoice": "441.00", "bank_net": "540.00",
			"refund": "60.00", "remaining_prepayment": "99.00", "unpaid": "0.00", "unchanged_po": "441.00",
			"portal_retry_same_invoice": True, "notice_recipients": True, "day_45_46_and_settlement": True, "real_mail": 0}
	finally:
		frappe.set_user(actor)
		frappe.db.rollback(save_point="ngs_finance_smoke")
