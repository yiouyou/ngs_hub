"""Rollback-only coverage for catalog additions across the PO and invoice boundary."""

from decimal import Decimal
from unittest.mock import patch

import frappe

from ngs_hub.api import invoicing, order_adjustments
from ngs_hub.api.test_phase2_intake_integration import _receive, _rejected, _require_local, _setup
from ngs_hub.api.test_invoice_completion_integration import _config
from ngs_hub.ngs_hub.doctype.ngs_order import ngs_order


def run_local_catalog_billing():
	_require_local()
	actor = frappe.session.user
	frappe.set_user("Administrator")
	frappe.db.savepoint("ngs_catalog_invoice_gap")
	company = invoicing._json({field: "Synthetic " + field for field in (*invoicing.COMPANY_FIELDS, *invoicing.BANK_FIELDS)})
	try:
		with (patch.object(ngs_order, "sync_ngs_order_to_sales_order"),
			patch.object(ngs_order, "sync_ngs_order_to_frappe_crm_deal"),
			patch.object(invoicing, "_company_snapshot", return_value=company)):
			context, order, key = _setup()
			_config(order.customer, "Portal")
			service = "SYNTH-ADMIN-" + key
			frappe.get_doc({"doctype": "NGS Service Catalog", "name": service, "service_code": service,
				"service_name": "Synthetic administrative service", "enabled": 1, "service_group": "Custom",
				"project_type": "Custom Project", "unit_price": 25, "currency": "USD"}).db_insert()
			addition = {"service": service, "quantity": 2}
			options = {"catalog_item": addition, "reason": "Synthetic catalog adjustment"}
			_rejected(frappe.ValidationError, order_adjustments.adjust_order, order.name, **options)
			auth = frappe.get_doc("NGS Purchase Authorization", order.purchase_authorization)
			frappe.db.set_value(auth.doctype, auth.name, {"authorized_services": auth.authorized_services + "\n" + service,
				"ceiling": "448.99"})
			_rejected(frappe.ValidationError, order_adjustments.adjust_order, order.name, **options)
			assert len(frappe.get_doc("NGS Order", order.name).items) == 1
			assert Decimal(str(frappe.db.get_value(auth.doctype, auth.name, "used_amount"))) == 399
			frappe.db.set_value(auth.doctype, auth.name, "ceiling", "449.00")
			order_adjustments.adjust_order(order.name, **options)
			changed = frappe.get_doc("NGS Order", order.name)
			assert len(changed.items) == 2 and len(frappe.get_doc("NGS Quote", order.quote).items) == 1
			assert changed.items[-1].service == service and Decimal(str(changed.items[-1].amount)) == 50
			assert not changed.items[-1].quote_item
			assert Decimal(str(frappe.db.get_value(auth.doctype, auth.name, "used_amount"))) == 449
			_receive(changed, "GAP-RECEIVED-" + key, [1])
			_rejected(frappe.ValidationError, order_adjustments.adjust_order, order.name,
				items=[{"name": changed.items[0].name, "quantity": 0}], reason="Would orphan the project")
			frappe.set_user(context["email"])
			_rejected(frappe.PermissionError, order_adjustments.adjust_order, order.name, **options)
			frappe.set_user("Administrator")
			invoice = invoicing.complete_order(order.name)
			assert invoice["total_amount"] == 449 and invoice["completion_status"] == "Invoiced"
			assert service in frappe.db.get_value("NGS Invoice", invoice["name"], "items_snapshot")
			_rejected(frappe.ValidationError, order_adjustments.adjust_order, order.name, **options)
			return {"catalog_row": True, "quote_unchanged": True, "po_scope_and_exact_cap": True,
				"linked_project_protected": True, "invoice_total": "449.00"}
	finally:
		frappe.set_user(actor)
		frappe.db.rollback(save_point="ngs_catalog_invoice_gap")
