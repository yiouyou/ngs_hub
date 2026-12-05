"""Local bench test of real attachments and simulated authenticated ingress."""

from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.utils import add_days, today
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from ngs_hub.api import portal, procurement_mail as mail
from ngs_hub.api.purchase_authorization import AUTH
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


def run_smoke_test():
	assert frappe.local.site == "v16.localhost" and frappe.conf.get("mute_emails")
	pdf_po = mail.parse_attachment("purchase.pdf", _pdf("PO Number: 0000123"))
	pdf_quote = mail.parse_attachment("quotation.pdf", _pdf("Quote Number: 0012345"))
	assert pdf_po["is_po"] and pdf_po["po"] == "0000123"
	assert not pdf_quote["is_po"] and pdf_quote["quotes"] == ["0012345"]
	suffix = uuid4().hex[:9]
	customer, buyer = f"PO-MAIL-LAB-{suffix}", f"buyer-{suffix}@example.invalid"
	quote_id, po = f"QTE-MAIL-{suffix}", f"000-{suffix}"
	frappe.db.savepoint("purchase_mail_test")
	try:
		for doctype, data in (
			("NGS Customer", {"name": customer, "full_name": "Synthetic procurement lab"}),
			("NGS Quote", {"name": quote_id, "customer": customer, "status": "Draft"}),
			("NGS Quote Item", {"name": f"ROW-{suffix}", "parent": quote_id, "parenttype": "NGS Quote",
				"parentfield": "items", "service": "WGS_30X", "project_type": "WGS", "sample_type": "DNA",
				"unit_price": 399, "amount": 399, "quantity": 1, "idx": 1}),
		):
			frappe.get_doc({"doctype": doctype, **data}).db_insert()

		email = frappe.get_doc({
			"doctype": "Communication", "name": f"PO-MAIL-{suffix}", "subject": f"Purchase order - Quote Number: {quote_id}",
			"content": "Attached for framework registration only", "sender": buyer,
			"communication_medium": "Email", "sent_or_received": "Received",
		})
		email.db_insert()
		content = f"""<cXML><Request><OrderRequest>
			<OrderRequestHeader orderID="{po}" type="new">
			<Total><Money currency="USD">1000.00</Money></Total>
			<Extrinsic name="POType">Blanket</Extrinsic>
			<Extrinsic name="ValidFrom">{today()}</Extrinsic><Extrinsic name="ValidUntil">{add_days(today(), 30)}</Extrinsic>
			</OrderRequestHeader><ItemOut><ItemID><SupplierPartID>WGS_30X</SupplierPartID></ItemID></ItemOut>
			</OrderRequest></Request></cXML>"""
		def attachment(name, data):
			return frappe.get_doc({"doctype": "File", "file_name": name, "content": data,
				"is_private": 1, "attached_to_doctype": "Communication", "attached_to_name": email.name,
			}).insert(ignore_permissions=True)

		with (patch.dict(frappe.conf, {"ngs_verified_purchase_senders": {buyer: {
				"customer": customer, "issuer": f"BUYER-{suffix}", "max_amount": "2000",
				"services": ["WGS_30X"]}}}),
			patch.object(mail, "is_purchase_mail", return_value=True),
			patch.object(frappe, "enqueue"),
			patch.object(portal, "notify_order_created") as notify,
			patch.object(ngs_order, "sync_ngs_order_to_sales_order"),
			patch.object(ngs_order, "sync_ngs_order_to_frappe_crm_deal")):
			file = attachment("framework.cxml", content)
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
			result = mail.apply_verified_purchase(email, buyer)
			assert result == {"status": "Registered", "authorization": pending}
			assert not frappe.db.get_value("NGS Quote", quote_id, "order")
			assert not frappe.db.get_value(AUTH, pending, "used_amount")
			email.content = f"PLACE ORDER | PO: {po}"
			assert mail.apply_verified_purchase(email, buyer)["status"] == "Needs samples"
			sample = attachment("sample_registration.csv", "sample\nqa-1\n")
			email.subject = f"Quote Number: {quote_id} Quote Number: QTE-OTHER"
			assert mail.apply_verified_purchase(email, buyer)["status"] == "Needs review"
			email.subject = f"Quote Number: {quote_id}"
			result = mail.apply_verified_purchase(email, buyer)
			assert frappe.db.get_value("NGS Order", result["name"], "po_number") == po
			assert frappe.db.get_value(AUTH, pending, "used_amount") == 399
			assert mail.apply_verified_purchase(email, buyer) == result
			assert frappe.db.get_value("File", sample.name, "attached_to_doctype") == "Communication"
			notify.assert_called_once()
		return {"pdf_po_and_quote": True, "candidate": "Pending", "spoof_blocked": True, "gateway_required": True,
			"auto_registration": True, "registration_committed_zero": True, "sample_gate": True,
			"conflict_blocked": True, "explicit_order": True, "replay_committed_once": True}
	finally:
		frappe.db.rollback(save_point="purchase_mail_test")
