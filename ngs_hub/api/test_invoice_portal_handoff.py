"""Focused tests for the internal Portal ToDo, without a site or mail transport."""

from datetime import datetime
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from ngs_hub.api import invoice_delivery as delivery
from ngs_hub.api import invoicing

OWNER = "owner@example.invalid"
ISSUER = "issuer@example.invalid"
WHEN = datetime(2026, 12, 5, 12)


class Row(dict):
	__getattr__ = dict.__getitem__


class TestInvoicePortalHandoff(TestCase):
	def setUp(self):
		self.invoice = Row(
			doctype="NGS Invoice",
			name="INV-1",
			invoice_delivery_method="Portal",
			status="Issued",
			order="ORD-1",
			active_order="ORD-1",
			customer="CUS-1",
			generated_by=ISSUER,
			pdf_sha256="digest",
		)
		self.invoice.add_comment = Mock()
		self.order = Row(doctype="NGS Order", name=self.invoice.order)
		self.customer = Row(doctype="NGS Customer", name=self.invoice.customer, account_owner=OWNER)
		self.users = {user: Row(enabled=1, user_type="System User") for user in (OWNER, ISSUER)}
		self.roles = {OWNER: ["NGS Internal Staff"], ISSUER: ["System Manager"]}
		self.denied = set()
		self.todos = {}
		self.events = []
		self.writes = []
		self.frappe = Mock()
		self.frappe.session.user = ISSUER
		self.frappe.get_roles.side_effect = self.roles.get
		self.frappe.has_permission.side_effect = (
			lambda doctype, ptype, *, user, **kwargs: (user, doctype, ptype) not in self.denied
		)
		self.frappe.get_doc.side_effect = self.get_doc
		self.frappe.db.get_value.side_effect = self.get_value
		self.frappe.db.get_values.side_effect = self.get_events
		self.frappe.db.set_value.side_effect = self.set_invoice
		self.frappe.throw.side_effect = frappe.ValidationError
		self.frappe.sendmail.side_effect = AssertionError("Portal handoff must not send mail")
		self.enterContext(patch.object(delivery, "frappe", self.frappe))
		self.enterContext(patch.object(delivery, "now_datetime", return_value=WHEN))
		self.enterContext(patch.object(invoicing, "require_invoice_staff"))
		self.access = self.enterContext(
			patch.object(
				invoicing,
				"_invoice_access",
				side_effect=lambda *args, **kwargs: (self.invoice, self.order),
			)
		)
		self.pdf = self.enterContext(patch.object(invoicing, "_stored_pdf"))
		self.addCleanup(self.frappe.sendmail.assert_not_called)

	def get_value(self, doctype, name, fields, *, as_dict, for_update=False):
		self.assertTrue(as_dict)
		if doctype == "User":
			return self.users.get(name)
		self.assertEqual(doctype, "ToDo")
		self.assertTrue(for_update)
		task = self.todos.get(name)
		return Row({field: task[field] for field in fields}) if task else None

	def get_events(self, doctype, filters, fields, *, as_dict, for_update, **kwargs):
		self.assertEqual(doctype, delivery.EVENT)
		self.assertEqual(filters, {"invoice": self.invoice.name})
		self.assertEqual(for_update, self.access.call_args.kwargs["lock"])
		return list(self.events)

	def set_invoice(self, doctype, name, values, *, update_modified):
		self.assertEqual((doctype, name, update_modified), ("NGS Invoice", self.invoice.name, False))
		self.invoice.update(values)

	def get_doc(self, values, name=None, *, for_update=False):
		if values == "ToDo":
			self.assertTrue(for_update)
			return self.todos[name]
		doc = Row(values)
		doc.flags = Mock()
		doc.insert = Mock(side_effect=lambda **kwargs: self.insert(doc, **kwargs))
		doc.db_set = Mock(side_effect=lambda field, value: self.update_todo(doc, field, value))
		doc.update_in_reference = Mock()
		return doc

	def insert(self, doc, *, ignore_permissions, set_name):
		self.assertTrue(ignore_permissions)
		doc.name = set_name
		if doc.doctype == "ToDo":
			self.assertNotIn(set_name, self.todos)
			self.todos[set_name] = doc
		else:
			self.assertEqual(doc.doctype, delivery.EVENT)
			self.assertIs(doc.flags.invoice_portal_event_token, delivery.EVENT_TOKEN)
			self.events.append(doc)
		return doc

	def update_todo(self, doc, field, value):
		self.assertEqual(field, "status")
		self.writes.append((doc.name, doc.status, value))
		doc[field] = value

	def issue(self):
		delivery.create_portal_handoff(self.invoice, self.order, self.customer)
		self.assertEqual(len(self.todos), 1)
		return next(iter(self.todos.values()))

	def test_one_task_closes_reopens_and_cancels_with_audit_and_no_mail(self):
		task = self.issue()
		self.assertEqual((task.allocated_to, task.assigned_by, task.status), (OWNER, ISSUER, "Open"))
		self.assertEqual((task.reference_type, task.reference_name), ("NGS Invoice", self.invoice.name))
		self.assertIs(self.issue(), task)
		submit = delivery.record_portal_submission
		decide = delivery.record_portal_decision
		first = submit(self.invoice.name, "first")
		self.access.assert_called_with(self.invoice.name, "write", lock=True)
		self.assertEqual(task.status, "Closed")
		self.assertEqual(first, submit(self.invoice.name, "first"))
		self.assertIs(self.issue(), task)
		self.assertEqual(task.status, "Closed")

		args = (self.invoice.name, first["open_attempt"], "Rejected", "decision", "review required")
		rejected = decide(*args)
		self.assertEqual(task.status, "Open")
		self.assertEqual(rejected, submit(self.invoice.name, "first"))
		self.assertEqual(task.status, "Open")
		second = submit(self.invoice.name, "second")
		self.assertEqual(task.status, "Closed")
		with self.assertRaises(frappe.ValidationError):
			decide(*args[:-1], "conflicting evidence")
		self.assertEqual(decide(*args)["status"], "Submitted")
		self.assertEqual(task.status, "Closed")
		self.assertFalse(self.invoice.get("delivery_succeeded_at"))
		with self.assertRaises(frappe.ValidationError):
			decide(self.invoice.name, first["open_attempt"], "Accepted", "stale")
		decide(self.invoice.name, second["open_attempt"], "Accepted", "accepted")
		self.assertEqual(self.invoice.delivery_succeeded_at, WHEN)
		self.assertEqual(task.status, "Closed")

		self.invoice.update(status="Void", active_order=None)
		delivery.cancel_portal_handoff(self.invoice)
		delivery.cancel_portal_handoff(self.invoice)
		self.assertEqual(task.status, "Cancelled")
		with self.assertRaises(frappe.ValidationError):
			submit(self.invoice.name, "after-void")
		self.assertEqual(
			self.writes,
			[
				(task.name, "Open", "Closed"),
				(task.name, "Closed", "Open"),
				(task.name, "Open", "Closed"),
				(task.name, "Closed", "Cancelled"),
			],
		)
		self.assertEqual(task.update_in_reference.call_count, 4)
		comments = [call.args for call in self.invoice.add_comment.call_args_list]
		self.assertEqual(len(comments), 4)
		for event, comment in zip(self.events[:3], comments[:3], strict=True):
			self.assertEqual(comment[0], "Info")
			self.assertIn(event.name, comment[1])
		self.assertIn("invoice voided", comments[-1][1])
		self.assertEqual(self.pdf.call_count, 2)

	def test_invalid_or_unpermitted_account_owner_falls_back_for_both(self):
		self.invoice["invoice_delivery_method"] = "Both"
		for account, roles, denied in (
			(None, [], set()),
			(Row(enabled=0, user_type="System User"), ["System Manager"], set()),
			(Row(enabled=1, user_type="Website User"), ["NGS Internal Staff"], set()),
			(Row(enabled=1, user_type="System User"), ["Accounts User"], set()),
			(
				Row(enabled=1, user_type="System User"),
				["NGS Internal Staff"],
				{(OWNER, "NGS Order", "write")},
			),
		):
			with self.subTest(account=account, roles=roles, denied=denied):
				self.users[OWNER], self.roles[OWNER], self.denied = account, roles, denied
				self.assertEqual(self.issue().allocated_to, ISSUER)
				self.todos.clear()

	def test_no_eligible_assignee_fails_before_creating_task(self):
		self.users.clear()
		with self.assertRaises(frappe.ValidationError):
			delivery.create_portal_handoff(self.invoice, self.order, self.customer)
		self.assertFalse(self.todos)

	def test_email_only_does_not_use_todos(self):
		self.invoice["invoice_delivery_method"] = "Email"
		delivery.create_portal_handoff(self.invoice, self.order, self.customer)
		delivery.cancel_portal_handoff(self.invoice)
		self.frappe.db.get_value.assert_not_called()
		self.frappe.get_doc.assert_not_called()

	def test_reissue_gets_a_new_task_without_reopening_void_task(self):
		first = self.issue()
		self.invoice.update(status="Void", active_order=None)
		delivery.cancel_portal_handoff(self.invoice)
		reissued = Row(self.invoice, name="INV-2", status="Issued", active_order=self.order.name)
		delivery.create_portal_handoff(reissued, self.order, self.customer)
		second = self.todos[delivery._handoff_name(reissued)]
		self.assertEqual(first.status, "Cancelled")
		self.assertEqual((second.status, second.reference_name), ("Open", reissued.name))

	def test_legacy_invoice_keeps_evidence_without_changing_manual_todo(self):
		manual = Row(status="Open", reference_type="NGS Invoice", reference_name=self.invoice.name)
		self.todos["manual"] = manual
		attempt = delivery.record_portal_submission(self.invoice.name, "legacy")["open_attempt"]
		decision = delivery.record_portal_decision(
			self.invoice.name, attempt, "Rejected", "receipt", "rejected"
		)
		self.invoice.update(status="Void", active_order=None)
		delivery.cancel_portal_handoff(self.invoice)
		self.assertEqual(delivery.portal_history(self.invoice.name), decision)
		self.assertEqual(self.todos, {"manual": manual})
		self.assertEqual(manual.status, "Open")
		self.assertFalse(self.writes)
		self.invoice.add_comment.assert_not_called()
