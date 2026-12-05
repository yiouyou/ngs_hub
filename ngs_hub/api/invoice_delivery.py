"""Invoice delivery evidence and freight readiness; never contact customer portals."""

from hashlib import sha256
from html import escape
from urllib.parse import urlsplit

import frappe
from frappe import _
from frappe.utils import now_datetime

from ngs_hub.api.customer_profile import normalize_invoice_email_address

EVENT = "NGS Invoice Portal Event"
EVENT_TOKEN = object()
METHODS = ("Email", "Portal", "Both")
EVENT_FIELDS = ("name", "attempt", "event", "receipt", "notes", "recorded_by", "recorded_at")
ORDER_SENDER = "order@athenomics.com"


def invoice_email_message(invoice):
	sections = [f"<p>Attached is Athenomics invoice {escape(invoice.name)}.</p>"]
	ach = frappe.conf.get("ngs_invoice_ach_instructions")
	if isinstance(ach, str) and ach.strip():
		sections.append("<p>" + escape(ach.strip()).replace("\n", "<br>") + "</p>")
	sections.append(f"<p>For ACH payments, include {escape(invoice.name)} in the payment memo.</p>")
	sections.append("<p>If one payment covers multiple invoices, send their numbers and amounts to "
		"order@athenomics.com.</p>")
	url = frappe.conf.get("ngs_invoice_card_payment_url")
	if isinstance(url, str) and url:
		try:
			parts = urlsplit(url)
			if (parts.scheme == "https" and parts.hostname and not parts.username and not parts.password
					and not any(char.isspace() or char == "\\" for char in url)):
				sections.append(f'<p><a href="{escape(url)}">Pay by credit card</a></p>')
		except ValueError:
			pass
	return "".join(sections)


def uses_email(doc):
	return (doc.get("invoice_delivery_method") or "Email") in ("Email", "Both")


def uses_portal(doc):
	return doc.get("invoice_delivery_method") in ("Portal", "Both")


def create_portal_handoff(invoice, order, customer):
	"""Create the ToDo for a newly issued invoice; caller holds the issue locks."""
	if not uses_portal(invoice):
		return
	name = _handoff_name(invoice)
	if _handoff_task(invoice):
		return
	for user in (customer.get("account_owner"), invoice.generated_by):
		if _can_handle_portal(user, invoice, order, customer):
			break
	else:
		frappe.throw(_("No eligible staff member can handle this invoice's portal delivery."))

	# Insert a ToDo directly: Desk's assign_to API also notifies and can share the invoice.
	frappe.get_doc(
		{
			"doctype": "ToDo",
			"reference_type": invoice.doctype,
			"reference_name": invoice.name,
			"allocated_to": user,
			"assigned_by": frappe.session.user,
			"description": _(
				"Submit invoice {0} through the customer portal. See the invoice for delivery details."
			).format(escape(invoice.name)),
			"status": "Open",
		}
	).insert(ignore_permissions=True, set_name=name)


def cancel_portal_handoff(invoice):
	"""Cancel an existing ToDo after a locked invoice is saved as Void."""
	if uses_portal(invoice):
		_set_handoff_status(invoice, "Cancelled", _("invoice voided"))


def _can_handle_portal(user, invoice, order, customer):
	if not user or user == "Guest":
		return False
	account = frappe.db.get_value("User", user, ("enabled", "user_type"), as_dict=True)
	if not account or not account.enabled or account.user_type != "System User":
		return False
	if user != "Administrator" and {"NGS Internal Staff", "System Manager"}.isdisjoint(
		frappe.get_roles(user)
	):
		return False
	return all(
		frappe.has_permission(doc.doctype, action, doc=doc, user=user)
		for doc, action in ((invoice, "write"), (order, "write"), (customer, "read"))
	)


def _handoff_name(invoice):
	return "PDT-" + sha256(invoice.name.encode()).hexdigest()


def _handoff_task(invoice):
	name = _handoff_name(invoice)
	task = frappe.db.get_value(
		"ToDo",
		name,
		("reference_type", "reference_name", "status"),
		as_dict=True,
		for_update=True,
	)
	if task and (task.reference_type, task.reference_name) != (invoice.doctype, invoice.name):
		frappe.throw(_("The portal handoff task does not reference this invoice."))
	return task


def _set_handoff_status(invoice, status, evidence):
	task = _handoff_task(invoice)
	if not task or task.status == status:
		return
	todo = frappe.get_doc("ToDo", _handoff_name(invoice), for_update=True)
	# The generic ToDo save reports every status change as assignment removal, including reopening.
	todo.db_set("status", status)
	todo.update_in_reference()
	invoice.add_comment(
		"Info",
		_("Portal handoff ToDo {0}: {1} to {2} ({3}).").format(
			escape(todo.name),
			escape(task.status or ""),
			status,
			evidence,
		),
	)


def snapshot_config(customer, *, require_email=True):
	method = customer.get("invoice_delivery_method") or "Email"
	if method not in METHODS:
		frappe.throw(_("Select a valid invoice delivery method."))
	email = normalize_invoice_email_address(customer.get("invoice_email_address")) if uses_email(customer) else ""
	if require_email and uses_email(customer) and not email:
		frappe.throw(_("Invoice email address is required before generating an invoice."))
	url = (customer.get("customer_portal_url") or "").strip() if uses_portal(customer) else ""
	if uses_portal(customer):
		try:
			parts = urlsplit(url)
			valid = (
				parts.scheme == "https" and parts.hostname and not parts.username and not parts.password
				and not parts.fragment and not any(char.isspace() or char == "\\" for char in url)
			)
			if parts.port is not None and parts.port != 443:
				valid = False
		except ValueError:
			valid = False
		if not valid or len(url) > 140:
			frappe.throw(_("A valid HTTPS customer portal URL is required."))
	return {
		"invoice_delivery_method": method,
		"invoice_email_address": email,
		"customer_portal_url": url,
		"portal_submission_rules": (customer.get("portal_submission_rules") or "").strip() if url else "",
	}


def pending_shipments(order):
	from ngs_hub.api.shipments import DISPATCHED, SHIPMENT, VOIDED

	rows = frappe.db.get_values(
		SHIPMENT, {"order": order.name, "status": ("!=", VOIDED)},
		["name", "customer", "direction", "status", "terms_confirmed", "payer", "allow_freight"],
		as_dict=True, for_update=True, order_by="name",
	)
	pending = []
	for row in rows:
		if row.customer != order.customer:
			frappe.throw(_("A shipment does not belong to the order customer."))
		if row.status == DISPATCHED:
			continue
		if row.direction == "Return" or not row.terms_confirmed or (row.payer == "Company" and row.allow_freight):
			pending.append(row.name)
	return pending


def _capture_success(invoice, field, when):
	if invoice.status != "Issued" or invoice.active_order != invoice.order or invoice.get(field):
		return
	values = {field: when}
	email = values.get("email_sent_at") or invoice.get("email_sent_at")
	portal = values.get("portal_accepted_at") or invoice.get("portal_accepted_at")
	if not invoice.get("delivery_succeeded_at") and (not uses_email(invoice) or email) and (
		not uses_portal(invoice) or portal
	):
		values["delivery_succeeded_at"] = when
	frappe.db.set_value("NGS Invoice", invoice.name, values, update_modified=False)


def record_email_sent(invoice_name):
	invoice = frappe.get_doc("NGS Invoice", invoice_name, for_update=True)
	if uses_email(invoice):
		_capture_success(invoice, "email_sent_at", now_datetime())


def _access(invoice_name, *, write):
	from ngs_hub.api.invoicing import _invoice_access, require_invoice_staff

	require_invoice_staff()
	invoice, _order = _invoice_access(invoice_name, "write" if write else "read", lock=write)
	if not uses_portal(invoice):
		frappe.throw(_("This invoice does not use portal delivery."))
	if write and (invoice.status != "Issued" or invoice.active_order != invoice.order):
		frappe.throw(_("Only an active invoice accepts portal delivery evidence."))
	return invoice


def _events(invoice_name, *, lock=False):
	return frappe.db.get_values(
		EVENT, {"invoice": invoice_name}, EVENT_FIELDS, as_dict=True, for_update=lock,
		order_by="creation asc, name asc",
	)


def _summary(events):
	submission = next((event for event in reversed(events) if event.event == "Submitted"), None)
	decision = next(
		(event for event in events if submission and event.attempt == submission.name and event.event != "Submitted"),
		None,
	)
	latest = decision or submission
	return {"events": events, "status": latest.event if latest else "Not Submitted",
		"open_attempt": latest.name if latest and latest.event == "Submitted" else None}


def _text(value, maximum, label, *, required=False):
	if value is None:
		value = ""
	if not isinstance(value, str) or len(value.strip()) > maximum or (required and not value.strip()):
		frappe.throw(_("Enter a valid {0} (up to {1} characters).").format(label, maximum))
	return value.strip()


@frappe.whitelist(methods=["GET"])
def portal_history(invoice_name):
	invoice = _access(invoice_name, write=False)
	return _summary(_events(invoice.name))


@frappe.whitelist(methods=["POST"])
def record_portal_submission(invoice_name, receipt, notes=None):
	from ngs_hub.api.invoicing import _stored_pdf

	invoice = _access(invoice_name, write=True)
	receipt = _text(receipt, 140, _("submission receipt"), required=True)
	notes = _text(notes, 2000, _("notes"))
	events = _events(invoice.name, lock=True)
	name = _event_name(invoice.name, "submission", receipt)
	if existing := next((row for row in events if row.name == name), None):
		if (existing.notes or "") != notes:
			frappe.throw(_("This submission receipt already has different evidence."))
		return _summary(events)
	if invoice.get("portal_accepted_at") or _summary(events)["open_attempt"]:
		frappe.throw(_("Only an invoice with no open or accepted attempt can be submitted."))
	_stored_pdf(invoice)
	_append(invoice, name, name, "Submitted", receipt, notes)
	_set_handoff_status(invoice, "Closed", name)
	return _summary(_events(invoice.name, lock=True))


@frappe.whitelist(methods=["POST"])
def record_portal_decision(invoice_name, attempt, decision, receipt, notes=None):
	invoice = _access(invoice_name, write=True)
	if decision not in ("Accepted", "Rejected"):
		frappe.throw(_("Select Accepted or Rejected."))
	attempt = _text(attempt, 140, _("submission attempt"), required=True)
	receipt = _text(receipt, 140, _("decision receipt"), required=True)
	notes = _text(notes, 2000, _("notes"), required=decision == "Rejected")
	events = _events(invoice.name, lock=True)
	name = _event_name(invoice.name, "decision", attempt)
	if existing := next((row for row in events if row.name == name), None):
		if (existing.event, existing.receipt, existing.notes or "") != (decision, receipt, notes):
			frappe.throw(_("This submission already has a different decision."))
		return _summary(events)
	if _summary(events)["open_attempt"] != attempt:
		frappe.throw(_("This is not the current portal submission."))
	when = _append(invoice, name, attempt, decision, receipt, notes)
	if decision == "Accepted":
		_capture_success(invoice, "portal_accepted_at", when)
	else:
		_set_handoff_status(invoice, "Open", name)
	return _summary(_events(invoice.name, lock=True))


def _event_name(invoice, kind, key):
	return "PDE-" + sha256("\0".join((invoice, kind, key)).encode()).hexdigest()


def _append(invoice, name, attempt, event, receipt, notes):
	when = now_datetime()
	doc = frappe.get_doc({
		"doctype": EVENT, "invoice": invoice.name, "attempt": attempt, "event": event, "receipt": receipt,
		"notes": notes, "recorded_by": frappe.session.user, "recorded_at": when, "pdf_sha256": invoice.pdf_sha256,
	})
	doc.flags.invoice_portal_event_token = EVENT_TOKEN
	doc.insert(ignore_permissions=True, set_name=name)
	return when
