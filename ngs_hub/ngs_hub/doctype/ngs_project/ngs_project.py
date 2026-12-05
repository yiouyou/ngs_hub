# Copyright (c) 2025, sz and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.naming import make_autoname
from frappe.utils import get_datetime, now_datetime


@frappe.whitelist(methods=["POST"])
def record_work_started(project_name):
	from ngs_hub.api.invoicing import require_invoice_staff
	from ngs_hub.api.sample_intake import PROJECT, TRANSFER, _staff_order, _verify_po

	require_invoice_staff()
	project = frappe.get_doc(PROJECT, project_name)
	project.check_permission("write")
	if project.docstatus == 2 or not project.intake_order or not project.intake_released_at:
		frappe.throw(_("Release this project through sample intake before recording lab work."))
	order = _staff_order(project.intake_order, for_update=True)
	project = frappe.get_doc(PROJECT, project_name, for_update=True)
	project.check_permission("write")
	if (project.docstatus == 2 or project.customer != order.customer or project.intake_order != order.name
		or not project.intake_released_at or not any(row.name == project.intake_order_item for row in order.items)):
		frappe.throw(_("The project no longer matches an order service released for lab work."))
	if not project.work_started_at:
		_verify_po(order)
		if not frappe.db.exists(TRANSFER, {"project": project.name, "customer": project.customer,
			"docstatus": ["<", 2], "intake_batch_key": ["is", "set"]}):
			frappe.throw(_("A confirmed sample receipt is required before recording lab work."))
		started = now_datetime()
		if started < get_datetime(project.intake_released_at):
			frappe.throw(_("The work cannot start before the intake release time."))
		project.db_set({"work_started_at": started, "work_started_by": frappe.session.user})
	return {"work_started_at": project.work_started_at, "work_started_by": project.work_started_by}


class NGSProject(Document):
	def validate(self):
		previous = self.get_doc_before_save()
		for field in ("work_started_at", "work_started_by"):
			if (self.get(field) or None) != ((previous.get(field) or None) if previous else None):
				frappe.throw(_("Use Record Work Started to record a project's first lab activity."))

	def before_insert(self):
		if not self.customer:
			frappe.throw(_("Customer is required to generate Project"))
		if not self.class_type:
			frappe.throw(_("Class Type is required to generate Project ID"))
		self.project_id = make_autoname(f"PRJ-{self.class_type}-.YY.-.MM.-.DD.-.###")
		self.name = self.project_id
