"""Local bench test of real attachments and simulated authenticated ingress."""

from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.utils import add_days, today
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from ngs_hub.api import portal, procurement_mail as mail
from ngs_hub.api.purchase_authorization import AUTH, identity_key
from ngs_hub.ngs_hub.doctype.ngs_order import ngs_order


def _pdf(line):
	writer = PdfWriter()
	page = writer.add_blank_page(612, 792)
	n = NameObject
	page[n("/Resources")] = DictionaryObject({n("/Font"): DictionaryObject({n("/F1"): DictionaryObject({
		n("/Type"): n("/Font"), n("/Subtype"): n("/Type1"), n("/BaseFont"): n("/Helvetica"),
	})})})
	stream = DecodedStreamObject()
	stream.set_data(f"BT /F1 12 Tf 36 740 Td ({line}) Tj ET".encode("ascii"))
	page.replace_contents(stream)
	output = BytesIO()
	writer.write(output)
	return output.getvalue()


def _email(name, buyer, subject, content):
	email = frappe.get_doc({
		"doctype": "Communication", "name": name, "subject": subject, "content": content, "sender": buyer,
		"communication_medium": "Email", "sent_or_received": "Received",
	})
	email.db_insert()
	return email


def _attachment(email, filename, content):
	return frappe.get_doc({"doctype": "File", "file_name": filename, "content": content,
		"is_private": 1, "attached_to_doctype": "Communication", "attached_to_name": email.name,
	}).insert(ignore_permissions=True)


def _quote(customer, name):
	frappe.get_doc({"doctype": "NGS Quote", "name": name, "customer": customer, "status": "Draft"}).db_insert()
	frappe.get_doc({"doctype": "NGS Quote Item", "name": f"ROW-{name}", "parent": name, "parenttype": "NGS Quote",
		"parentfield": "items", "service": "WGS_30X", "project_type": "WGS", "sample_type": "DNA",
		"unit_price": 399, "amount": 399, "quantity": 1, "idx": 1}).db_insert()


def _standard_original(customer, buyer, issuer, suffix):
	quote, po = f"QTE-STANDARD-{suffix}", f"S-{suffix}"
	_quote(customer, quote)
	# Simulate a staff-approved original, then require the same document in each order email.
	intake = _email(f"STANDARD-INTAKE-{suffix}", buyer, "Purchase order", "Original for manual approval")
	content = _pdf(f"PO Number: {po}")
	original = _attachment(intake, "standard-original.pdf", content)
	authorization = frappe.get_doc(AUTH, mail.stage_candidate(intake, original))
	authorization.update({"status": "Active", "customer": customer, "issuer": issuer, "quote": quote,
		"ceiling": 399, "valid_from": today(), "valid_until": add_days(today(), 30),
		"review_notes": "Synthetic staff approval"})
	authorization.save()

	body = f"PLACE ORDER | PO: {po} | QUOTE: {quote}"
	email = _email(f"STANDARD-MISSING-{suffix}", buyer, "Purchase order without original", body)
	_attachment(email, "sample_registration.csv", "sample\nstandard-1\n")
	_attachment(email, "quote-only.pdf", _pdf(f"Quote Number: {quote}"))
	assert mail.apply_verified_purchase(email, buyer) == {"status": "Needs review",
		"reason": "The original purchase order must accompany this email"}
	assert not frappe.db.get_value("NGS Quote", quote, "order")
	assert not frappe.db.get_value(AUTH, authorization.name, "used_amount")
	assert not frappe.db.exists(AUTH, {"source_email": email.name})

	changed = _email(f"STANDARD-CHANGED-{suffix}", buyer, "Replacement purchase order", body)
	_attachment(changed, "sample_registration.csv", "sample\nstandard-2\n")
	replacement = _attachment(changed, "standard-revised.pdf", _pdf(f"PO Number: {po} revised"))
	assert mail.apply_verified_purchase(changed, buyer)["reason"] == "PO attachment differs from approved version"
	assert mail.apply_verified_purchase(changed, buyer)["status"] == "Needs review"
	staged = frappe.get_all(AUTH, filters={"source_email": changed.name}, fields=["status", "source_file", "review_notes"])
	assert len(staged) == 1 and staged[0].status == "Pending" and staged[0].source_file == replacement.name
	assert quote in staged[0].review_notes
	assert frappe.db.get_value(AUTH, authorization.name, "source_file") == original.name
	assert not frappe.db.get_value("NGS Quote", quote, "order")
	assert not frappe.db.get_value(AUTH, authorization.name, "used_amount")

	valid = _email(f"STANDARD-ORIGINAL-{suffix}", buyer, "Purchase order with original", body)
	_attachment(valid, "sample_registration.csv", "sample\nstandard-3\n")
	copy = _attachment(valid, "standard-copy.pdf", content)
	assert copy.name != original.name and copy.content_hash == original.content_hash
	placed = mail.apply_verified_purchase(valid, buyer)
	assert frappe.db.get_value("NGS Order", placed["name"], "purchase_authorization") == authorization.name
	assert mail.apply_verified_purchase(valid, buyer) == placed
	assert mail.apply_verified_purchase(email, buyer)["status"] == "Needs review"
	assert frappe.db.get_value(AUTH, authorization.name, "used_amount") == 399


def run_smoke_test():
	assert frappe.local.site == "v16.localhost" and frappe.conf.get("mute_emails")
	pdf_po = mail.parse_attachment("purchase.pdf", _pdf("PO Number: 0000123"))
	pdf_quote = mail.parse_attachment("quotation.pdf", _pdf("Quote Number: 0012345"))
	assert pdf_po["is_po"] and pdf_po["po"] == "0000123"
	assert not pdf_quote["is_po"] and pdf_quote["quotes"] == ["0012345"]
	assert not mail.parse_attachment("blank.pdf", _pdf(""))
	suffix = uuid4().hex[:9]
	customer, buyer = f"PO-MAIL-LAB-{suffix}", f"buyer-{suffix}@example.invalid"
	quote_id, po = f"QTE-MAIL-{suffix}", f"000-{suffix}"
	issuer = f"BUYER-{suffix}"
	frappe.db.savepoint("purchase_mail_test")
	try:
		frappe.get_doc({"doctype": "NGS Customer", "name": customer, "full_name": "Synthetic procurement lab"}).db_insert()
		_quote(customer, quote_id)
		email = _email(f"PO-MAIL-{suffix}", buyer, "Blanket purchase order", "Please see attached.")
		content = f"""<cXML><Request><OrderRequest>
			<OrderRequestHeader orderID="{po}" type="new">
			<Total><Money currency="USD">1000.00</Money></Total>
			<Extrinsic name="POType">Blanket</Extrinsic>
			<Extrinsic name="ValidFrom">{today()}</Extrinsic><Extrinsic name="ValidUntil">{add_days(today(), 30)}</Extrinsic>
			</OrderRequestHeader><ItemOut><ItemID><SupplierPartID>WGS_30X</SupplierPartID></ItemID></ItemOut>
			</OrderRequest></Request></cXML>"""
		with (patch.dict(frappe.conf, {"ngs_verified_purchase_senders": {buyer: {
				"customer": customer, "issuer": issuer, "max_amount": "2000",
				"services": ["WGS_30X"]}}}),
			patch.object(mail, "is_purchase_mail", return_value=True),
			patch.object(frappe, "enqueue"),
			patch.object(portal, "notify_order_created") as notify,
			patch.object(ngs_order, "sync_ngs_order_to_sales_order"),
			patch.object(ngs_order, "sync_ngs_order_to_frappe_crm_deal")):
			file = _attachment(email, "framework.cxml", content)
			_attachment(email, "pricing-quote.pdf", _pdf(f"Quote Number: {quote_id}"))
			pending = mail.stage_candidate(email, file)
			assert frappe.db.get_value(AUTH, pending, "status") == "Pending"
			try:
				mail.apply_verified_purchase(email, "wrong@example.invalid")
			except frappe.PermissionError:
				pass
			else:
				raise AssertionError("Spoofed sender was accepted")
			assert frappe.db.get_value(AUTH, pending, "status") == "Pending"
			try:
				mail.receive_verified_purchase_email(email.name, buyer)
			except frappe.PermissionError:
				pass
			else:
				raise AssertionError("An unconfigured user gained gateway access")
			ambiguous = mail.apply_verified_purchase(email, buyer)
			assert ambiguous == {"status": "Needs review", "reason": "No explicit blanket registration or order instruction"}, ambiguous
			assert mail.apply_verified_purchase(email, buyer) == ambiguous
			review = frappe.get_doc(AUTH, pending)
			assert review.status == "Pending" and review.source_file == file.name and review.source_email == email.name
			assert "No explicit blanket registration" in review.review_notes and quote_id in review.review_notes
			assert not review.used_amount and not review.identity_key
			assert frappe.db.count(AUTH, {"source_email": email.name}) == 1
			email.content = f"PLACE ORDER | PO: {po}"
			_attachment(email, "sample_registration.csv", "sample\nqa-1\n")
			assert mail.apply_verified_purchase(email, buyer)["reason"] == "Blanket purchase order is not registered for use"
			assert not frappe.db.get_value("NGS Quote", quote_id, "order")
			assert not frappe.db.exists(AUTH, {"identity_key": identity_key(issuer, po)})

			for index, invalid in enumerate((content.replace("1000.00", "not-an-amount"),
				content.replace(str(today()), "2026-02-31"), content.replace('type="new"', 'type="update"'))):
				invalid_email = _email(f"REGISTER-INVALID-{index}-{suffix}", buyer, "Blanket purchase order",
					f"REGISTER BLANKET | PO: {po}")
				invalid_file = _attachment(invalid_email, "framework-invalid.cxml", invalid)
				assert mail.apply_verified_purchase(invalid_email, buyer)["status"] == "Needs review"
				assert frappe.db.get_value(AUTH, {"source_file": invalid_file.name}, "status") == "Pending"
			assert not frappe.db.exists(AUTH, {"identity_key": identity_key(issuer, po)})

			email.content = f"REGISTER BLANKET | PO: {po}"
			result = mail.apply_verified_purchase(email, buyer)
			assert result == {"status": "Registered", "authorization": pending}
			assert mail.apply_verified_purchase(email, buyer) == result
			terms = mail.read_terms(file)
			profile = mail._verified_profile(email, buyer)
			# Exercise the activation path after a competing callback has already activated the staged row.
			assert mail._activate_structured_po(email, file, terms, profile, None) == pending
			frappe.db.set_value(AUTH, pending, "status", "Revoked")
			assert mail._activate_structured_po(email, file, terms, profile, None) is None
			frappe.db.set_value(AUTH, pending, "status", "Active")
			assert frappe.db.get_value(AUTH, pending, "status") == "Active"
			assert not frappe.db.get_value(AUTH, pending, "quote")
			assert not frappe.db.get_value("NGS Quote", quote_id, "order")
			assert not frappe.db.get_value(AUTH, pending, "used_amount")
			order_email = _email(f"BLANKET-RELEASE-{suffix}", buyer, f"Quote Number: {quote_id}", f"PLACE ORDER | PO: {po}")
			assert mail.apply_verified_purchase(order_email, buyer)["status"] == "Needs samples"
			sample = _attachment(order_email, "sample_registration.csv", "sample\nqa-2\n")
			order_email.subject = f"Quote Number: {quote_id} Quote Number: QTE-OTHER"
			assert mail.apply_verified_purchase(order_email, buyer)["status"] == "Needs review"
			order_email.subject = f"Quote Number: {quote_id}"
			result = mail.apply_verified_purchase(order_email, buyer)
			assert frappe.db.get_value("NGS Order", result["name"], "po_number") == po
			assert frappe.db.get_value(AUTH, pending, "used_amount") == 399
			assert mail.apply_verified_purchase(order_email, buyer) == result
			assert frappe.db.get_value("File", sample.name, "attached_to_doctype") == "Communication"
			notify.assert_called_once()
			_standard_original(customer, buyer, issuer, suffix)
			assert notify.call_count == 2
		return {"pdf_po_and_quote": True, "candidate": "Pending", "spoof_blocked": True, "gateway_required": True,
			"auto_registration": True, "registration_committed_zero": True, "sample_gate": True,
			"conflict_blocked": True, "explicit_order": True, "replay_committed_once": True,
			"ambiguous_evidence_retained": True, "invalid_registration_blocked": True, "standard_original_required": True}
	finally:
		frappe.db.rollback(save_point="purchase_mail_test")
