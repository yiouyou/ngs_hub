"""Offline LIMS metadata and a simulated private deliverable, without a LIMS transport."""

from collections import defaultdict
from hashlib import sha256
from re import fullmatch
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from ngs_hub.api import project_qc, shipments
from ngs_hub.api.purchase_authorization import fingerprint
from ngs_hub.api.sample_intake import PROJECT, SAMPLE, _staff_order, _text

DELIVERABLE = "NGS Sample Deliverable"
RELEASE_TOKEN = object()
RELEASE_FIELDS = ["name", "sample_key", "customer", "project", "reference", "published_at", "artifact_file",
	"artifact_url", "artifact_sha256", "qc_doctype", "qc_library"]
FILE_FIELDS = ["name", "file_url", "is_private", "attached_to_doctype", "attached_to_name", "attached_to_field"]


def _enabled():
	return (frappe.local.site.endswith(".localhost") and frappe.are_emails_muted()
		and cint(frappe.conf.get("ngs_enable_mock_lims")))


def _require_local():
	if not _enabled():
		frappe.throw(_("The offline LIMS simulation is not enabled."), frappe.PermissionError)


def _service_projects(projects, customer):
	order_ids = {project.intake_order for project in projects if project.intake_order}
	line_ids = {project.intake_order_item for project in projects if project.intake_order_item}
	if not order_ids or not line_ids:
		return set()
	orders = set(frappe.get_all("NGS Order", filters={"name": ("in", sorted(order_ids)), "customer": customer,
		"docstatus": ("<", 2), "status": ("!=", "Cancelled")}, pluck="name"))
	lines = {line.name: line.parent for line in frappe.get_all("NGS Order Item", filters={"name": ("in", sorted(line_ids)),
		"parenttype": "NGS Order", "parentfield": "items", "is_processing_fee": 0}, fields=["name", "parent"])}
	return {project.name for project in projects if project.customer == customer and project.docstatus != 2
		and project.intake_order in orders and lines.get(project.intake_order_item) == project.intake_order}


def _sample(library):
	if not library or not library.sample_info:
		return None
	sample, transfer, project = project_qc._lookup_library_links(library)
	if (not project_qc._linked(library, sample, transfer, project)
			or project.name not in _service_projects([project], library.customer)):
		return None
	key = frappe.db.get_value(SAMPLE, sample.name, "intake_sample_key")
	return (key, sample, transfer, project) if key else None


def _qualified(library):
	return library and library.docstatus == 1 and library.qc_status == "PASS" and library.customer_qc_released_at


def _artifact(row, files=None):
	if not row.artifact_file:
		return None
	file = (files.get(row.artifact_file) if files is not None else
		frappe.db.get_value("File", row.artifact_file, FILE_FIELDS, as_dict=True))
	if (not file or not file.is_private or file.attached_to_doctype != DELIVERABLE
			or file.attached_to_name != row.name or file.attached_to_field != "artifact_url"
			or file.file_url != row.artifact_url or file.file_url != f"/private/files/{row.name}.txt"):
		return None
	return file


def _content(row):
	file = _artifact(row)
	if not file:
		frappe.throw(_("Deliverable unavailable."), frappe.PermissionError)
	content = frappe.get_doc("File", file.name).get_content(encodings=())
	if not isinstance(content, bytes) or sha256(content).hexdigest() != row.artifact_sha256:
		frappe.throw(_("Deliverable unavailable."), frappe.PermissionError)
	return content


def _public(row):
	return {"reference": row.reference, "published_at": row.published_at,
		"download": "/api/method/ngs_hub.api.lims_handoff.download_deliverable?" + urlencode({"release": row.name})}


def publish_mock_deliverable(sample_key, library_type, library_name, reference):
	"""Lab-only local entry point. Creates placeholder text, not client result files."""
	_require_local()
	if frappe.db.get_value("User", frappe.session.user, "user_type") != "System User":
		frappe.throw(_("Only lab staff may release a deliverable."), frappe.PermissionError)
	doctype = project_qc._library_type(library_type)
	library = frappe.get_doc(doctype, library_name)
	library.check_permission("write")
	initial = _sample(library)
	if not initial or initial[0] != sample_key:
		frappe.throw(_("The QC record must match the registered sample."))
	order = _staff_order(initial[3].intake_order, for_update=True)
	if order.docstatus == 2 or order.status == "Cancelled":
		frappe.throw(_("Cancelled orders cannot release deliverables."))
	library = frappe.get_doc(doctype, library_name, for_update=True)
	linked = _sample(library)
	if (not _qualified(library) or not linked or linked[0] != sample_key or linked[3].intake_order != order.name
			or linked[3].customer != order.customer):
		frappe.throw(_("Release requires published passing QC for this sample and order."))
	ref = _text(reference, _("Deliverable reference"), 100)
	key = "DRV-" + fingerprint(sample_key, ref)
	if frappe.db.get_value(DELIVERABLE, key, "name", for_update=True):
		row = frappe.get_doc(DELIVERABLE, key, for_update=True)
		if (row.sample_key, row.customer, row.project, row.qc_doctype, row.qc_library) != (
				sample_key, order.customer, linked[3].name, doctype, library.name):
			frappe.throw(_("This deliverable reference already has different evidence."))
		_content(row)
		return _public(row)
	content = f"SIMULATION ONLY\nSample key: {sample_key}\nDeliverable: {ref}\n".encode()
	frappe.db.savepoint("ngs_mock_deliverable")
	try:
		row = frappe.get_doc({"doctype": DELIVERABLE, "sample_key": sample_key, "customer": order.customer,
			"project": linked[3].name, "reference": ref, "qc_doctype": doctype, "qc_library": library.name,
			"published_at": now_datetime(), "published_by": frappe.session.user, "artifact_sha256": sha256(content).hexdigest()})
		row.flags.release_token = RELEASE_TOKEN
		row.insert(ignore_permissions=True, set_name=key)
		file = frappe.get_doc({"doctype": "File", "file_name": f"{row.name}.txt", "is_private": 1,
			"attached_to_doctype": DELIVERABLE, "attached_to_name": row.name, "attached_to_field": "artifact_url",
			"content": content})
		file.flags.release_token = RELEASE_TOKEN
		file.insert(ignore_permissions=True)
		if (file.file_url != f"/private/files/{row.name}.txt" or frappe.db.count("File", {"file_url": file.file_url}) != 1):
			frappe.throw(_("A deliverable requires its own private file URL."))
		row.db_set({"artifact_file": file.name, "artifact_url": file.file_url}, update_modified=False)
		_content(row)
		return _public(row)
	except Exception:
		frappe.db.rollback(save_point="ngs_mock_deliverable")
		raise


def _read_sample(row):
	if row.qc_doctype not in project_qc.LIBRARIES.values():
		return None
	library = frappe.db.get_value(row.qc_doctype, row.qc_library, project_qc.CHECK_FIELDS, as_dict=True)
	linked = _sample(library) if _qualified(library) else None
	if linked and (linked[0], linked[3].name, linked[3].customer) == (row.sample_key, row.project, row.customer):
		return linked[1]
	return None


@frappe.whitelist(methods=["GET"])
def download_deliverable(release):
	_require_local()
	if not isinstance(release, str) or not fullmatch(r"DRV-[0-9a-f]{64}", release):
		frappe.throw(_("Deliverable unavailable."), frappe.PermissionError)
	customer = project_qc._portal_customer()
	row = frappe.db.get_value(DELIVERABLE, {"name": release, "customer": customer}, RELEASE_FIELDS,
		as_dict=True) if customer else None
	if not row or not row.published_at or not _read_sample(row):
		frappe.throw(_("Deliverable unavailable."), frappe.PermissionError)
	frappe.local.response.filename = f"{row.name}.txt"
	frappe.local.response.filecontent = _content(row)
	frappe.local.response.type = "download"


def customer_deliverables(customer, samples):
	items = defaultdict(list)
	if not _enabled():
		return items
	by_key = {row.intake_sample_key: row for row in samples if row.intake_sample_key}
	if not by_key:
		return items
	projects = frappe.get_all(PROJECT, filters={"name": ("in", sorted({row.project for row in by_key.values()})),
		"customer": customer, "docstatus": ("<", 2)}, fields=["name", "customer", "docstatus", "intake_order", "intake_order_item"])
	eligible_projects = _service_projects(projects, customer)
	if not eligible_projects:
		return items
	libraries = defaultdict(set)
	rows = frappe.get_all(DELIVERABLE, filters={"customer": customer, "sample_key": ("in", sorted(by_key))},
		fields=RELEASE_FIELDS, order_by="published_at asc, name asc")
	for row in rows:
		if row.qc_doctype in project_qc.LIBRARIES.values():
			libraries[row.qc_doctype].add(row.qc_library)
	qualified = {}
	for doctype, names in libraries.items():
		for lib in frappe.get_all(doctype, filters={"name": ("in", sorted(names)), "customer": customer,
				"docstatus": 1, "qc_status": "PASS", "customer_qc_released_at": ("is", "set")},
				fields=project_qc.CHECK_FIELDS):
			qualified[(doctype, lib.name)] = lib
	file_ids = {row.artifact_file for row in rows if row.artifact_file}
	files = {row.name: row for row in frappe.get_all("File", filters={"name": ("in", sorted(file_ids))},
		fields=FILE_FIELDS)} if file_ids else {}
	for row in rows:
		sample = by_key[row.sample_key]
		qc = qualified.get((row.qc_doctype, row.qc_library))
		matches = (qc and qc.sample_info == sample.name and (not qc.project or qc.project == sample.project)
			and (not qc.sample_transfer or qc.sample_transfer == sample.sample_transfer))
		if row.published_at and matches and sample.project == row.project and row.project in eligible_projects and _artifact(row, files):
			items[sample.name].append(_public(row))
	return items


def offline_manifest(order_name):
	_require_local()
	order = _staff_order(order_name)
	samples = shipments._samples_on_order(order)
	projects = set(sample.project for sample in samples.values())
	lines = {row.name: row.intake_order_item for row in frappe.get_all(PROJECT,
		filters={"name": ("in", sorted(projects)), "intake_order": order.name}, fields=["name", "intake_order_item"])} if projects else {}
	service_rows = {row.name for row in order.items if not row.is_processing_fee}
	qc = defaultdict(list)
	if samples:
		for code, doctype in project_qc.LIBRARIES.items():
			for row in frappe.get_all(doctype, filters={"customer": order.customer, "docstatus": 1,
					"sample_info": ("in", sorted(samples)), "customer_qc_released_at": ("is", "set"),
					"qc_status": ("in", ["PASS", "FAIL"])}, fields=project_qc.CHECK_FIELDS, order_by="name asc"):
				owner = samples[row.sample_info]
				if (not row.project or row.project == owner.project) and (not row.sample_transfer or row.sample_transfer == owner.sample_transfer):
					qc[owner.name].append({"type": code, "record": row.name, "status": row.qc_status})
	returns = defaultdict(list)
	for row in frappe.get_all(shipments.SHIPMENT, filters={"order": order.name, "customer": order.customer,
		"direction": "Return", "status": ("!=", shipments.VOIDED)}, fields=["reference", "status", "sample_ids", "return_sample_keys"]):
		if not row.return_sample_keys:
			continue
		for name in shipments._return_sample_names(row, samples):
			if name in samples:
				returns[name].append({"reference": row.reference,
					"status": "Dispatched" if row.status == shipments.DISPATCHED else "Reserved"})
	data = []
	releases = customer_deliverables(order.customer, samples.values())
	for name, sample in samples.items():
		if not sample.intake_sample_key:
			continue
		line = lines.get(sample.project)
		if line not in service_rows:
			continue
		data.append({"sample_key": sample.intake_sample_key, "label": sample.intake_sample_id, "project": sample.project,
			"order_item": line, "receipt": sample.sample_transfer, "return_shipments": returns[name],
			"published_qc": qc[name], "deliverable_references": [entry["reference"] for entry in releases[name]]})
	return {"manifest_version": 1, "order": order.name, "samples": sorted(data, key=lambda row: row["sample_key"])}
