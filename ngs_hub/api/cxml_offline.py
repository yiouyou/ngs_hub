"""Local-only cXML compatibility harness. There is no transport or whitelisted route."""

import json
import re
from decimal import Decimal
from hashlib import sha256
from urllib.parse import urlsplit

import frappe

from ngs_hub.api import cxml_exchange, invoice_delivery, invoicing
from ngs_hub.api.purchase_authorization import AUTH

EVIDENCE = "Offline cXML request SHA-256: "
ACK_EVIDENCE = re.compile(rf"{EVIDENCE}[0-9a-f]{{64}}; protocol=2[0-9]{{2}}; receipt SHA-256: [0-9a-f]{{64}}")


def _scope(invoice_name):
	if (frappe.local.site != "v16.localhost" or not frappe.conf.get("mute_emails")
			or not frappe.conf.get("pause_scheduler") or frappe.conf.db_host != "db"
			or frappe.conf.db_name not in {"qa_clean", "qa_upgrade"}):
		raise frappe.PermissionError("Offline cXML requires an isolated, muted v16.localhost bench")
	invoicing.require_invoice_staff()
	invoice, order = invoicing._invoice_access(invoice_name, "write", lock=True)
	address = frappe.db.get_value("NGS Customer", invoice.customer, "email") or ""
	host = urlsplit(invoice.customer_portal_url or "").hostname or ""
	if not address.endswith("@example.invalid") or not (host == "example.invalid" or host.endswith(".example.invalid")):
		raise frappe.PermissionError("Offline cXML requires a synthetic customer and portal")
	if invoice.invoice_delivery_method != "Portal" or invoice.status != "Issued" or invoice.active_order != order.name:
		raise frappe.ValidationError("Offline cXML requires an active Portal-only invoice")
	if not order.purchase_authorization or invoice.currency != "USD":
		raise frappe.ValidationError("Offline cXML requires a USD purchase authorization")
	auth = frappe.get_doc(AUTH, order.purchase_authorization)
	if (auth.kind != "Standard" or auth.customer != invoice.customer or auth.quote != order.quote
			or auth.po_number != invoice.po_number or auth.currency != invoice.currency):
		raise frappe.ValidationError("Invoice has no matching standard PO")
	file = frappe.get_doc("File", auth.source_file)
	if not file.is_private or not (file.file_name or "").lower().endswith((".xml", ".cxml")):
		raise frappe.ValidationError("The original private cXML PO is required")
	po = cxml_exchange.read_purchase_order(file.get_content(encodings=()))
	if po.number != invoice.po_number or po.total != Decimal(str(auth.ceiling)):
		raise frappe.ValidationError("The original cXML PO does not match authorization")
	invoicing._stored_pdf(invoice)
	return invoice, po


def prepare_local_invoice(invoice_name, payload):
	invoice, po = _scope(invoice_name)
	items = []
	for row in json.loads(invoice.items_snapshot):
		part = frappe.db.get_value("NGS Service Catalog", row["service"], "service_code") if row["service"] else None
		items.append((part, row["description"], *(format(Decimal(row[key]), "f")
			for key in ("quantity", "unit_price", "amount"))))
	return cxml_exchange.build_invoice(po, invoice.name, invoice.issue_date, payload, items,
		invoice.total_amount, invoice.customer_discount_amount or 0)


def record_local_ack(invoice_name, payload, response, acknowledged_sha256):
	code = cxml_exchange.read_ack(response)
	document = prepare_local_invoice(invoice_name, payload)
	digest = sha256(document).hexdigest()
	if acknowledged_sha256 != digest:
		raise cxml_exchange.CXMLValidationError("Mock acknowledgment does not belong to this request")
	notes = f"{EVIDENCE}{digest}; protocol={code}; receipt SHA-256: {sha256(response).hexdigest()}"
	submission = invoice_delivery.record_portal_submission(invoice_name, payload, notes)
	if 200 <= code < 300:
		return submission
	attempt = invoice_delivery._event_name(invoice_name, "submission", payload)
	return invoice_delivery.record_portal_decision(invoice_name, attempt, "Rejected", f"cxml-status-{code}",
		f"Mock buyer rejected the cXML transaction with protocol status {code}.")


def record_local_status(invoice_name, attempt, response):
	invoice, po = _scope(invoice_name)
	events = invoice_delivery._events(invoice_name, lock=True)
	submission = next((event for event in events if event.name == attempt and event.event == "Submitted"), None)
	if not submission or not ACK_EVIDENCE.fullmatch(submission.notes or ""):
		raise frappe.ValidationError("The submission is not the acknowledged cXML document")
	receipt, state = cxml_exchange.read_invoice_status(response, po=po, submission=submission.receipt,
		invoice_id=invoice.name)
	if state not in ("reconciled", "rejected"):
		return {**invoice_delivery._summary(events), "buyer_status": state}
	decision = {"reconciled": "Accepted", "rejected": "Rejected"}[state]
	notes = f"Mock buyer status: {state}; receipt SHA-256: {sha256(response).hexdigest()}"
	return invoice_delivery.record_portal_decision(invoice_name, attempt, decision, receipt, notes)
