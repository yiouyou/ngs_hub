import frappe
from frappe.model.document import Document

from ngs_hub.api.purchase_authorization import money


class NGSPrepaymentPolicy(Document):
	def validate(self):
		self.minimum_balance = money(self.minimum_balance)
		previous = self.get_doc_before_save()
		if previous and previous.customer != self.customer:
			frappe.throw("A prepayment policy cannot change customer.")
		self.low_active = previous.low_active if previous else 0
		self.low_cycle = previous.low_cycle if previous else 0
