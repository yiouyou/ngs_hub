"""Synthetic identifiers and placeholder files only; never contacts a LIMS."""

from unittest.mock import patch

import frappe
from frappe.core.doctype.file.utils import find_file_by_url
from frappe.model.rename_doc import rename_doc

from ngs_hub.api import lims_handoff, portal, project_qc, sample_intake, shipments
from ngs_hub.api.test_phase2_intake_integration import _qc, _receive, _rejected, _require_local, _setup
from ngs_hub.api.test_shipments_integration import _terms


def _project(context, name):
	frappe.set_user(context["email"])
	return next(row for row in portal.get_portal_context(name)["projects"] if row["name"] == name)


def _entry(order, stable_key):
	return next(row for row in lims_handoff.offline_manifest(order.name)["samples"] if row["sample_key"] == stable_key)


def _run(identifiers):
	context, order, key = _setup(second_line=True)
	identifiers["customer"] = context["customer"]
	identifiers["order"] = order.name
	first = _receive(order, "LIMS-" + key, [1, 2], expected_samples=["S-1", "S-2"])
	by_label = {frappe.db.get_value("NGS Sample Info", name, "intake_sample_id"): name for name in first["samples"]}
	sample = by_label["S-1"]
	stable_key = frappe.db.get_value("NGS Sample Info", sample, "intake_sample_key")
	sibling = sample_intake.confirm_receipt(order.name, order.items[1].name, "SIBLING-" + key, [{"id": "S-1"}])
	sibling_key = frappe.db.get_value("NGS Sample Info", sibling["samples"][0], "intake_sample_key")
	assert sibling["project"] != first["project"] and sibling_key != stable_key
	qc = _qc(context, first, sample, key, report=True)
	other_qc = _qc(context, first, by_label["S-2"], key)
	entry = _entry(order, stable_key)
	assert entry["receipt"] == first["transfer"] and entry["label"] == "S-1" and not entry["published_qc"]
	_rejected(frappe.ValidationError, lims_handoff.publish_mock_deliverable, stable_key, "dna", qc, "Batch-one")
	project_qc.publish_library_qc("dna", qc)
	project_qc.publish_library_qc("dna", other_qc)
	_rejected(frappe.ValidationError, lims_handoff.publish_mock_deliverable, stable_key, "dna", other_qc, "Batch-one")
	assert _entry(order, stable_key)["published_qc"] == [{"type": "dna", "record": qc, "status": "PASS"}]

	with patch.dict(frappe.conf, {"ngs_enable_mock_lims": 0}):
		_rejected(frappe.PermissionError, lims_handoff.publish_mock_deliverable, stable_key, "dna", qc, "Batch-one")
	result = lims_handoff.publish_mock_deliverable(stable_key, "dna", qc, "Batch-one")
	assert lims_handoff.publish_mock_deliverable(stable_key, "dna", qc, "Batch-one") == result
	assert frappe.db.count(lims_handoff.DELIVERABLE, {"sample_key": stable_key}) == 1
	row = frappe.get_doc(lims_handoff.DELIVERABLE, frappe.db.get_value(lims_handoff.DELIVERABLE, {"sample_key": stable_key}))
	assert not _entry(order, sibling_key)["deliverable_references"]
	identifiers["deliverable"] = row.name
	url = row.artifact_url
	assert url.startswith("/private/files/") and url not in str(result)
	spoof = f"SIMULATION ONLY\nSample key: {stable_key}\nDeliverable: Preexisting duplicate\n".encode()
	prior = frappe.get_doc({"doctype": "File", "file_name": "Existing-private.txt", "content": spoof,
		"is_private": 1, "attached_to_doctype": "NGS Project", "attached_to_name": first["project"]}).insert(ignore_permissions=True)
	_rejected(frappe.ValidationError, lims_handoff.publish_mock_deliverable, stable_key, "dna", qc, "Preexisting duplicate")
	assert frappe.db.count(lims_handoff.DELIVERABLE, {"sample_key": stable_key}) == 1
	assert frappe.get_doc("File", prior.name).get_content(encodings=()) == spoof
	_rejected(frappe.PermissionError, frappe.get_doc({"doctype": "File", "file_name": "Alias.txt",
		"file_url": url, "is_private": 1, "attached_to_doctype": "NGS Project", "attached_to_name": first["project"]}).insert,
		ignore_permissions=True)

	view = _project(context, first["project"])
	selected = next(row for batch in view["batches"] for row in batch["samples"] if row["name"] == sample)
	assert "sample_key" not in selected
	assert selected["deliverables"] == [result] and selected["results"][0]["name"] == qc
	_rejected(frappe.PermissionError, lims_handoff.publish_mock_deliverable, stable_key, "dna", qc, "Batch-two")
	_rejected(frappe.PermissionError, lims_handoff.download_deliverable, ["like", "DRV-%"])
	assert not find_file_by_url(url) and not find_file_by_url(url, name=row.artifact_file)
	lims_handoff.download_deliverable(row.name)
	assert b"SIMULATION ONLY" in frappe.local.response.filecontent and stable_key.encode() in frappe.local.response.filecontent
	frappe.set_user("Guest")
	_rejected(frappe.PermissionError, lims_handoff.download_deliverable, row.name)

	frappe.set_user("Administrator")
	other, other_order, _ = _setup()
	identifiers["other_customer"] = other["customer"]
	other_received = _receive(other_order, "OTHER-" + key, [1])
	other_stable = frappe.db.get_value("NGS Sample Info", other_received["samples"][0], "intake_sample_key")
	assert other_stable != stable_key and _entry(other_order, other_stable)["label"] == "S-1"
	assert not _entry(other_order, other_stable)["deliverable_references"]
	frappe.set_user(other["email"])
	_rejected(frappe.PermissionError, lims_handoff.download_deliverable, row.name)
	assert not find_file_by_url(url)

	frappe.set_user("Administrator")
	for field, invalid, restore in (("attached_to_name", other_received["project"], row.name), ("is_private", 0, 1)):
		frappe.db.set_value("File", row.artifact_file, field, invalid)
		frappe.set_user(context["email"])
		_rejected(frappe.PermissionError, lims_handoff.download_deliverable, row.name)
		frappe.set_user("Administrator")
		frappe.db.set_value("File", row.artifact_file, field, restore)
	frappe.db.set_value(lims_handoff.DELIVERABLE, row.name, "artifact_sha256", "X" * 64)
	frappe.set_user(context["email"])
	_rejected(frappe.PermissionError, lims_handoff.download_deliverable, row.name)
	frappe.set_user("Administrator")
	frappe.db.set_value(lims_handoff.DELIVERABLE, row.name, "artifact_sha256", row.artifact_sha256)
	frappe.db.set_value("NGS Order", order.name, "status", "Cancelled")
	view = _project(context, first["project"])
	selected = next(row for batch in view["batches"] for row in batch["samples"] if row["name"] == sample)
	assert not selected["deliverables"]
	_rejected(frappe.PermissionError, lims_handoff.download_deliverable, row.name)
	frappe.set_user("Administrator")
	frappe.db.set_value("NGS Order", order.name, "status", order.status)

	void = shipments.create_shipment(order.name, "VOID-" + key, "Return", [sample])["name"]
	shipments.void_label(void)
	assert not _entry(order, stable_key)["return_shipments"]
	name = shipments.create_shipment(order.name, "RETURN-" + key, "Return", [sample])["name"]
	identifiers["shipment"] = name
	frappe.db.set_value(shipments.SHIPMENT, name, "return_sample_keys", None)
	_terms(name)
	shipments.issue_label(name)
	_rejected(frappe.ValidationError, shipments.confirm_dispatch, name, 40)
	assert not _entry(order, stable_key)["return_shipments"]
	renamed = rename_doc("NGS Sample Info", sample, f"LIMS-RENAMED-{key}", rebuild_search=False)
	assert renamed != sample and frappe.db.get_value("NGS Sample Info", renamed, "intake_sample_key") == stable_key
	other_key = frappe.db.get_value("NGS Sample Info", by_label["S-2"], "intake_sample_key")
	rename_doc("NGS Sample Info", by_label["S-2"], sample, rebuild_search=False)
	assert not _entry(order, other_key)["return_shipments"]
	shipments.confirm_legacy_return_samples(name, [renamed], "Synthetic staff confirmed the original receipt and package")
	assert stable_key in frappe.db.get_value(shipments.SHIPMENT, name, "return_sample_keys")
	assert frappe.db.exists("Comment", {"reference_doctype": shipments.SHIPMENT, "reference_name": name,
		"content": ("like", "%confirmed the original receipt%")})
	assert shipments.create_shipment(order.name, "RETURN-" + key, "Return", [renamed])["name"] == name
	assert _entry(order, stable_key)["return_shipments"][0]["status"] == "Reserved"
	_rejected(frappe.ValidationError, shipments.create_shipment, order.name, "SECOND-" + key, "Return", [renamed])
	assert shipments.confirm_dispatch(name, 40)["shipping_charge"] == 42
	entry = _entry(order, stable_key)
	assert entry["deliverable_references"] == ["Batch-one"] and entry["published_qc"][0]["record"] == qc
	assert entry["return_shipments"] == [{"reference": "RETURN-" + key, "status": "Dispatched"}]
	view = _project(context, first["project"])
	selected = next(row for batch in view["batches"] for row in batch["samples"] if row["name"] == renamed)
	assert selected["return_shipment"]["status"] == "Dispatched" and selected["return_locked"]
	lims_handoff.download_deliverable(row.name)
	assert stable_key.encode() in frappe.local.response.filecontent
	return {"stable_sample_through_receipt_qc_release_and_return": True, "rename_and_legacy_shipment": True,
		"same_label_different_project_distinct": True, "release_replay": True, "guest_and_other_tenant_denied": True,
		"direct_file_and_alias_denied": True, "preexisting_shared_blob_denied": True, "cancelled_project_release_hidden": True,
		"invalid_attachment_and_hash_denied": True, "voided_return_excluded": True, "legacy_name_reuse_not_guessed": True}


def run_local_lims_handoff():
	_require_local()
	assert frappe.conf.pause_scheduler and frappe.conf.db_host == "db" and frappe.conf.db_name in {"qa_clean", "qa_upgrade"}
	actor, identifiers = frappe.session.user, {}
	try:
		frappe.set_user("Administrator")
		with (patch.dict(frappe.conf, {"ngs_enable_mock_lims": 1, "ngs_enable_mock_shipping": 1}),
				patch.object(frappe.db, "commit", side_effect=AssertionError("LIMS test must not commit"))):
			result = _run(identifiers)
	finally:
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.set_user(actor)
	for key, doctype in {"customer": "NGS Customer", "order": "NGS Order", "other_customer": "NGS Customer",
			"deliverable": lims_handoff.DELIVERABLE, "shipment": shipments.SHIPMENT}.items():
		assert not frappe.db.exists(doctype, identifiers[key])
	assert not frappe.db.count("Email Queue")
	return {**result, "rollback_verified": True, "email_queue_rows": 0}
