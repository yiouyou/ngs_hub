import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate

from ngs_hub.api.purchase_authorization import AUTH, identity_key, money, service_codes


class NGSPurchaseAuthorization(Document):
	def validate(self):
		old = frappe.db.get_value(AUTH, self.name, "*", as_dict=True, for_update=True) if not self.is_new() else None
		self.used_amount = old.used_amount if old else 0
		if old:
			for field in ("source_key", "source_email", "identity_key"):
				self.set(field, old.get(field))
		elif not self.flags.from_po_intake:
			self.source_key = None
			self.source_email = None
		self.issuer = (self.issuer or "").strip()
		self.po_number = (self.po_number or "").strip()
		if old and old.identity_key:
			for field in ("kind", "customer", "issuer", "po_number", "quote"):
				if (self.get(field) or "") != (old.get(field) or ""):
					frappe.throw(_("A registered PO cannot change its identity or authorized customer."))
		if old and money(old.used_amount) and self.status == "Pending":
			frappe.throw(_("A PO with commitments cannot return to Pending. Revoke it instead."))
		if self.status != "Active":
			return
		if not all((self.customer, self.issuer, self.po_number, self.review_notes, self.valid_from, self.valid_until)):
			frappe.throw(_("Record the buyer, authorized customer, PO number, dates and verification evidence."))
		if self.currency != "USD" or money(self.ceiling) <= 0 or money(self.ceiling) < money(self.used_amount):
			frappe.throw(_("The USD authorization must be positive and cover all commitments."))
		if getdate(self.valid_from) > getdate(self.valid_until):
			frappe.throw(_("The PO end date cannot be before the start date."))
		if money(self.per_order_limit) > money(self.ceiling):
			frappe.throw(_("The per-order limit cannot exceed the PO authorization."))
		if not frappe.db.get_value("File", self.source_file, "is_private"):
			frappe.throw(_("Record a private copy of the original PO."))
		if self.kind == "Standard":
			if not self.quote or frappe.db.get_value("NGS Quote", self.quote, "customer") != self.customer:
				frappe.throw(_("A standard PO must identify a quote for the authorized customer."))
		elif self.quote or not service_codes(self.authorized_services):
			frappe.throw(_("A blanket PO must list authorized service codes and cannot be tied to one quote."))
		self.identity_key = identity_key(self.issuer, self.po_number)
		if old and old.identity_key:
			changed = any(str(old.get(f) or "") != str(self.get(f) or "") for f in
				("source_file", "authorized_services", "valid_from", "valid_until"))
			changed = changed or any(money(old.get(f)) != money(self.get(f)) for f in ("per_order_limit", "ceiling"))
			if changed and (not self.revision or self.revision == old.revision or self.source_file == old.source_file):
				frappe.throw(_("Attach the revised PO and enter its new revision before changing authorization terms."))

	def on_trash(self):
		frappe.throw(_("Purchase authorization records must be retained. Revoke the record instead."))
