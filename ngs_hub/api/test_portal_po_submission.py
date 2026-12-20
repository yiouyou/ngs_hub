"""Local-only regression: independent registration drafts and PO review."""

from uuid import uuid4

import frappe
from frappe.utils import add_days, today

from ngs_hub.api import portal
from ngs_hub.api.purchase_authorization import AUTH, SUBMISSION, saved_registration
from ngs_hub.api.test_acceptance_fixes import _input_file
from ngs_hub.api.test_phase2_intake_integration import _rejected, _require_local
from ngs_hub.api.test_po_browser_fixture import prepare


def run_local_regression():
	_require_local()
	actor = frappe.session.user
	frappe.db.savepoint("po_submission")
	try:
		frappe.set_user("Administrator")
		client, other = prepare(), prepare()
		first, second = client["quotes"]
		frappe.set_user(client["email"])
		key = uuid4().hex[:12]
		source = _input_file(key + ".xml", f"<Order>{key}</Order>")
		reg = _input_file(key + ".csv", f"sample\n{key}\n")
		alternate = _input_file(key + "-2.csv", f"sample\n{key}-2\n")
		payload = {"quote": first, "po_file": source.file_url, "purchase_document_kind": "Blanket",
			"sample_registration_form": reg.file_url, "notes": "First quote only"}
		_rejected(frappe.ValidationError, portal.create_order, payload | {"sample_registration_form": source.file_url})
		assert not frappe.db.exists(AUTH, {"source_file": source.name})
		result = portal.create_order(payload)
		auth = result["authorization"]
		assert result["registration"] == reg.file_name and not result["existing"]
		replay = portal.create_order(payload | {"sample_registration_form": alternate.file_url})
		assert replay["existing"] and replay["authorization"] == auth and replay["registration"] == reg.file_name
		assert frappe.db.count(SUBMISSION, {"authorization": auth}) == 1
		assert not frappe.db.get_value("NGS Quote", first, "order")
		assert not frappe.db.get_value(AUTH, auth, "used_amount")
		_rejected(frappe.ValidationError, saved_registration, client["customer"], second, auth)
		_rejected(frappe.ValidationError, saved_registration, client["customer"], first, client["blanket"])
		frappe.set_user(other["email"])
		assert not portal.get_portal_context()["po_reviews"]
		_rejected(frappe.PermissionError, portal.create_order, payload)
		_rejected(frappe.PermissionError, portal.create_order, payload | {"quote": other["quotes"][0]})
		_rejected(frappe.ValidationError, saved_registration, client["customer"], first, auth)
		frappe.set_user(client["email"])
		second_payload = payload | {"quote": second, "sample_registration_form": None, "notes": "Second"}
		assert portal.create_order(second_payload)["authorization"] == auth
		assert portal.create_order(second_payload | {"sample_registration_form": alternate.file_url})["existing"]
		assert frappe.db.count(SUBMISSION, {"authorization": auth}) == 2
		rows = {r["quote"]: r for r in portal.get_portal_context()["po_reviews"]}
		assert rows[first]["notes"] == "First quote only" and rows[second]["registration"] == alternate.file_name
		assert rows[first]["status"] == "Pending" and "source_file" not in rows[first]
		frappe.set_user("Administrator")
		doc = frappe.get_doc(AUTH, auth)
		doc.update({"status": "Active", "issuer": key, "po_number": key, "valid_from": today(),
			"valid_until": add_days(today(), 7), "ceiling": 900, "currency": "USD",
			"review_notes": "Synthetic local regression", "authorized_services": "WGS_30X"})
		doc.save()
		frappe.set_user(client["email"])
		_rejected(frappe.ValidationError, portal.create_order, payload)
		for quote, file in ((first, reg), (second, alternate)):
			order_payload = {"quote": quote, "purchase_authorization": auth}
			order = portal.create_order(order_payload)["name"]
			assert portal.create_order(order_payload)["name"] == order
			assert frappe.db.get_value("File", file.name, "attached_to_name") == order
		assert frappe.db.get_value(AUTH, auth, "used_amount") == 798
		return "PASS: replay, access, two quotes, one blanket, two forms, two charges"
	finally:
		frappe.set_user(actor)
		frappe.db.rollback(save_point="po_submission")
