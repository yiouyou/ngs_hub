"""Private PO and registration uploads. File URLs alone do not identify attachments."""

from pathlib import Path

import frappe
from frappe import _
from frappe.core.api.file import get_max_file_size
from frappe.core.doctype.file.file import get_content_hash

from ngs_hub.api.purchase_authorization import (
	AUTH,
	PO_EXTENSIONS,
	REGISTRATION_EXTENSIONS,
	SUBMISSION,
	_portal_source_key,
	fingerprint,
	submission_filters,
)


def _read_upload(upload, purpose):
	filename = Path((upload.filename or "").replace("\\", "/")).name if upload else ""
	extension = Path(filename).suffix.lower()
	allowed = REGISTRATION_EXTENSIONS if purpose == "registration" else PO_EXTENSIONS
	if extension not in allowed or (purpose == "xml" and extension == ".pdf"):
		frappe.throw(_("Select a supported file for this field."))
	limit = get_max_file_size()
	if extension in (".xml", ".cxml"):
		from ngs_hub.api.procurement_mail import MAX_ATTACHMENT, parse_attachment

		limit = min(limit, MAX_ATTACHMENT)
	content = upload.stream.read(limit + 1)
	if not content or len(content) > limit:
		frappe.throw(_("The file is empty or too large."))
	if extension in (".xml", ".cxml"):
		try:
			terms = parse_attachment(filename, content)
		except ValueError:
			frappe.throw(_("The file is not a readable cXML purchase order."))
		if not terms.get("is_po") or not terms.get("po"):
			frappe.throw(_("The file must contain a purchase order number."))
	return filename, content


def _registration_scope(customer, quote, po_file_id, authorization, content_hash):
	if authorization:
		auth = frappe.db.get_value(
			AUTH, {"name": authorization, "customer": customer}, ["quote", "source_file"], as_dict=True
		)
		if not auth or (auth.quote and auth.quote != quote):
			frappe.throw(_("This PO cannot be used for this quote."), frappe.PermissionError)
		po_file_id = auth.source_file
	else:
		if not po_file_id or not frappe.db.exists(
			"File",
			{
				"name": po_file_id,
				"is_private": 1,
				"owner": frappe.session.user,
				"attached_to_doctype": ("is", "not set"),
			},
		):
			frappe.throw(_("Upload the PO first."), frappe.PermissionError)
		authorization = frappe.db.get_value(AUTH, {"customer": customer, "source_file": po_file_id})
	if frappe.db.get_value("File", po_file_id, "content_hash") == content_hash:
		frappe.throw(_("Select separate files for the PO and the registration form."))
	saved = None
	if authorization:
		saved = frappe.db.get_value(
			SUBMISSION, submission_filters(customer, quote, authorization), "registration"
		)
	return fingerprint(quote, po_file_id), saved


def save_upload(upload, customer, quote, purpose, kind, po_file_id, authorization):
	if purpose not in ("po", "registration", "xml") or kind not in ("Standard", "Blanket"):
		frappe.throw(_("Invalid purchase document type."))
	filename, content = _read_upload(upload, purpose)
	content_hash = get_content_hash(content)
	# Serialize simultaneous browser retries, including Blanket uploads from different quotes.
	frappe.db.get_value("NGS Customer", customer, "name", for_update=True)
	if purpose == "registration":
		scope, saved = _registration_scope(customer, quote, po_file_id, authorization, content_hash)
	else:
		scope = _portal_source_key(kind, customer, quote, content_hash)
		saved = frappe.db.get_value(AUTH, {"customer": customer, "source_key": scope}, "source_file")

	# Prefer the original link (including older submissions). A stable File ID also
	# covers retries after upload succeeded but the browser never submitted the PO.
	owner = frappe.session.user
	file_id = "ngs-" + fingerprint(owner, customer, purpose, scope, content_hash)
	for name in dict.fromkeys([saved, file_id]):
		if not name:
			continue
		row = frappe.db.get_value(
			"File",
			name,
			["owner", "is_private", "file_url", "attached_to_doctype", "content_hash"],
			as_dict=True,
			for_update=True,
		)
		if not row:
			continue
		if row.content_hash != content_hash and name != file_id:
			continue
		if (
			row.owner != owner
			or not row.is_private
			or row.attached_to_doctype
			or not (row.file_url or "").startswith("/private/files/")
			or row.content_hash != content_hash
		):
			frappe.throw(_("This upload is no longer available."), frappe.PermissionError)
		# The first uploader may have committed after this transaction's initial snapshot.
		original = frappe.get_doc("File", name, for_update=True)
		if not original.exists_on_disk() or original.get_content(encodings=[]) != content:
			frappe.throw(_("The stored file is missing or changed. Contact support before retrying."))
		return {"file_url": row.file_url, "file_id": name}

	doc = frappe.get_doc({"doctype": "File", "file_name": filename, "content": content, "is_private": 1})
	doc.insert(set_name=file_id)
	return {"file_url": doc.file_url, "file_id": doc.name}
