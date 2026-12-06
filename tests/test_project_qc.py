"""Exercise customer QC summaries against synthetic rows without a Frappe site."""

import importlib.util
import sys
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


class Row(dict):
	__getattr__ = dict.get


def throw(message, error):
	raise error(message)


intake = SimpleNamespace(PROJECT="NGS Project", SAMPLE="NGS Sample Info", TRANSFER="NGS Sample Transfer")
path = Path(__file__).resolve().parents[1] / "ngs_hub/api/project_qc.py"
spec = importlib.util.spec_from_file_location("project_qc_under_test", path)
qc = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {
	"frappe": SimpleNamespace(_=str, whitelist=lambda **kwargs: lambda fn: fn),
	"frappe.utils": SimpleNamespace(now_datetime=Mock()),
	"ngs_hub.api.sample_intake": intake,
}):
	spec.loader.exec_module(qc)


class ProjectQCTest(unittest.TestCase):
	def setUp(self):
		self.rows = defaultdict(list)
		self.frappe = SimpleNamespace(
			session=SimpleNamespace(user="owner@example.invalid"), get_all=Mock(side_effect=self.get_all),
			db=SimpleNamespace(get_value=Mock(side_effect=self.get_value)), local=SimpleNamespace(response=SimpleNamespace()),
			get_doc=Mock(), throw=throw, PermissionError=PermissionError,
		)
		frappe_patch = patch.object(qc, "frappe", self.frappe)
		frappe_patch.start()
		self.addCleanup(frappe_patch.stop)
		self.rows["NGS Customer"] = [Row(name="OWNER", email=self.frappe.session.user),
			Row(name="OTHER", email="other@example.invalid")]
		self.rows[qc.PROJECT] = [Row(name="P1", customer="OWNER", docstatus=1, intake_expected_samples='["A", "B"]'),
			Row(name="EMPTY", customer="OWNER", docstatus=1), Row(name="FOREIGN", customer="OTHER", docstatus=1)]
		self.rows[qc.TRANSFER] = [Row(name="T1", project="P1", customer="OWNER", docstatus=1)]
		self.rows[qc.SAMPLE] = [Row(name="S1", project="P1", sample_transfer="T1", customer="OWNER", docstatus=1,
			intake_sample_id="A", intake_sample_key="SYNTHETIC-KEY")]

	def get_all(self, doctype, *, filters, fields=None, pluck=None, limit_page_length=None, **kwargs):
		def matches(actual, expected):
			if not isinstance(expected, tuple):
				return actual == expected
			operator, value = expected
			if operator == "<":
				return actual < value
			if operator == "in":
				return actual in value
			raise AssertionError(f"Unsupported filter: {expected!r}")

		rows = [row for row in self.rows[doctype] if all(matches(row[field], value) for field, value in filters.items())]
		rows = rows[:limit_page_length]
		if pluck:
			return [row[pluck] for row in rows]
		return [Row((field, row.get(field)) for field in fields) for row in rows] if fields else rows

	def get_value(self, doctype, filters, fields, **kwargs):
		if doctype == "User":
			return filters
		if isinstance(filters, str):
			filters = {"name": filters}
		rows = self.get_all(doctype, filters=filters)
		if rows:
			return rows[0].get(fields) if isinstance(fields, str) else Row((field, rows[0].get(field)) for field in fields)
		return None

	def library(self, name, status, *, code="dna", released=True, docstatus=1, **overrides):
		row = Row(name=name, customer="OWNER", project="P1", sample_transfer="T1", sample_info="S1",
			docstatus=docstatus, qc_status=status, customer_qc_released_at="2026-01-01" if released else None)
		row.update(overrides)
		self.rows[qc.LIBRARIES[code]].append(row)

	def projects(self, customer="OWNER", selected_project=None):
		with patch.dict(sys.modules, {"ngs_hub.api.lims_handoff": SimpleNamespace(
			customer_deliverables=lambda *args: defaultdict(list),
		)}):
			return {row["name"]: row for row in qc.customer_projects(customer, selected_project)}

	def test_sample_status_matrix(self):
		for published, incomplete, outcome in (
			((), False, "Pending"), ((), True, "Pending"), (("PASS",), False, "PASS"),
			(("PASS", "PASS"), False, "PASS"), (("FAIL",), False, "FAIL"),
			(("PASS", "FAIL"), False, "FAIL"), (("PASS",), True, "Pending"),
			(("FAIL",), True, "FAIL"), (("FAIL", "PASS"), True, "FAIL"),
		):
			with self.subTest(published=published, incomplete=incomplete):
				for doctype in qc.LIBRARIES.values():
					self.rows[doctype].clear()
				for index, status in enumerate(published):
					self.library(f"RESULT-{index}", status, code=("dna", "rna")[index])
				if incomplete:
					self.library("UNRELEASED", "FAIL", code="meta", released=False, qc_result="/private/files/hidden.pdf")
				projects = self.projects()
				project = projects["P1"]
				self.assertEqual(project["sample_qc"], {status: int(status == outcome) for status in ("PASS", "FAIL", "Pending")})
				self.assertEqual((project["received"], project["with_results"], project["pending"],
					project["published_libraries"], project["expected"], project["not_received"]),
					(1, int(bool(published)), int(not published), len(published), 2, 1))
				self.assertEqual(projects["EMPTY"]["sample_qc"], {"PASS": 0, "FAIL": 0, "Pending": 0})
				self.assertNotIn("UNRELEASED", str(project))
				self.assertNotIn("/private/files/", str(project))
		self.assertFalse(any(call.args[0] == "File" for call in self.frappe.db.get_value.call_args_list))

	def test_multiple_samples_contribute_once_to_outcomes_and_result_coverage(self):
		for name in ("S2", "S3", "S4"):
			self.rows[qc.SAMPLE].append(Row(self.rows[qc.SAMPLE][0], name=name, intake_sample_id=name))
		self.library("PASS-1", "PASS")
		self.library("PASS-2", "PASS", code="rna")
		self.library("FAIL-2", "FAIL", sample_info="S2")
		self.library("PASS-3", "PASS", sample_info="S3")
		self.library("PENDING-3", None, released=False, sample_info="S3")

		project = self.projects()["P1"]
		self.assertEqual(project["sample_qc"], {"PASS": 1, "FAIL": 1, "Pending": 2})
		self.assertEqual((project["received"], project["with_results"], project["pending"], project["published_libraries"]),
			(4, 3, 1, 4))

	def test_only_active_consistently_linked_libraries_can_affect_rollup(self):
		self.library("RELEASED", "PASS", project=None, sample_transfer=None)
		self.library("CANCELLED", "FAIL", docstatus=2)
		self.library("BAD-PROJECT", "FAIL", project="EMPTY")
		self.library("BAD-TRANSFER", "FAIL", sample_transfer="MISMATCH")
		self.library("BAD-CUSTOMER", "FAIL", customer="OTHER")
		self.assertEqual(self.projects()["P1"]["sample_qc"], {"PASS": 1, "FAIL": 0, "Pending": 0})

	def test_incomplete_status_does_not_disclose_unpublished_outcome_or_artifact(self):
		self.library("RELEASED", "PASS")
		for name, status, docstatus, released in (
			("UNRELEASED-PASS", "PASS", 1, False), ("UNRELEASED-FAIL", "FAIL", 1, False),
			("DRAFT-WITH-RELEASE", "FAIL", 0, True), ("NONFINAL-WITH-RELEASE", None, 1, True),
		):
			with self.subTest(name=name):
				self.rows[qc.LIBRARIES["singlecell"]].clear()
				self.library(name, status, code="singlecell", docstatus=docstatus, released=released,
					qc_result="/private/files/hidden.pdf", qc_fig="/private/files/hidden.png")
				project = self.projects()["P1"]
				self.assertEqual(project["sample_qc"], {"PASS": 0, "FAIL": 0, "Pending": 1})
				self.assertEqual(project["published_libraries"], 1)
				self.assertEqual(project["batches"][0]["samples"][0]["results"], [
					{"name": "RELEASED", "status": "PASS", "published_at": "2026-01-01"},
				])
				with self.assertRaises(PermissionError):
					qc.download_library_qc("singlecell", name, "report")
		self.frappe.get_doc.assert_not_called()

	def test_website_user_scope_and_published_private_report(self):
		url = "/private/files/synthetic.pdf"
		self.library("RELEASED", "PASS", qc_result=url)
		self.rows["File"] = [Row(name="FILE", file_url=url, is_private=1, attached_to_doctype=qc.LIBRARIES["dna"],
			attached_to_name="RELEASED", attached_to_field="qc_result")]
		content = b"\x00\xffsynthetic"
		read_content = Mock(return_value=content)
		self.frappe.get_doc.return_value = SimpleNamespace(file_name="synthetic.pdf", get_content=read_content)
		projects = self.projects(selected_project="FOREIGN")
		self.assertNotIn("FOREIGN", projects)
		result = projects["P1"]["batches"][0]["samples"][0]["results"][0]
		self.assertEqual(result["report"], "/api/method/ngs_hub.api.project_qc.download_library_qc?"
			"library_type=dna&library_name=RELEASED&artifact=report")
		self.assertNotIn(url, str(projects))
		qc.download_library_qc("dna", "RELEASED", "report")
		self.assertEqual(self.frappe.local.response.filecontent, content)
		read_content.assert_called_once_with(encodings=())
		self.frappe.get_doc.assert_called_once_with("File", "FILE")

		self.frappe.session.user = "other@example.invalid"
		self.assertEqual(self.projects(selected_project="P1"), {})
		self.assertNotIn("P1", self.projects("OTHER", selected_project="P1"))
		with self.assertRaises(PermissionError):
			qc.download_library_qc("dna", "RELEASED", "report")
		self.frappe.get_doc.assert_called_once()

		self.frappe.session.user = "Guest"
		with self.assertRaises(PermissionError):
			self.projects()
