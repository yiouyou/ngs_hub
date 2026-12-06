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
		reads_item = {field: value for field, value in item.items() if field != "million_reads_per_sample"}
		reads_tag = f"QA explicit reads {key}"
		for reads in (0, "0", -1, False, True, "NaN", "Infinity"):
			_rejected(frappe.ValidationError, portal.create_quote, {
				"items": [reads_item | {"million_reads_per_sample": reads}], "custom_project_description": reads_tag,
			})
		assert not frappe.db.exists("NGS Quote", {"custom_project_description": reads_tag})
		for overrides, expected in (({}, 1), ({"million_reads_per_sample": None}, 1), ({"million_reads_per_sample": 201}, 201)):
			saved = portal.create_quote({"items": [reads_item | overrides]})["name"]
			assert frappe.get_doc("NGS Quote", saved).items[0].million_reads_per_sample == expected
		onsite = {"project_type": "10x 3' Transcriptome", "sample_type": "Fresh Cells", "onsite_service": 1}
		for address, expected_status, fee in (
			("", "Pending", 0),
			("   ", "Pending", 0),
			("100 Synthetic Street, NY 10001", "Pending", 0),
			("100 Synthetic Street, MA 02101", "Draft", portal.get_service_price("ONSITE_SERVICE")),
		):
			onsite_quote = portal.create_quote({
				"items": [onsite | {"onsite_location": "Massachusetts", "onsite_address": address}],
			})
			assert onsite_quote["status"] == expected_status
			assert onsite_quote["total_amount"] == portal.get_service_price("10X_3_TRANSCRIPTOME") + fee
		wgs = {"service": "WGS_30X", "project_type": "WGS", "sample_type": "DNA", "quantity": 1}
		depth_tag = f"QA coverage {key}"
		for depth in (0, "0", "0x", -1, 61, False):
			_rejected(frappe.ValidationError, portal.create_quote, {
				"items": [wgs | {"read_depth": depth}], "custom_project_description": depth_tag,
			})
		assert not frappe.db.exists("NGS Quote", {"custom_project_description": depth_tag})
		for overrides, expected in (({}, "30x"), ({"read_depth": 1}, "1x"), ({"read_depth": 60}, "60x")):
			saved = portal.create_quote({"items": [wgs | overrides]})["name"]
			assert frappe.get_doc("NGS Quote", saved).items[0].read_depth == expected
		quote_input = {"custom_project_description": f"QA replay {key}", "items": [wgs]}
		request_key = uuid4()
		first = portal.create_quote(quote_input, request_key=str(request_key))
		assert portal.create_quote(quote_input, request_key=request_key.hex) == first
		_rejected(frappe.ValidationError, portal.create_quote,
			quote_input | {"items": [wgs | {"read_depth": 40}]}, request_key=request_key.hex)
		_rejected(frappe.ValidationError, portal.create_quote, quote_input, request_key="not-a-uuid")
		second = portal.create_quote(quote_input, request_key=uuid4().hex)
		assert first["name"] != second["name"]
		assert frappe.db.count("NGS Quote", {"custom_project_description": quote_input["custom_project_description"]}) == 2
		frappe.set_user("Administrator")
		other = prepare()
		frappe.set_user(other["email"])
		other_result = portal.create_quote(quote_input, request_key=request_key.hex)
		assert other_result["name"] not in (first["name"], second["name"])
		assert frappe.db.get_value("NGS Quote", other_result["name"], "customer") == other["customer"]
		# Simulate a historical import correcting a quote's customer without changing the request metadata.
		frappe.set_user("Administrator")
		frappe.db.set_value("NGS Quote", first["name"], "customer", other["customer"])
		frappe.set_user(client["email"])
		_rejected(frappe.PermissionError, portal.create_quote, quote_input, request_key=request_key.hex)
		print("P-01: portal original authorized narrowly; customer and unrelated File denied")
		print("C-10: invalid quantities rejected; omitted and valid values preserved")
		print("C-09: explicit zero and out-of-range WGS coverage rejected; omitted, 1x and 60x preserved")
		print("C-09: explicit invalid Reads rejected; omitted and valid Reads preserved")
		print("C-09: on-site fees apply only with a consistent address")
		print("R-05: identical keyed quote replay reused; changed payload and outdated customer denied; distinct submissions independent")
	finally:
		frappe.db.rollback(save_point="acceptance_fixes")
		frappe.local.response = response
		frappe.set_user(actor)
