"""Synthetic Website User fixtures for a muted, local v16 site."""

import secrets

import frappe
from frappe.utils import add_days, today


def prepare(*, queue_mail=False):
	if frappe.local.site != "v16.localhost" or not frappe.conf.get("mute_emails"):
		raise RuntimeError("Requires the muted v16.localhost site")
	token = secrets.token_hex(4)
	# Frappe discards .invalid recipients before building a queue entry.
	email = f"po-qa-{token}@example.{'test' if queue_mail else 'invalid'}"
	password = secrets.token_urlsafe(21) + "X8!"
	user = frappe.get_doc({
		"doctype": "User", "email": email, "first_name": "PO Browser QA",
		"user_type": "Website User", "send_welcome_email": 0, "new_password": password,
		"roles": [{"role": "NGS External Customer"}],
	}).insert(ignore_permissions=True)
	assert user.user_type == "Website User"
	customer = f"PO-QA-{token}"
	frappe.get_doc({
		"doctype": "NGS Customer", "name": customer, "customer_id": customer,
		"email": email, "full_name": "PO Browser QA", "organization": "Synthetic laboratory",
	}).db_insert()
	service = frappe.db.get_value("NGS Service Catalog", {"service_code": "WGS_30X"}, "name")
	assert service
	quotes = []
	for i in range(2):
		quote = f"QTE-QA-{token}-{i}"
		frappe.get_doc({"doctype": "NGS Quote", "name": quote, "quote_id": quote,
			"customer": customer, "status": "Draft"}).db_insert()
		frappe.get_doc({
			"doctype": "NGS Quote Item", "name": f"ROW-QA-{token}-{i}",
			"parent": quote, "parenttype": "NGS Quote", "parentfield": "items",
			"service": service, "project_type": "WGS", "sample_type": "DNA",
			"quantity": 1, "unit_price": 399, "amount": 399, "idx": 1,
		}).db_insert()
		quotes.append(quote)
	source = frappe.get_doc({"doctype": "File", "file_name": f"{token}-framework.xml", "is_private": 1,
		"content": "<cXML><Request/></cXML>"}).insert(ignore_permissions=True)
	blanket = frappe.get_doc({
		"doctype": "NGS Purchase Authorization", "kind": "Blanket", "status": "Active",
		"source_file": source.name, "customer": customer, "issuer": f"QA-{token}",
		"po_number": f"QA-PO-{token}", "valid_from": today(), "valid_until": add_days(today(), 10),
		"currency": "USD", "ceiling": 5000, "authorized_services": service,
		"review_notes": "Local browser test; no real purchasing authority.",
	}).insert(ignore_permissions=True)
	return {"email": email, "password": password, "quotes": quotes, "blanket": blanket.name, "customer": customer}


def inspect(customer, quotes, blanket):
	assert frappe.local.site == "v16.localhost" and frappe.conf.get("mute_emails")
	return {
		"po_upload": frappe.db.get_value("NGS Purchase Authorization",
			{"customer": customer, "quote": quotes[0]}, "status"),
		"first_order": frappe.db.get_value("NGS Quote", quotes[0], "order"),
		"blanket_upload": frappe.db.get_value("NGS Purchase Authorization",
			{"customer": customer, "kind": "Blanket", "status": "Pending"}, "status"),
		"second_order": frappe.db.get_value("NGS Quote", quotes[1], "order"),
		"committed": frappe.db.get_value("NGS Purchase Authorization", blanket, "used_amount"),
	}


def retire(email):
	assert frappe.local.site == "v16.localhost" and frappe.conf.get("mute_emails")
	assert email.startswith("po-qa-") and email.endswith("@example.invalid")
	frappe.db.set_value("User", email, "enabled", 0)
