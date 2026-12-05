import frappe
from frappe.model.document import Document

from ngs_hub.api.bank_refunds import REFUND_TOKEN


class NGSBankRefund(Document):
	def validate(self):
		if not self.is_new() or self.flags.bank_refund_token is not REFUND_TOKEN:
			frappe.throw("Bank refund records are immutable.", frappe.PermissionError)

	def on_trash(self):
		frappe.throw("Bank refund records cannot be deleted.", frappe.PermissionError)
