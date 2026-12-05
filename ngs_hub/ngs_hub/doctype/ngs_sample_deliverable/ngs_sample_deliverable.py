import frappe
from frappe import _
from frappe.model.document import Document


class NGSSampleDeliverable(Document):
	def validate(self):
		from ngs_hub.api.lims_handoff import RELEASE_TOKEN

		if not self.is_new() or self.flags.release_token is not RELEASE_TOKEN:
			frappe.throw(_("Only the sample release process may record a deliverable."), frappe.PermissionError)

	def on_trash(self):
		frappe.throw(_("Released deliverable records cannot be deleted."), frappe.PermissionError)
