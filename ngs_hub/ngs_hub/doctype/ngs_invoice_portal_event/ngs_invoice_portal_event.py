"""Append-only evidence; writes go through the invoice delivery API."""

import frappe
from frappe import _
from frappe.model.document import Document

from ngs_hub.api.invoice_delivery import EVENT_TOKEN


class NGSInvoicePortalEvent(Document):
	def validate(self):
		if not self.is_new() or self.flags.get("invoice_portal_event_token") is not EVENT_TOKEN:
			self._immutable()

	def on_trash(self):
		self._immutable()

	def before_rename(self, olddn, newdn, merge=False):
		self._immutable()

	def _immutable(self):
		frappe.throw(_("Invoice portal evidence is append-only."), frappe.PermissionError)
