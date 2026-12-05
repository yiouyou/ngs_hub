import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from datetime import date
from decimal import Decimal


class ValidationError(Exception):
	pass


class Row(dict):
	__getattr__ = dict.get
	__setattr__ = dict.__setitem__


def throw(message, error=ValidationError):
	raise error(message)


fake = SimpleNamespace(
	_=lambda message: message, throw=throw, PermissionError=PermissionError, db=Mock(),
	session=SimpleNamespace(user="customer@example.invalid"),
	whitelist=lambda **kwargs: lambda method: method,
)
path = Path(__file__).resolve().parents[1] / "ngs_hub/api/purchase_authorization.py"
spec = importlib.util.spec_from_file_location("po_under_test", path)
po = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {
	"frappe": fake,
	"frappe.utils": SimpleNamespace(getdate=lambda value: date.fromisoformat(str(value)), today=lambda: "2026-06-12"),
}):
	spec.loader.exec_module(po)


class PurchaseAuthorizationTest(unittest.TestCase):
	def setUp(self):
		fake.db.reset_mock(side_effect=True, return_value=True)
		self.auth = Row(name="B1", kind="Blanket", status="Active", customer="LAB-A", currency="USD",
			valid_from="2026-01-01", valid_until="2026-12-31", authorized_services="WGS_30X\n",
			ceiling="10000.00", used_amount="0", per_order_limit="5000", po_number="0001")
		self.items = [Row(service="WGS_30X", quantity=1, amount=2400)]

	def check(self, amount=2400, **kwargs):
		return po.check_use(self.auth, kwargs.pop("customer", "LAB-A"), kwargs.pop("quote", "Q1"),
			kwargs.pop("items", self.items), amount, **kwargs)

	def test_two_calls_and_adjustment(self):
		self.auth.used_amount = self.check()
		self.auth.used_amount = self.check(1800)
		self.assertEqual(self.auth.used_amount, Decimal("4200.00"))
		self.assertEqual(self.check(2500, previous=2400), Decimal("4300.00"))

	def test_limits_and_buyer_scope(self):
		self.auth.used_amount = "8100"
		for amount in (1900.01, 5001, 0, "Infinity"):
			with self.subTest(amount=amount), self.assertRaises(ValidationError):
				self.check(amount)
		self.assertEqual(self.check(1900), Decimal("10000.00"))
		with self.assertRaises(PermissionError):
			self.check(customer="LAB-B")
		with self.assertRaises(ValidationError):
			self.check(100, items=[Row(service="RNA")])

	def test_inactive_expired_pending_and_non_usd(self):
		for field, value in (("status", "Pending"), ("status", "Revoked"),
			("valid_until", "2026-06-11"), ("valid_from", "2026-06-13"),
			("valid_from", None), ("currency", "CAD")):
			with self.subTest(field=field, value=value), patch.dict(self.auth, {field: value}), self.assertRaises(ValidationError):
				self.check()

	def test_standard_po_requires_its_quote(self):
		self.auth.update(kind="Standard", quote="Q1")
		with self.assertRaises(ValidationError):
			self.check(quote="Q2")
		self.assertEqual(self.check(), Decimal("2400.00"))

	def test_reserve_locks_quote_then_po_and_preserves_po_number(self):
		fake.db.get_value.side_effect = [Row(status="Draft", order=None), self.auth]
		order = Row(name="ORD", purchase_authorization="B1", quote="Q1", customer="LAB-A",
			status="Submitted", items=self.items)
		po.reserve(order, None)
		self.assertEqual(order.po_commitment, Decimal("2400.00"))
		self.assertEqual(order.po_number, "0001")
		self.assertEqual([call.args[0] for call in fake.db.get_value.call_args_list],
			["NGS Quote", po.AUTH])
		self.assertTrue(all(call.kwargs["for_update"] for call in fake.db.get_value.call_args_list))
		fake.db.set_value.assert_called_once_with(po.AUTH, "B1", "used_amount", Decimal("2400.00"), update_modified=False)

	def test_duplicate_quote_does_not_reserve(self):
		fake.db.get_value.return_value = Row(status="Converted to Order", order="ORD")
		with self.assertRaises(ValidationError):
			po.reserve(Row(purchase_authorization="B1", quote="Q1"), None)
		fake.db.set_value.assert_not_called()

	def test_cancellation_cannot_release_invoiced_order_and_releases_once(self):
		order = Row(name="ORD", purchase_authorization="B1", po_commitment=2400)
		fake.db.exists.return_value = True
		with self.assertRaises(ValidationError):
			po.release(order, Row(order))
		fake.db.exists.return_value = False
		fake.db.get_value.return_value = Row(name="B1", used_amount=4200)
		po.release(order, Row(order))
		po.release(order, Row(order))
		fake.db.set_value.assert_called_once_with(po.AUTH, "B1", "used_amount", Decimal("1800.00"), update_modified=False)

	def test_pending_review_and_wrong_owner_files_cannot_be_used_as_authorization(self):
		with self.assertRaises(ValidationError):
			po.reserve(Row(purchase_authorization=None, quote="Q1"), None)
		fake.db.get_value.return_value = None
		with self.assertRaises(PermissionError):
			po.checked_private_file("/private/files/not-mine.pdf")
		self.assertEqual(fake.db.get_value.call_args.args[1]["owner"], fake.session.user)
		fake.db.set_value.assert_not_called()

	def test_received_private_po_attachment_only_queues_after_commit(self):
		file = Row(name="FILE", is_private=1, attached_to_doctype="Communication",
			attached_to_name="EMAIL", file_name="PO.cxml")
		with patch.object(fake, "enqueue", create=True) as enqueue:
			po.queue_purchase_attachment(file)
			po.queue_purchase_attachment(Row(file, is_private=0))
			po.queue_purchase_attachment(Row(file, file_name="tracking.gif"))
			enqueue.assert_called_once_with(po.stage_purchase_email, file_name="FILE", enqueue_after_commit=True)
