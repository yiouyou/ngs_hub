"""Local v16 receipt, explicit QC release and authorization regression scenarios."""

import io
from unittest.mock import patch
from uuid import uuid4

import frappe
from pypdf import PdfWriter

from ngs_hub.api import portal, project_qc, sample_intake
from ngs_hub.api.test_po_browser_fixture import prepare
from ngs_hub.ngs_hub.doctype.ngs_order import ngs_order
from ngs_hub.ngs_hub.doctype.ngs_sample_info.ngs_sample_info import NGSSampleInfo


def _require_local():
	if frappe.local.site != "v16.localhost" or not frappe.conf.get("mute_emails"):
		raise RuntimeError("Requires the muted local v16 test site")


def _rejected(exception, fn, *args, **kwargs):
	try:
		fn(*args, **kwargs)
	except exception:
		return
	raise AssertionError(f"{fn.__name__} should have failed with {exception.__name__}")


def _setup(*, second_line=False, queue_mail=False):
	context = prepare(queue_mail=queue_mail)
	key = uuid4().hex[:10]
	quote = context["quotes"][0]
	if second_line:
		service = frappe.db.get_value("NGS Service Catalog", {"service_code": "WGS_30X"}, "name")
		frappe.get_doc({"doctype": "NGS Quote Item", "name": f"ROW-P2-{key}",
			"parent": quote, "parenttype": "NGS Quote", "parentfield": "items", "idx": 2,
			"service": service, "project_type": "WGS", "sample_type": "DNA", "quantity": 1,
			"unit_price": 399, "amount": 399}).db_insert()
	site_file = frappe.get_doc({"doctype": "File", "file_name": f"reg-phase2-{key}.csv",
		"content": "sample\nS-1\n", "is_private": 1}).insert(ignore_permissions=True)
	with (patch.object(portal, "notify_order_created"),
		patch.object(ngs_order, "sync_ngs_order_to_sales_order"),
		patch.object(ngs_order, "sync_ngs_order_to_frappe_crm_deal")):
		order = portal.place_authorized_order(quote, context["customer"], context["blanket"],
			site_file.file_url, site_file.name)["name"]
	doc = frappe.get_doc("NGS Order", order)
	return context, doc, key


def _receive(order, batch, ids, **extra):
	return sample_intake.confirm_receipt(order.name, order.items[0].name, batch,
		[{"id": f"S-{i}", "return_requested": "Yes" if i == 1 else "Unconfirmed"} for i in ids], **extra)


def _qc(context, receipt, sample, key, *, state="PASS", submitted=True, report=False, library_type="dna"):
	doctype = project_qc.LIBRARIES[library_type]
	library = f"LIB-P2-{key}-{sample[-11:]}-{uuid4().hex[:4]}"
	frappe.get_doc({"doctype": doctype, "name": library, "docstatus": int(submitted),
		"customer": context["customer"], "project": receipt["project"], "sample_transfer": receipt["transfer"],
		"sample_info": sample, "qc_status": state}).db_insert()
	if report:
		writer = PdfWriter()
		writer.add_blank_page(width=72, height=72)
		buffer = io.BytesIO()
		writer.write(buffer)
		file = frappe.get_doc({"doctype": "File", "file_name": f"{library}.pdf",
			"content": buffer.getvalue(), "is_private": 1,
			"attached_to_doctype": doctype, "attached_to_name": library, "attached_to_field": "qc_result"
		}).insert(ignore_permissions=True)
		frappe.db.set_value(doctype, library, "qc_result", file.file_url)
	return library


def _populate(context, order, key):
	first = _receive(order, f"MOCK-UPS-{key}-1", range(1, 6), expected_samples=[f"S-{i}" for i in range(1, 13)])
	second = _receive(order, f"MOCK-UPS-{key}-2", range(6, 9))
	assert first["project"] == second["project"]
	assert first["transfer"] != second["transfer"]
	published = []
	for batch, samples in ((first, first["samples"]), (second, second["samples"][:1])):
		for sample in samples:
			lib = _qc(context, batch, sample, key, report=not published)
			project_qc.publish_library_qc("dna", lib)
			published.append(lib)
	draft = _qc(context, second, second["samples"][1], key, submitted=False)
	unreleased = _qc(context, second, second["samples"][2], key)
	return first, second, published, draft, unreleased


def prepare_browser():
	_require_local()
	context, order, key = _setup()
	first, _, published, _, _ = _populate(context, order, key)
	return {"email": context["email"], "password": context["password"], "project": first["project"],
		"first_batch": f"MOCK-UPS-{key}-1", "second_batch": f"MOCK-UPS-{key}-2", "report_library": published[0]}


def run_smoke_test():
	from ngs_hub.ngs_hub.doctype.ngs_project.ngs_project import record_work_started

	_require_local()
	actor = frappe.session.user
	frappe.db.savepoint("ngs_phase2_smoke")
	try:
		context, order, key = _setup(second_line=True)
		first, second, published, draft, unreleased = _populate(context, order, key)
		plan = [f"S-{i}" for i in range(1, 13)]
		assert _receive(order, f"MOCK-UPS-{key}-1", range(1, 6), expected_samples=plan)["reused"]
		_rejected(frappe.ValidationError, _receive, order, f"MOCK-UPS-{key}-1", [1, 2], expected_samples=plan)
		_rejected(frappe.ValidationError, _receive, order, f"MOCK-UPS-{key}-new", [5, 9])
		_rejected(frappe.ValidationError, _receive, order, f"MOCK-UPS-{key}-outside", [13])
		_rejected(frappe.ValidationError, project_qc.publish_library_qc, "dna", draft)

		before = frappe.db.count("NGS Sample Transfer", {"project": first["project"]})
		real_insert = NGSSampleInfo.before_insert
		def break_second(sample):
			if sample.intake_sample_id == "S-10":
				frappe.throw("Synthetic mid-batch failure")
			real_insert(sample)
		with patch.object(NGSSampleInfo, "before_insert", break_second):
			_rejected(frappe.ValidationError, _receive, order, f"MOCK-UPS-{key}-atomic", [9, 10])
		assert frappe.db.count("NGS Sample Transfer", {"project": first["project"]}) == before
		assert frappe.db.count("NGS Sample Info", {"project": first["project"]}) == 8
		other_service = sample_intake.confirm_receipt(order.name, order.items[1].name, f"MOCK-UPS-{key}-1",
			[{"id": "SECOND-LINE"}])
		assert other_service["project"] != first["project"]
		started = record_work_started(first["project"])
		assert started["work_started_at"] and started["work_started_by"] == frappe.session.user
		assert record_work_started(first["project"]) == started
		assert not frappe.db.get_value("NGS Project", other_service["project"], "work_started_at")
		forged = frappe.get_doc("NGS Project", first["project"])
		forged.work_started_by = "Guest"
		_rejected(frappe.ValidationError, forged.save, ignore_permissions=True)

		frappe.db.set_value("NGS Purchase Authorization", order.purchase_authorization, "status", "Revoked")
		_rejected(frappe.ValidationError, _receive, order, f"MOCK-UPS-{key}-revoked", [9])
		_rejected(frappe.ValidationError, record_work_started, other_service["project"])
		with patch.dict(frappe.conf, {"ngs_enable_mock_shipping": 1}):
			assert sample_intake.simulate_shipping(order.name, "Return", shipped=1)["total"] == "142.00"
			assert sample_intake.simulate_shipping(order.name, "Return", "Third party", shipped=1)["total"] == "100.00"
			assert sample_intake.simulate_shipping(order.name, "Return", shipped=0)["total"] == "0.00"

		frappe.set_user(context["email"])
		_rejected(frappe.PermissionError, _receive, order, f"MOCK-UPS-{key}-external", [9])
		_rejected(frappe.PermissionError, record_work_started, first["project"])
		project_data = {p["name"]: p for p in project_qc.customer_projects(context["customer"])}
		data = project_data[first["project"]]
		assert project_data[other_service["project"]]["not_received"] is None
		assert (data["expected"], data["received"], data["with_results"], data["pending"],
			data["not_received"], data["published_libraries"]) == (12, 8, 6, 2, 4, 6)
		assert data["sample_qc"] == {"PASS": 6, "FAIL": 0, "Pending": 2}
		assert data["order"] == order.name
		assert unreleased not in str(data) and draft not in str(data) and "/private/files/" not in str(data)
		library_type = project_qc.LIBRARIES["dna"]
		library = frappe.get_doc(library_type, published[0])
		file = frappe.get_doc("File", project_qc._private_artifact(library_type, library, "qc_result"))
		original = file.get_content(encodings=())
		assert original.startswith(b"%PDF")
		project_qc.download_library_qc("dna", published[0], "report")
		assert frappe.local.response.filecontent == original
		_rejected(frappe.PermissionError, project_qc.download_library_qc, "dna", unreleased, "report")

		frappe.set_user(actor)
		second_library = _qc(context, first, first["samples"][0], key, state="FAIL")
		frappe.set_user(context["email"])
		partial = next(p for p in project_qc.customer_projects(context["customer"]) if p["name"] == first["project"])
		sample = next(s for b in partial["batches"] for s in b["samples"] if s["name"] == first["samples"][0])
		assert sample["qc_status"] == "Pending" and [r["status"] for r in sample["results"]] == ["PASS"]
		assert partial["sample_qc"] == {"PASS": 5, "FAIL": 0, "Pending": 3}
		assert second_library not in str(partial)
		frappe.set_user(actor)
		project_qc.publish_library_qc("dna", second_library)
		frappe.set_user(context["email"])
		published_project = next(p for p in project_qc.customer_projects(context["customer"])
			if p["name"] == first["project"])
		assert (published_project["with_results"], published_project["published_libraries"]) == (6, 7)
		assert published_project["sample_qc"] == {"PASS": 5, "FAIL": 1, "Pending": 2}
		assert second_library in str(published_project)
		frappe.set_user(actor)
		other = f"OTHER-P2-{key}"
		frappe.get_doc({"doctype": "NGS Customer", "name": other, "email": f"other-{key}@example.invalid"}).db_insert()
		frappe.set_user(f"other-{key}@example.invalid")
		assert not project_qc.customer_projects(context["customer"])
		_rejected(frappe.PermissionError, project_qc.download_library_qc, "dna", published[0], "report")
		return {"primary_project_batches": 2, "separate_service_project": True, "expected": 12, "received": 8, "with_results": 6,
			"qc_pending": 2, "not_received": 4, "replay": True, "rollback": True, "duplicate_blocked": True,
			"revoked_po_blocked": True, "mock_return": "142.00", "private_report": True,
			"sample_and_library_counts_separate": True, "cross_customer_blocked": True}
	finally:
		frappe.set_user(actor)
		frappe.db.rollback(save_point="ngs_phase2_smoke")
