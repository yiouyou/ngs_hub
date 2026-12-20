"""Muted local v16 regression for retries, original downloads and shared file URLs."""

from io import BytesIO
from uuid import uuid4

import frappe
from frappe.utils import today
from werkzeug.datastructures import FileStorage

from ngs_hub.api import portal
from ngs_hub.api.portal_upload import save_upload
from ngs_hub.api.purchase_authorization import AUTH, SUBMISSION, download_po_original, registration_file
from ngs_hub.api.test_acceptance_fixes import _input_file
from ngs_hub.api.test_phase2_intake_integration import _rejected, _require_local
from ngs_hub.api.test_po_browser_fixture import prepare


def run_local_regression():
	_require_local()
	actor = frappe.session.user
	response = frappe.local.response
	frappe.db.savepoint("portal_upload")
	try:
		client, other = prepare(), prepare()
		q1, q2 = client["quotes"]
		frappe.set_user(client["email"])
		token = uuid4().hex
		xml = (
			f'<cXML><Request><OrderRequest><OrderRequestHeader orderID="{token}"/>'
			"</OrderRequest></Request></cXML>"
		).encode()
		sheet = f"id\n{token}\n".encode()

		def upload(quote, name, data, po="", auth="", kind="Blanket", user=client):
			return save_upload(
				FileStorage(BytesIO(data), filename=name),
				user["customer"],
				quote,
				"registration" if po or auth else "po",
				kind,
				po,
				auth,
			)

		_rejected(frappe.ValidationError, upload, q1, "bad.xml", b"<test/>")
		_rejected(frappe.ValidationError, upload, q1, "bad.exe", xml)
		_rejected(frappe.ValidationError, upload, q1, "empty.pdf", b"")
		po = upload(q1, "order.cxml", xml)
		assert upload(q2, "renamed.cxml", xml) == po
		assert frappe.db.count("File", {"owner": client["email"], "file_url": po["file_url"]}) == 1
		one = upload(q1, "test.csv", sheet, po["file_id"])
		assert upload(q1, "again.csv", sheet, po["file_id"]) == one
		assert upload(q1, "test.csv", sheet + b"2", po["file_id"])["file_id"] != one["file_id"]
		two = upload(q2, "test.csv", sheet, po["file_id"])
		assert one["file_url"] == two["file_url"] and one["file_id"] != two["file_id"]
		_rejected(frappe.PermissionError, registration_file, one["file_url"], file_id=po["file_id"])
		_rejected(frappe.PermissionError, registration_file, one["file_url"], file_id=["!=", ""])

		def submit(q, form):
			return portal.create_order(
				{
					"quote": q,
					"purchase_document_kind": "Blanket",
					"po_file": po["file_url"],
					"po_file_id": po["file_id"],
					"sample_registration_form": form["file_url"],
					"registration_id": form["file_id"],
				}
			)

		name = submit(q1, one)["authorization"]
		assert submit(q1, one)["existing"]
		_rejected(frappe.PermissionError, submit, q2, one)
		_rejected(
			frappe.PermissionError,
			portal.create_order,
			{
				"quote": q1,
				"purchase_authorization": client["blanket"],
				"sample_registration_form": one["file_url"],
				"registration_id": one["file_id"],
			},
		)
		_rejected(frappe.ValidationError, registration_file, po["file_url"], file_id=po["file_id"])
		assert submit(q2, two)["authorization"] == name
		assert upload(q1, "order.cxml", xml) == po
		assert frappe.db.count(SUBMISSION, {"authorization": name}) == 2
		assert upload(q1, "retry.csv", sheet, auth=name) == one
		assert frappe.db.count("File", {"owner": client["email"], "file_url": one["file_url"]}) == 2
		frappe.set_user(other["email"])
		_rejected(
			frappe.PermissionError, upload, other["quotes"][0], "test.csv", sheet, po["file_id"], user=other
		)
		_rejected(frappe.PermissionError, registration_file, one["file_url"], file_id=one["file_id"])
		assert upload(other["quotes"][0], "order.cxml", xml, user=other)["file_id"] != po["file_id"]
		frappe.set_user(client["email"])
		legacy = _input_file("prior.xml", xml.replace(token.encode(), b"prior-" + token.encode()))
		portal.create_order({"quote": q1, "po_file": legacy.file_url})
		assert upload(q1, "prior.xml", legacy.get_content(), kind="Standard")["file_id"] == legacy.name

		frappe.set_user("Administrator")
		doc = frappe.get_doc(AUTH, name)
		doc.update(
			dict(
				status="Active",
				issuer="Test",
				po_number=token,
				valid_from=today(),
				valid_until=today(),
				ceiling=798,
				currency="USD",
				authorized_services="WGS_30X",
				review_notes="Synthetic",
			)
		)
		doc.save()
		frappe.set_user(client["email"])
		for q, form in ((q1, one), (q2, two)):
			order = portal.create_order({"quote": q, "purchase_authorization": name})["name"]
			sales = frappe.db.get_value("NGS Order", order, "erpnext_sales_order")
			assert frappe.db.get_value("File", form["file_id"], "attached_to_name") == order
			assert frappe.db.exists(
				"File",
				{
					"attached_to_doctype": "Sales Order",
					"attached_to_name": sales,
					"file_url": form["file_url"],
					"is_private": 1,
				},
			)
		frappe.set_user("Administrator")
		frappe.local.response = frappe._dict()
		download_po_original(name)
		assert frappe.local.response.filecontent == xml
		return "PASS: uploads, scopes, original, two registrations and two sales attachments"
	finally:
		frappe.local.response = response
		frappe.set_user(actor)
		frappe.db.rollback(save_point="portal_upload")
