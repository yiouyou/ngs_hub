"""Run the public-sample cXML flow against a muted local Frappe transaction."""

from decimal import Decimal
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate
from hashlib import sha256
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.email.receive import InboundMail
from frappe.utils import add_days, today
from lxml import etree

from ngs_hub.api import cxml_exchange, cxml_offline, invoice_delivery, invoicing, payment_reconciliation, procurement_mail
from ngs_hub.api.purchase_authorization import AUTH, stage_purchase_email
from ngs_hub.api.test_cxml_exchange import ack, fixture
from ngs_hub.api.test_phase2_intake_integration import _receive, _rejected, _require_local
from ngs_hub.api.test_phase3_finance_integration import _config
from ngs_hub.api.test_po_browser_fixture import prepare

BUYER = "buyer@example.invalid"
INBOX = "order@athenomics.com"


def _mock_inbox(key):
	assert not frappe.db.exists("Email Account", {"email_id": INBOX})
	account = frappe.get_doc({"doctype": "Email Account", "name": f"CXML-QA-{key}",
		"email_account_name": f"CXML-QA-{key}", "email_id": INBOX, "enable_incoming": 0, "enable_outgoing": 0})
	account.db_insert()
	return account


def _receive_mime(account, subject, body, message_id, attachments):
	message = EmailMessage()
	message["From"] = BUYER
	message["To"] = INBOX
	message["Subject"] = subject
	message["Date"] = formatdate(usegmt=True)
	message["Message-ID"] = f"<{message_id}@example.invalid>"
	message.set_content(body)
	for filename, content in attachments:
		message.add_attachment(content, maintype="application", subtype="octet-stream", filename=filename)
	return InboundMail(message.as_bytes(policy=SMTP), account, append_to="Communication").process()


def _simulate_po(context, gateway, key):
	account = _mock_inbox(key)
	quote = context["quotes"][0]
	number = f"PO-{key}"
	xml = fixture("purchase_order.xml", key=key, quote=quote, start=today(), end=add_days(today(), 30))
	po = cxml_exchange.read_purchase_order(xml)
	assert po.number == number and po.buyer == BUYER
	body = f"PLACE ORDER | PO: {number}"
	profile = {"customer": context["customer"], "issuer": BUYER, "max_amount": "1000", "services": ["WGS_30X"]}
	with (patch.dict(frappe.conf, {"ngs_procurement_gateway_user": gateway,
			"ngs_verified_purchase_senders": {BUYER: profile}}), patch.object(frappe, "enqueue") as enqueue):
		partial = _receive_mime(account, "Synthetic PO without samples", body, key + "-partial", [("po.xml", xml)])
		frappe.set_user(gateway)
		assert procurement_mail.receive_verified_purchase_email(partial.name, BUYER)["status"] == "Needs samples"
		assert not frappe.db.get_value("NGS Quote", quote, "order")
		frappe.set_user("Administrator")
		email = _receive_mime(account, "Synthetic PO with samples", body, key + "-complete", [
			("purchase-order.xml", xml), ("sample_registration.csv", b"sample\nS-1\n")])
		queued = [call.kwargs for call in enqueue.call_args_list if call.args and call.args[0] == stage_purchase_email]
		assert len(queued) == 2 and queued[-1]["enqueue_after_commit"]
		authorization = stage_purchase_email(queued[-1]["file_name"])
		assert frappe.db.get_value(AUTH, authorization, "status") == "Pending"
		_rejected(frappe.PermissionError, procurement_mail.receive_verified_purchase_email, email.name, BUYER)
		frappe.set_user(gateway)
		_rejected(frappe.PermissionError, procurement_mail.receive_verified_purchase_email, email.name, "wrong@example.invalid")
		placed = procurement_mail.receive_verified_purchase_email(email.name, BUYER)
		assert placed.get("name"), placed
		assert procurement_mail.receive_verified_purchase_email(email.name, BUYER) == placed
		assert frappe.db.get_value(AUTH, authorization, "used_amount") == 399
	frappe.set_user("Administrator")
	order = frappe.get_doc("NGS Order", placed["name"])
	assert order.erpnext_sales_order and order.po_number == po.number and order.purchase_authorization == authorization
	return order, po, email.name


def _mock_ack(document, po, invoice, *, code):
	root = etree.fromstring(document)
	assert root.find("Request").get("deploymentMode") == "test"
	body = root.find("Request/InvoiceDetailRequest")
	assert body.find("InvoiceDetailRequestHeader").get("invoiceID") == invoice
	reference = body.find("InvoiceDetailOrder/InvoiceDetailOrderInfo/OrderReference")
	assert reference.get("orderID") == po.number
	assert reference.find("DocumentReference").get("payloadID") == po.payload != po.number
	line = body.find("InvoiceDetailOrder/InvoiceDetailServiceItem/InvoiceDetailServiceItemReference")
	assert line.get("lineNumber") == "10"
	assert body.findtext("InvoiceDetailSummary/NetAmount/Money") == "349.00"
	return ack(code), sha256(document).hexdigest()


def run_local_cxml(fixture_ids):
	_require_local()
	assert frappe.local.conf.pause_scheduler and frappe.conf.db_host == "db" and frappe.conf.db_name.startswith("qa_")
	frappe.set_user("Administrator")
	key = uuid4().hex[:10]
	context = prepare()
	fixture_ids["cxml_customer"] = context["customer"]
	_config(context, key)
	gateway = frappe.get_doc({"doctype": "User", "email": f"cxml-gateway-{key}@example.invalid",
		"first_name": "Synthetic CXML Gateway", "user_type": "System User", "send_welcome_email": 0,
		"roles": [{"role": "NGS Internal Staff"}, {"role": "Sales User"}]}).insert(ignore_permissions=True).name
	with patch.object(frappe, "sendmail", side_effect=AssertionError("Mail transport is disabled")) as sendmail:
		order, po, email = _simulate_po(context, gateway, key)
		fixture_ids.update(cxml_order=order.name, cxml_communication=email)
		_receive(order, f"CXML-{key}", [1], expected_samples=["S-1"])
		from ngs_hub.api.order_adjustments import adjust_order

		adjust_order(order.name, customer_discount_amount=50, reason="Synthetic cXML pilot discount")
		minted = invoicing.complete_order(order.name)
		invoice = minted["name"]
		fixture_ids["cxml_invoice"] = invoice
		assert minted["total_amount"] == 349
		assert frappe.db.get_value(AUTH, order.purchase_authorization, "used_amount") == 349
		first, second, third = (f"invoice-{key}-{idx}@example.invalid" for idx in range(1, 4))
		frappe.set_user(context["email"])
		_rejected(frappe.PermissionError, cxml_offline.prepare_local_invoice, invoice, first)
		frappe.set_user("Administrator")
		with patch.dict(frappe.conf, {"db_name": "not-the-isolated-database"}):
			_rejected(frappe.PermissionError, cxml_offline.prepare_local_invoice, invoice, first)
		for payload, code, expected in ((first, 460, "Rejected"), (second, 200, "Submitted"), (third, 201, "Submitted")):
			document = cxml_offline.prepare_local_invoice(invoice, payload)
			response, request_digest = _mock_ack(document, po, invoice, code=code)
			_rejected(cxml_exchange.CXMLValidationError, cxml_offline.record_local_ack,
				invoice, payload + ".mismatch", response, request_digest)
			history = cxml_offline.record_local_ack(invoice, payload, response, request_digest)
			assert history["status"] == expected
			assert cxml_offline.record_local_ack(invoice, payload, response, request_digest) == history
			assert not frappe.db.get_value("NGS Invoice", invoice, "delivery_succeeded_at")
			if code == 460:
				continue
			attempt = history["open_attempt"]

			def update(state, ref=payload):
				return fixture("status_update.xml", receipt=f"{payload}.{state}", day=today(),
					payload=ref, state=state, invoice=invoice)

			_rejected(cxml_exchange.CXMLValidationError, cxml_offline.record_local_status, invoice, attempt,
				update("reconciled", ref="some-other-submission"))
			for nonfinal in ("processing", "paid"):
				assert cxml_offline.record_local_status(invoice, attempt, update(nonfinal))["status"] == "Submitted"
				assert not frappe.db.get_value("NGS Invoice", invoice, "delivery_succeeded_at")
			state, result = ("rejected", "Rejected") if payload == second else ("reconciled", "Accepted")
			if state == "reconciled":
				service = order.items[0].service
				frappe.db.set_value("NGS Service Catalog", service, "service_code", f"offline-renamed-{key}")
			end = cxml_offline.record_local_status(invoice, attempt, update(state))
			assert end["status"] == result and cxml_offline.record_local_status(invoice, attempt, update(state)) == end
		assert [entry.event for entry in invoice_delivery.portal_history(invoice)["events"]] == [
			"Submitted", "Rejected", "Submitted", "Rejected", "Submitted", "Accepted"]
		assert frappe.db.get_value("NGS Invoice", invoice, "delivery_succeeded_at")
		assert not frappe.db.get_value("NGS Invoice", invoice, "email_sent_at")
		assert payment_reconciliation.invoice_allocated(invoice) == Decimal("0.00")
		sendmail.assert_not_called()
	return {"raw_mime": True, "gateway_and_replay": True, "standard_po_ceiling": "399.00",
		"po_committed": "349.00", "service_invoice": "349.00",
		"protocol_rejection_retried": True, "business_rejection_retried": True, "acked_not_accepted": True,
		"wrong_document_denied": True, "buyer_reconciled": True, "allocated": "0.00", "real_mail": 0}
