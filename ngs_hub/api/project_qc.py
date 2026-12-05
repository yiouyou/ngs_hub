"""Customer progress and explicit, private library QC releases."""

import json
from collections import defaultdict
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.utils import now_datetime

from ngs_hub.api.sample_intake import PROJECT, SAMPLE, TRANSFER

LIBRARIES = {
	"dna": "NGS DNAseq Library Construction",
	"rna": "NGS RNAseq Library Construction",
	"singlecell": "NGS SingleCell Library Construction",
	"meta": "NGS Meta Library Construction",
}
ARTIFACTS = {"report": "qc_result", "figure": "qc_fig"}
CHECK_FIELDS = ["name", "customer", "project", "sample_transfer", "sample_info", "docstatus", "qc_status",
	"customer_qc_released_at", "qc_result", "qc_fig"]


def _portal_customer():
	if frappe.session.user == "Guest":
		frappe.throw(_("Login is required."), frappe.PermissionError)
	email = frappe.db.get_value("User", frappe.session.user, "email") or frappe.session.user
	matches = frappe.get_all("NGS Customer", filters={"email": email}, pluck="name", limit_page_length=2)
	return matches[0] if len(matches) == 1 else None


def _library_type(code):
	doctype = LIBRARIES.get(code)
	if not doctype:
		frappe.throw(_("Invalid library type."))
	return doctype


def _linked(library, sample, transfer, project):
	return bool(
		sample and transfer and project and all(doc.get("docstatus") != 2 for doc in (sample, transfer, project))
		and library.customer == sample.customer == transfer.customer == project.customer
		and library.sample_info == sample.name and sample.project == transfer.project == project.name
		and sample.sample_transfer == transfer.name
		and (not library.project or library.project == project.name)
		and (not library.sample_transfer or library.sample_transfer == transfer.name)
	)


def _lookup_library_links(library, *, for_update=False):
	sample = frappe.db.get_value(SAMPLE, library.sample_info,
		["name", "customer", "project", "sample_transfer", "docstatus", "sample_name", "intake_sample_id"],
		as_dict=True, for_update=for_update) if library.sample_info else None
	transfer = frappe.db.get_value(TRANSFER, sample.sample_transfer,
		["name", "customer", "project", "docstatus", "intake_batch_ref"],
		as_dict=True, for_update=for_update) if sample and sample.sample_transfer else None
	project = frappe.db.get_value(PROJECT, sample.project,
		["name", "customer", "docstatus", "intake_order", "intake_order_item"], as_dict=True,
		for_update=for_update) if sample and sample.project else None
	if project and project.intake_order and frappe.db.get_value(
		"NGS Order", project.intake_order, "customer", for_update=for_update,
	) != project.customer:
		project = None
	return sample, transfer, project


def _private_artifact(doctype, library, field):
	url = library.get(field)
	if not url or not url.startswith("/private/files/"):
		return None
	return frappe.db.get_value("File", {"file_url": url, "is_private": 1,
		"attached_to_doctype": doctype, "attached_to_name": library.name, "attached_to_field": field}, "name")


@frappe.whitelist(methods=["POST"])
def publish_library_qc(library_type, library_name):
	from ngs_hub.api.qc_notifications import record_release_notice

	if not {"NGS Internal Staff", "System Manager"}.intersection(frappe.get_roles()):
		frappe.throw(_("Only lab staff may publish QC."), frappe.PermissionError)
	doctype = _library_type(library_type)
	library = frappe.get_doc(doctype, library_name, for_update=True)
	library.check_permission("write")
	if library.docstatus != 1 or library.qc_status not in ("PASS", "FAIL"):
		frappe.throw(_("Only a submitted library with a final QC result can be released."))
	sample, transfer, project = _lookup_library_links(library)
	if not _linked(library, sample, transfer, project):
		frappe.throw(_("The customer, project, sample and receipt links do not agree."))
	if any(library.get(field) and not _private_artifact(doctype, library, field) for field in ARTIFACTS.values()):
		frappe.throw(_("Attach QC reports privately to their library fields before publishing."))
	released = library.get("customer_qc_released_at")
	if not released:
		released = now_datetime()
		frappe.db.set_value(doctype, library.name, {"customer_qc_released_at": released,
			"customer_qc_released_by": frappe.session.user})
		if library.qc_status == "PASS":
			record_release_notice(library_type, library, sample, transfer, project)
	return {"name": library.name, "released_at": released}


@frappe.whitelist()
def download_library_qc(library_type, library_name, artifact):
	doctype = _library_type(library_type)
	field = ARTIFACTS.get(artifact)
	customer = _portal_customer()
	library = frappe.db.get_value(doctype, library_name, CHECK_FIELDS, as_dict=True)
	if not field or not customer or not library or library.customer != customer or library.docstatus != 1 or (
			not library.customer_qc_released_at or library.qc_status not in ("PASS", "FAIL")
			or not _linked(library, *_lookup_library_links(library))):
		frappe.throw(_("QC result unavailable."), frappe.PermissionError)
	name = _private_artifact(doctype, library, field)
	if not name:
		frappe.throw(_("QC result unavailable."), frappe.PermissionError)
	file = frappe.get_doc("File", name)
	content = file.get_content()
	frappe.local.response.filename = file.file_name
	frappe.local.response.filecontent = content.encode("utf-8") if isinstance(content, str) else content
	frappe.local.response.type = "download"


def _sample_qc_status(results, has_incomplete_library):
	"""A released FAIL wins, even when another linked library is pending or passed.

	PASS requires at least one released PASS and no incomplete, non-cancelled
	libraries. Pending covers no results and partial publication without a FAIL.
	Unpublished outcomes never affect the rollup; only their incompleteness does.
	This is based on known library records, not a plan for future libraries.
	"""
	if any(result["status"] == "FAIL" for result in results):
		return "FAIL"
	return "Pending" if has_incomplete_library or not results else "PASS"


def customer_projects(customer, selected_project=None):
	from ngs_hub.api.lims_handoff import customer_deliverables

	if not customer or _portal_customer() != customer:
		return []
	filters = {"customer": customer, "docstatus": ("<", 2)}
	fields = ["name", "class_type", "modified", "customer", "docstatus",
		"intake_order", "intake_expected_samples", "intake_released_at"]
	projects = frappe.get_all(PROJECT, filters=filters, fields=fields,
		order_by="modified desc", limit_page_length=20)
	if selected_project and isinstance(selected_project, str) and not any(
		row.name == selected_project for row in projects
	):
		selected = frappe.db.get_value(PROJECT, {**filters, "name": selected_project}, fields, as_dict=True)
		if selected:
			projects.append(selected)
	if not projects:
		return []
	order_names = {row.intake_order for row in projects if row.intake_order}
	own_orders = set(frappe.get_all("NGS Order", filters={"name": ("in", list(order_names)),
		"customer": customer}, pluck="name")) if order_names else set()
	projects = [row for row in projects if not row.intake_order or row.intake_order in own_orders]
	if not projects:
		return []
	project_map = {row.name: row for row in projects}
	filters = {"project": ("in", list(project_map)), "customer": customer, "docstatus": ("<", 2)}
	transfers = frappe.get_all(TRANSFER, filters=filters, fields=["name", "project", "customer", "docstatus",
		"intake_batch_ref", "arrival_time"], order_by="arrival_time asc, name asc")
	transfer_map = {row.name: row for row in transfers}
	samples = frappe.get_all(SAMPLE, filters=filters, fields=["name", "sample_name", "project", "customer",
		"sample_transfer", "docstatus", "intake_sample_id", "intake_sample_key", "intake_return_requested"], order_by="name asc")
	sample_map = {row.name: row for row in samples if row.sample_transfer in transfer_map
		and transfer_map[row.sample_transfer].project == row.project}
	results = defaultdict(list)
	incomplete_qc_samples = set()
	if sample_map:
		for code, doctype in LIBRARIES.items():
			for library in frappe.get_all(doctype, filters={"customer": customer, "docstatus": ("<", 2),
				"sample_info": ("in", list(sample_map))}, fields=CHECK_FIELDS, order_by="customer_qc_released_at asc"):
				sample = sample_map[library.sample_info]
				if not _linked(library, sample, transfer_map[sample.sample_transfer], project_map[sample.project]):
					continue
				if (library.docstatus != 1 or not library.customer_qc_released_at
					or library.qc_status not in ("PASS", "FAIL")):
					incomplete_qc_samples.add(sample.name)
					continue
				result = {"name": library.name, "status": library.qc_status,
					"published_at": library.customer_qc_released_at}
				for artifact, field in ARTIFACTS.items():
					if _private_artifact(doctype, library, field):
						result[artifact] = "/api/method/ngs_hub.api.project_qc.download_library_qc?" + urlencode({
							"library_type": code, "library_name": library.name, "artifact": artifact,
						})
				results[sample.name].append(result)
	sample_rows = defaultdict(list)
	deliverables = customer_deliverables(customer, sample_map.values())
	for s in sample_map.values():
		sample_rows[s.sample_transfer].append({"name": s.name, "label": s.sample_name or s.name,
			"external_id": s.intake_sample_id, "return_requested": s.intake_return_requested,
			"results": results[s.name], "deliverables": deliverables[s.name],
			"qc_status": _sample_qc_status(results[s.name], s.name in incomplete_qc_samples)})
	batches = defaultdict(list)
	for t in transfers:
		batches[t.project].append({"name": t.name, "reference": t.intake_batch_ref, "arrival": t.arrival_time,
			"samples": sample_rows[t.name]})
	payload = []
	for project in projects:
		project_batches = batches[project.name]
		received = [sample for batch in project_batches for sample in batch["samples"]]
		published = sum(bool(sample["results"]) for sample in received)
		sample_qc = dict.fromkeys(("PASS", "FAIL", "Pending"), 0)
		for sample in received:
			sample_qc[sample["qc_status"]] += 1
		plan = set(json.loads(project.intake_expected_samples)) if project.intake_expected_samples else None
		received_ids = {sample["external_id"] for sample in received if sample["external_id"]}
		# The legacy pending count means no published results, not Pending sample QC.
		payload.append({"name": project.name, "class_type": project.class_type, "modified": project.modified,
			"order": project.intake_order, "released_at": project.intake_released_at, "batches": project_batches,
			"received": len(received), "with_results": published, "pending": len(received) - published,
			"published_libraries": sum(len(sample["results"]) for sample in received), "sample_qc": sample_qc,
			"expected": len(plan) if plan is not None else None,
			"not_received": len(plan - received_ids) if plan is not None else None})
	return payload
