from urllib.parse import urlencode

import frappe

no_cache = 1


def get_context(context):
	if frappe.session.user == "Guest":
		target = "/ngs_account"
		project = frappe.form_dict.get("project")
		if frappe.form_dict.get("tab") == "projects" and isinstance(project, str) and 0 < len(project) <= 140:
			target += "?" + urlencode({"tab": "projects", "project": project})
		frappe.local.flags.redirect_location = "/login?" + urlencode({"redirect-to": target})
		raise frappe.Redirect
	if frappe.db.get_value("User", frappe.session.user, "user_type") == "System User":
		frappe.local.flags.redirect_location = "/app"
		raise frappe.Redirect
	context.title = "Athenomics Account"
