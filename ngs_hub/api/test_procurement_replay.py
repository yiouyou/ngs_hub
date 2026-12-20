"""Exercise both entry orders with different mailbox, portal and gateway identities."""

from unittest.mock import patch
from uuid import uuid4

import frappe

from ngs_hub.api import portal, procurement_mail as mail
from ngs_hub.api.purchase_authorization import AUTH, ORDER
from ngs_hub.api.test_cxml_offline_integration import BUYER, _receive_mime, _simulate_po
from ngs_hub.api.test_phase2_intake_integration import _rejected, _require_local
from ngs_hub.api.test_po_browser_fixture import prepare


def check_replay(context, gateway, key):
	user, customer = context["email"], context["customer"]
	first, second = context["quotes"]
	mail_first, _, message = _simulate_po(context, gateway, key)
	standard = mail_first.purchase_authorization
	frappe.set_user(user)
	assert portal.create_order({"quote": first, "purchase_authorization": standard})["name"] == mail_first.name
	blanket = context["blanket"]
	_rejected(frappe.ValidationError, portal.create_order, {"quote": first, "purchase_authorization": blanket})
	portal_bytes = f"sample\nweb-{key}\n".encode()
	form = frappe.get_doc({
		"doctype": "File", "file_name": f"{key}.csv", "content": portal_bytes, "is_private": 1,
	}).insert(ignore_permissions=True)
	placed = portal.create_order({
		"quote": second, "purchase_authorization": blanket,
		"sample_registration_form": form.file_url, "registration_id": form.name,
	})
	frappe.set_user("Administrator")
	auth = frappe.get_doc(AUTH, blanket)
	account = frappe.get_doc("Email Account", frappe.db.get_value("Communication", message, "email_account"))
	profile = {"customer": customer, "issuer": auth.issuer, "services": ["WGS_30X"]}
	with patch.dict(frappe.conf, {
		"ngs_procurement_gateway_user": gateway, "ngs_verified_purchase_senders": {BUYER: profile},
	}):
		repeat = _receive_mime(account, "Synthetic replay", f"PLACE ORDER | PO: {auth.po_number} | QUOTE: {second}",
			key + "-replay", [("sample_registration.csv", f"sample\nmail-{key}\n".encode())])
		name = mail._attachments(repeat)[0]
		source = frappe.get_doc("File", name)
		frappe.set_user(gateway)
		_rejected(frappe.PermissionError, mail.copy_registration, repeat, "", customer, name, source.file_url)
		_rejected(frappe.PermissionError, mail.copy_registration, repeat, BUYER, customer, name, form.file_url)
		_rejected(frappe.PermissionError, mail.copy_registration, repeat, BUYER, customer, form.name, form.file_url)
		_rejected(frappe.PermissionError, mail.copy_registration, repeat, BUYER, customer + "-other", name, source.file_url)
		for _ in range(2):
			assert mail.receive_verified_purchase_email(repeat.name, BUYER)["name"] == placed["name"]
		assert frappe.db.get_value("File", name, "attached_to_name") == repeat.name
		assert frappe.db.count("File", {"file_url": source.file_url}) == 1
	frappe.set_user("Administrator")
	for q, po, expected in [(first, standard, b"sample\nS-1\n"), (second, blanket, portal_bytes)]:
		assert frappe.db.count(ORDER, {"quote": q}) == 1
		order = frappe.get_doc(ORDER, frappe.db.get_value("NGS Quote", q, "order"))
		assert order.purchase_authorization == po and order.po_commitment == 399
		assert frappe.db.get_value(AUTH, po, "used_amount") == 399
		assert frappe.db.count("Sales Order", {"po_no": order.po_number}) == 1
		for dt, parent in [(ORDER, order.name), ("Sales Order", order.erpnext_sales_order)]:
			links = frappe.get_all("File", filters={"file_url": order.sample_registration_form,
				"attached_to_doctype": dt, "attached_to_name": parent, "is_private": 1}, pluck="name")
			assert len(links) == 1
			assert frappe.get_doc("File", links[0]).get_content(encodings=[]) == expected
	assert frappe.db.exists("File", {"attached_to_doctype": "Communication", "attached_to_name": message,
		"file_url": mail_first.sample_registration_form, "is_private": 1})
	return "PASS mail -> portal and portal -> mail, 2 sales orders, 2 commitments, private originals retained"


def run_local_replay():
	_require_local()
	assert frappe.are_emails_muted() and frappe.conf.pause_scheduler
	actor = frappe.session.user
	key = uuid4().hex[:10]
	try:
		frappe.set_user("Administrator")
		context = prepare()
		gateway = frappe.get_doc({"doctype": "User", "email": f"gateway-{key}@example.invalid",
			"first_name": "Synthetic Gateway", "user_type": "System User", "send_welcome_email": 0,
			"roles": [{"role": "NGS Internal Staff"}, {"role": "Sales User"}]}).insert().name
		with patch.object(frappe, "sendmail", side_effect=AssertionError("No real email")):
			return check_replay(context, gateway, key)
	finally:
		frappe.db.rollback()
		frappe.set_user(actor)
