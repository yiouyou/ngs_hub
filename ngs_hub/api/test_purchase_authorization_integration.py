"""Local bench smoke test for the PO schema and locking reads. No external calls."""

from decimal import Decimal
from uuid import uuid4
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from ngs_hub.api import portal
from ngs_hub.api.purchase_authorization import AUTH, check_use, release, reserve
from ngs_hub.ngs_hub.doctype.ngs_order import ngs_order


def run_smoke_test():
	key = uuid4().hex[:12]
	customer = f"PO-TEST-LAB-{key}"
	frappe.db.savepoint("ngs_po_smoke")
	try:
		# Insert isolated source rows, avoiding customer sync and file/email side effects.
		for doctype, data in (
			("NGS Customer", {"name": customer, "full_name": "PO test laboratory"}),
			("File", {"name": f"PO-TEST-FILE-{key}", "file_name": f"{key}.pdf", "is_private": 1}),
			("NGS Quote", {"name": f"PO-TEST-QUOTE-{key}", "customer": customer, "status": "Draft"}),
			("NGS Quote", {"name": f"PO-TEST-QUOTE2-{key}", "customer": customer, "status": "Draft"}),
			("NGS Quote", {"name": f"PO-TEST-PORTAL-{key}", "customer": customer, "status": "Draft"}),
			("File", {"name": f"PO-TEST-SAMPLE-{key}", "file_name": f"{key}.csv", "file_size": 32,
				"file_url": f"/private/files/{key}.csv", "is_private": 1, "owner": frappe.session.user}),
		):
			frappe.get_doc({"doctype": doctype, **data}).db_insert()
		auth = frappe.get_doc({
			"doctype": AUTH, "kind": "Blanket", "status": "Active",
			"source_file": f"PO-TEST-FILE-{key}", "customer": customer,
			"issuer": f"BUYER-{key}", "po_number": "0001", "valid_from": today(),
			"valid_until": add_days(today(), 30), "currency": "USD", "ceiling": 10000,
			"authorized_services": "WGS_30X", "review_notes": "Synthetic isolated test",
		}).insert(ignore_permissions=True)
		order = frappe._dict(
			name=f"PO-TEST-ORDER-{key}", customer=customer, purchase_authorization=auth.name,
			quote=f"PO-TEST-QUOTE-{key}", status="Submitted",
			items=[frappe._dict(service="WGS_30X", amount=2400, quantity=1)],
		)
		reserve(order, None)
		assert order.po_number == "0001"
		second = frappe._dict(order, quote=f"PO-TEST-QUOTE2-{key}")
		second.get("items")[0].amount = 1800
		reserve(second, None)
		locked = frappe.db.get_value(AUTH, auth.name, "*", as_dict=True, for_update=True)
		assert Decimal(str(locked.used_amount)) == 4200
		try:
			check_use(locked, customer, second.quote, second.get("items"), 5800.01)
		except frappe.ValidationError:
			pass
		else:
			raise AssertionError("Overspent authorization")
		release(order, frappe._dict(order))
		assert Decimal(str(frappe.db.get_value(AUTH, auth.name, "used_amount"))) == 1800
		service = frappe.db.get_value("NGS Service Catalog", {"service_code": "WGS_30X"}, "name")
		assert service, "The local test site must have the WGS catalog entry"
		assert service == "WGS_30X", "Smoke fixture expects service names to be their catalog codes"
		quote = f"PO-TEST-PORTAL-{key}"
		frappe.get_doc({
			"doctype": "NGS Quote Item", "name": f"PO-TEST-ROW-{key}",
			"parent": quote, "parenttype": "NGS Quote", "parentfield": "items",
			"service": service, "project_type": "WGS", "sample_type": "DNA",
			"quantity": 1, "unit_price": 399, "amount": 399, "idx": 1,
		}).db_insert()
		payload = {"quote": quote, "sample_registration_form": f"/private/files/{key}.csv"}
		with (patch.object(portal, "get_current_customer", return_value=customer),
			patch.object(portal, "notify_order_created") as notify,
			patch.object(ngs_order, "sync_ngs_order_to_sales_order"),
			patch.object(ngs_order, "sync_ngs_order_to_frappe_crm_deal")):
			try:
				portal.create_order({**payload, "no_po": 1})
			except frappe.ValidationError:
				pass
			else:
				raise AssertionError("The no-PO request must be rejected")
			result = portal.create_order({**payload, "purchase_authorization": auth.name})
			assert frappe.db.get_value("NGS Order", result["name"], "po_number") == "0001"
			assert portal.create_order({**payload, "purchase_authorization": auth.name}) == result
			notify.assert_called_once()
		assert Decimal(str(frappe.db.get_value(AUTH, auth.name, "used_amount"))) == 2199
		return {"registered": True, "two_commitments": "4200.00", "remaining": "5800.00",
			"after_release": "1800.00", "portal_conversion": "399.00", "replay_charges_once": True}
	finally:
		frappe.db.rollback(save_point="ngs_po_smoke")
