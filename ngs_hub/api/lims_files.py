"""Keep the reserved offline deliverable URLs from being attached elsewhere."""

import posixpath
import re

import frappe
from frappe import _

from ngs_hub.api.lims_handoff import DELIVERABLE, RELEASE_TOKEN

ARTIFACT_FILENAME = re.compile(r"DRV-[0-9a-f]{64}[A-Za-z0-9_-]*\.txt")


def _reserved(file):
	for field in ("file_url", "file_name", "thumbnail_url"):
		if ARTIFACT_FILENAME.fullmatch(posixpath.basename((file.get(field) or "").split("?")[0])):
			return True
	return file.attached_to_doctype == DELIVERABLE


class DeliverableFileGuardMixin:
	def validate(self):
		previous = self.get_doc_before_save()
		if (_reserved(self) or (previous and _reserved(previous))) and not (
				self.is_new() and self.flags.release_token is RELEASE_TOKEN and self.is_private
				and self.attached_to_doctype == DELIVERABLE and self.attached_to_field == "artifact_url"):
			frappe.throw(_("This deliverable file belongs to its original private release."), frappe.PermissionError)
		return super().validate()

	def on_trash(self):
		if _reserved(self):
			frappe.throw(_("A published deliverable file cannot be removed."), frappe.PermissionError)
		return super().on_trash()
