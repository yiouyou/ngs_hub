"""Queue scoped finance reminders, preserving a unique record for each trigger."""

from decimal import Decimal
from html import escape

import frappe
from frappe.utils import cint, getdate, today, validate_email_address

from ngs_hub.api.finance_reminder_rules import low_balance_trigger, needs_past_due_followup
from ngs_hub.api.invoice_delivery import EVENT, uses_email, uses_portal
from ngs_hub.api.order_value_events import ORDERS_WITH_VALUE
from ngs_hub.api.payment_reconciliation import INVOICE, invoice_allocated
from ngs_hub.api.prepayments import POLICY, available_prepayment
from ngs_hub.api.purchase_authorization import fingerprint, money

NOTICE = "NGS Finance Notice"
ORDER_EMAIL = "order@athenomics.com"
PAST_DUE, LOW, FAILURE = "Past Due", "Low Prepayment", "Delivery Failure"


def _enabled():
	return cint(frappe.conf.get("ngs_enable_finance_reminders")) and not frappe.are_emails_muted()


def _email(value):
	address = (value or "").strip()
	return address if address and "," not in address and validate_email_address(address) == address else None


def _recipients(customer, category):
	if category == LOW:
		email = _email(frappe.db.get_value("NGS Customer", customer, "email"))
		if email and frappe.db.count("NGS Customer", {"email": email}) == 1:
			return [email]
		return []
	addresses = {_email(frappe.conf.get("ngs_finance_followup_email") or "jianjun@athenomics.com")}
	owner = frappe.db.get_value("NGS Customer", customer, "account_owner")
	if owner:
		user = frappe.db.get_value("User", owner, ["enabled", "user_type", "email"], as_dict=True)
		if user and user.enabled and user.user_type == "System User":
			addresses.add(_email(user.email))
	return sorted(addr for addr in addresses if addr)


def _delivery_state(invoice):
	delivered, failures = [], []
	if uses_email(invoice):
		if invoice.email_sent_at:
			delivered.append(getdate(invoice.email_sent_at))
		else:
			email = frappe.db.get_value("Email Queue", {"reference_doctype": INVOICE, "reference_name": invoice.name},
				["name", "status"], as_dict=True, order_by="creation desc, name desc")
			if email and email.status == "Error":
				failures.append(email.name)
	if uses_portal(invoice):
		events = frappe.get_all(EVENT, filters={"invoice": invoice.name}, fields=["name", "attempt", "event",
			"recorded_at"], order_by="creation asc, name asc")
		rejected = {row.attempt for row in events if row.event == "Rejected"}
		delivered.extend(getdate(row.recorded_at) for row in events if row.event == "Submitted" and row.name not in rejected)
		latest = max(events, key=lambda row: (row.recorded_at, row.event != "Submitted", row.name), default=None)
		if latest and latest.event == "Rejected":
			failures.append(latest.name)
	return (min(delivered) if delivered else None), failures


def _low_state(policy, date):
	order = frappe.db.get_value("NGS Order", {"customer": policy.customer, "docstatus": ("<", 2),
		"status": ("in", sorted(ORDERS_WITH_VALUE - {"Completed"})), "purchase_authorization": ("is", "set")},
		["name", "po_number", "po_commitment"], as_dict=True, order_by="creation asc, name asc")
	next_amount = money(order.po_commitment) if order else Decimal("0.00")
	balance = available_prepayment(policy.customer, cutoff=date, order=order)
	return low_balance_trigger(balance, money(policy.minimum_balance), next_amount), balance


def _record_notice(category, customer, source, *, invoice=None, amount=None):
	name = "FNC-" + fingerprint(category, customer, source)
	if frappe.db.get_value(NOTICE, name, "name", for_update=True):
		return False
	recipients = _recipients(customer, category)
	if not recipients:
		return False
	if category == LOW:
		subject = "NGS prepayment balance"
		message = f"<p>Your available NGS prepayment balance is USD {amount:.2f}. Please contact the order team.</p>"
	elif category == PAST_DUE:
		subject = f"NGS invoice follow-up: {invoice}"
		message = f"<p>Invoice {escape(invoice)} remains unpaid more than 45 calendar days after delivery.</p>"
	else:
		subject = f"NGS invoice delivery needs attention: {invoice}"
		message = f"<p>Delivery of invoice {escape(invoice)} was rejected or failed. Review the delivery evidence in Desk.</p>"
	record = frappe.get_doc({"doctype": NOTICE, "category": category, "status": "Skipped",
		"customer": customer, "invoice": invoice, "source_event": source, "recipient": ", ".join(recipients),
	}).insert(ignore_permissions=True, set_name=name)
	mail = frappe.sendmail(recipients=recipients, sender=ORDER_EMAIL, subject=subject, message=message,
		delayed=True, now=False, reference_doctype=NOTICE, reference_name=name, add_unsubscribe_link=False)
	if not mail:
		record.db_set("last_error", "Email Queue did not accept the recipients.")
		return False
	record.db_set({"email_queue": mail.name, "status": "Queued"})
	return True


def _scan_invoices(date, customers=None):
	queued = 0
	filters = {"status": "Issued"}
	if customers is not None:
		filters["customer"] = ("in", customers)
	for name in frappe.get_all(INVOICE, filters=filters, pluck="name", order_by="name asc"):
		invoice = frappe.get_doc(INVOICE, name, for_update=True)
		if invoice.status != "Issued" or invoice.active_order != invoice.order:
			continue
		delivered, failures = _delivery_state(invoice)
		unpaid = money(invoice.total_amount) - invoice_allocated(name, cutoff=date, for_update=True)
		if needs_past_due_followup(date, delivered, unpaid):
			queued += int(_record_notice(PAST_DUE, invoice.customer, name, invoice=name))
		for event in failures:
			queued += int(_record_notice(FAILURE, invoice.customer, event, invoice=name))
	return queued


def _scan_prepayments(date, customers=None):
	queued = 0
	filters = {"enabled": 1}
	if customers is not None:
		filters["customer"] = ("in", customers)
	for name in frappe.get_all(POLICY, filters=filters, pluck="name", order_by="name asc"):
		policy = frappe.get_doc(POLICY, name, for_update=True)
		low, balance = _low_state(policy, date)
		if low and not policy.low_active:
			cycle = cint(policy.low_cycle) + 1
			if _record_notice(LOW, policy.customer, str(cycle), amount=balance):
				policy.db_set({"low_active": 1, "low_cycle": cycle})
				queued += 1
		elif not low and policy.low_active:
			policy.db_set("low_active", 0)
	return queued


def queue_finance_notices(as_of=None):
	if not _enabled():
		return 0
	date = getdate(as_of or today())
	return _scan_invoices(date) + _scan_prepayments(date)


def _still_applies(notice):
	date = getdate(today())
	if notice.category == LOW:
		policy = frappe.db.get_value(POLICY, {"customer": notice.customer}, "*", as_dict=True)
		return bool(policy and policy.enabled and str(policy.low_cycle) == notice.source_event
			and _low_state(policy, date)[0])
	if not notice.invoice:
		return False
	invoice = frappe.get_doc(INVOICE, notice.invoice, for_update=True)
	if invoice.status != "Issued" or invoice.active_order != invoice.order or invoice.customer != notice.customer:
		return False
	delivered, failures = _delivery_state(invoice)
	if notice.category == FAILURE:
		return notice.source_event in failures
	unpaid = money(invoice.total_amount) - invoice_allocated(invoice.name, cutoff=date, for_update=True)
	return notice.category == PAST_DUE and needs_past_due_followup(date, delivered, unpaid)


class FinanceEmailQueueGuardMixin:
	def send(self, *args, **kwargs):
		if self.reference_doctype != NOTICE:
			return super().send(*args, **kwargs)
		if not _enabled():
			return
		queue = frappe.get_doc("Email Queue", self.name, for_update=True)
		if (queue.status in ("Sending", "Sent") or queue.modified != self.modified
				or queue.reference_doctype != NOTICE or queue.reference_name != self.reference_name):
			return
		notice = frappe.db.get_value(NOTICE, queue.reference_name, "*", as_dict=True)
		addresses = sorted(row.recipient for row in queue.recipients)
		if (not notice or notice.status != "Queued" or notice.email_queue != queue.name
				or addresses != _recipients(notice.customer, notice.category) or not _still_applies(notice)):
			message = "Finance notice no longer matches the customer, recipients, or open balance."
			frappe.db.set_value("Email Queue", queue.name, {"status": "Error", "error": message})
			if notice and notice.email_queue == queue.name:
				frappe.db.set_value(NOTICE, notice.name, {"status": "Skipped", "last_error": message})
			return
		return super().send(*args, **kwargs)
