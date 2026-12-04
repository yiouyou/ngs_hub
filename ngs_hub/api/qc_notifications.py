"""Persist one notification per published PASS and hand it to Frappe Email Queue."""

from hashlib import sha256
from html import escape
from urllib.parse import urlencode

import frappe
from frappe.utils import get_url, validate_email_address

from ngs_hub.api.project_qc import CHECK_FIELDS, LIBRARIES, _linked, _lookup_library_links

NOTICE = "NGS QC Notification"
SENDER = "support@athenomics.com"


def _recipient(customer, *, for_update=False):
	email = (frappe.db.get_value("NGS Customer", customer, "email", for_update=for_update) or "").strip()
	if not email or "," in email or validate_email_address(email) != email:
		return None
	owners = frappe.db.get_values("NGS Customer", {"email": email}, "name", pluck=True, limit=2,
		for_update=for_update)
	return email if owners == [customer] else None


def record_release_notice(library_type, library, sample, transfer, project):
	if frappe.are_emails_muted():
		return
	recipient = _recipient(library.customer)
	notice_id = sha256(f"{library.doctype}\0{library.name}".encode()).hexdigest()
	# The caller holds the library lock and records the release in this transaction.
	frappe.get_doc({
		"doctype": NOTICE, "library_type": library_type, "library_name": library.name,
		"customer": library.customer, "project": project.name, "sample_info": sample.name,
		"sample_transfer": transfer.name, "recipient": recipient,
		"status": "Pending" if recipient else "Skipped",
		"last_error": None if recipient else "Customer has no unambiguous email address.",
	}).insert(ignore_permissions=True, set_name=notice_id)


def _message(library, sample, transfer, project):
	path = "/ngs_account?" + urlencode({"tab": "projects", "project": project.name})
	sample_label = sample.intake_sample_id or sample.sample_name or sample.name
	rows = (
		("Library", library.name),
		("Library QC", "PASS"),
		("Sample", sample_label),
		("Receipt batch", transfer.intake_batch_ref or transfer.name),
		("Project", project.name),
	)
	details = "".join(f"<dt>{label}</dt><dd>{escape(value)}</dd>" for label, value in rows)
	return (
		"<p>The sequencing library below passed quality control and its result has been published.</p>"
		f"<dl>{details}</dl>"
		f'<p><a href="{escape(get_url(path))}">View project in the NGS Portal</a></p>'
		"<p>Athenomics Lab Team</p>"
	)


def _update(name, **values):
	frappe.db.set_value(NOTICE, name, values)


def _current_release(notice, *, for_update=False):
	doctype = LIBRARIES.get(notice.library_type)
	library = frappe.db.get_value(doctype, notice.library_name, CHECK_FIELDS, as_dict=True,
		for_update=for_update) if doctype else None
	if (not library or library.customer != notice.customer or library.docstatus != 1
			or library.qc_status != "PASS" or not library.customer_qc_released_at):
		return None

	sample, transfer, project = _lookup_library_links(library, for_update=for_update)
	if (not _linked(library, sample, transfer, project)
			or (sample.name, transfer.name, project.name) != (notice.sample_info, notice.sample_transfer, notice.project)
			or not notice.recipient or _recipient(notice.customer, for_update=for_update) != notice.recipient):
		return None
	return library, sample, transfer, project


def _queue_notice(name):
	notice = frappe.get_doc(NOTICE, name, for_update=True)
	if notice.status != "Pending":
		return False
	if not (release := _current_release(notice)):
		_update(name, status="Skipped", last_error="QC release or customer email no longer matches this notice.")
		return False

	mail = frappe.sendmail(
		recipients=[notice.recipient], sender=SENDER,
		subject=f"Library QC passed: {release[0].name}",
		message=_message(*release), delayed=True, now=False,
		reference_doctype=NOTICE, reference_name=notice.name, add_unsubscribe_link=False,
	)
	if not mail:
		_update(name, status="Skipped", last_error="Email Queue did not accept the recipient.")
		return False
	_update(name, status="Queued", email_queue=mail.name, last_error=None)
	return True


class QCEmailQueueGuardMixin:
	"""Recheck the release and intended address before SMTP or manual retry."""

	def send(self, *args, **kwargs):
		if self.reference_doctype != NOTICE:
			return super().send(*args, **kwargs)
		if frappe.are_emails_muted() or not self.name:
			return
		queue = frappe.get_doc("Email Queue", self.name, for_update=True)
		if (queue.status in ("Sending", "Sent") or queue.modified != self.modified
				or queue.reference_doctype != NOTICE or queue.reference_name != self.reference_name):
			return

		notice = frappe.db.get_value(NOTICE, queue.reference_name, "*", as_dict=True,
			for_update=True) if queue.reference_name else None
		if (not notice or notice.status != "Queued" or notice.email_queue != queue.name
				or [row.recipient for row in queue.recipients] != [notice.recipient]
				or not _current_release(notice, for_update=True)):
			reason = "QC notification withheld: the release or recipient no longer matches this queue."
			frappe.db.set_value("Email Queue", queue.name, {"status": "Error", "error": reason})
			if notice and notice.email_queue == queue.name and notice.status == "Queued":
				_update(notice.name, status="Skipped", last_error=reason)
			return
		return super().send(*args, **kwargs)


def queue_pending_notices():
	if frappe.are_emails_muted():
		return 0
	names = frappe.get_all(NOTICE, filters={"status": "Pending"}, pluck="name",
		order_by="modified asc, name asc", limit_page_length=50)
	queued = 0
	for name in names:
		frappe.db.savepoint("ngs_qc_queue_notice")
		try:
			queued += int(_queue_notice(name))
		except Exception as error:
			# Roll back any partially inserted queue row before marking this notice for retry.
			frappe.db.rollback(save_point="ngs_qc_queue_notice")
			if frappe.db.get_value(NOTICE, name, "status", for_update=True) == "Pending":
				_update(name, last_error=f"{type(error).__name__}: could not queue QC email; will retry.")
	return queued
