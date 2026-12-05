"""Regression for private PO review and quote quantity handling."""

from uuid import uuid4

import frappe

from ngs_hub.api import portal
from ngs_hub.api.purchase_authorization import AUTH, download_po_original
from ngs_hub.api.test_phase2_intake_integration import _rejected, _require_local
from ngs_hub.api.test_po_browser_fixture import prepare


def _input_file(filename, body):
	return frappe.get_doc({
		"doctype": "File", "file_name": filename, "content": body, "is_private": 1,
	}).insert(ignore_permissions=True)


def run_local_acceptance():
	_require_local()
	assert frappe.conf.db_name in {"qa_clean", "qa_upgrade"} and frappe.conf.pause_scheduler
	actor = frappe.session.user
	response = frappe.local.response
	frappe.db.savepoint("acceptance_fixes")
	try:
		frappe.set_user("Administrator")
		key = uuid4().hex[:10]
		client = prepare()
		staff = frappe.get_doc({
			"doctype": "User", "email": f"qa-review-{key}@example.invalid", "first_name": "QA Reviewer",
			"send_welcome_email": 0, "user_type": "System User", "roles": [{"role": "NGS Internal Staff"}],
		}).insert(ignore_permissions=True).name
		frappe.set_user(client["email"])
		original_body = f"<SyntheticPO>{key}</SyntheticPO>"
		source = _input_file(f"qa-po-{key}.xml", original_body)
		staged = portal.create_order({"quote": client["quotes"][0], "po_file": source.file_url})
		name = staged["authorization"]
		assert staged["status"] == "PO pending verification"
		_rejected(frappe.PermissionError, download_po_original, name)

		frappe.set_user(staff)
		frappe.get_doc(AUTH, name).check_permission("read")
		_rejected(frappe.PermissionError, frappe.get_doc("File", source.name).check_permission, "read")
		frappe.local.response = frappe._dict()
		download_po_original(name)
		assert frappe.local.response.filecontent == original_body.encode()
		assert frappe.local.response.type == "download"

		# A changed File link does not inherit access to its contents from the PO.
		frappe.set_user(client["email"])
		unrelated = _input_file(f"other-{key}.xml", f"<DifferentDocument>{key}</DifferentDocument>")
		frappe.set_user(staff)
		doc = frappe.get_doc(AUTH, name)
		doc.source_file = unrelated.name
		doc.save()
		_rejected(frappe.PermissionError, download_po_original, name)

		frappe.set_user(client["email"])
		item = {"service": "SEQ_ONLY_1M_READS", "project_type": "Sequencing Only - 1M Reads",
			"sample_type": "Library", "million_reads_per_sample": 100}
		tag = f"QA quantity {key}"
		for quantity in (0, "0", -1, None, "", False, True, "NaN", "Infinity"):
			_rejected(frappe.ValidationError, portal.create_quote, {
				"items": [item | {"quantity": quantity}], "custom_project_description": tag,
			})
		assert not frappe.db.exists("NGS Quote", {"custom_project_description": tag})
		for overrides, expected in (({}, 1), ({"quantity": 2}, 2)):
			saved = portal.create_quote({"items": [item | overrides]})["name"]
			assert frappe.get_doc("NGS Quote", saved).items[0].quantity == expected
		print("P-01: portal original authorized narrowly; customer and unrelated File denied")
		print("C-10: invalid quantities rejected; omitted and valid values preserved")
	finally:
		frappe.db.rollback(save_point="acceptance_fixes")
		frappe.local.response = response
		frappe.set_user(actor)
