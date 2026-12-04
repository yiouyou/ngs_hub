"""Simulated shipment charges against real Frappe transactions on the muted v16 site."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import frappe

from ngs_hub.api import order_adjustments, portal, shipments
from ngs_hub.api.test_phase2_intake_integration import _receive, _rejected, _require_local, _setup
from ngs_hub.api.test_po_browser_fixture import retire
from ngs_hub.ngs_hub.doctype.ngs_order import ngs_order


def _terms(shipment, direction="Return", payer="Company", freight=1):
	return shipments.confirm_terms(shipment, payer, freight, 38, "Approved against mocked PO terms",
		allow_return_fee=int(direction == "Return"))


def _label(order, reference, names=None, payer="Company", freight=1):
	direction = "Inbound" if names is None else "Return"
	name = shipments.create_shipment(order.name, reference, direction, names)["name"]
	_terms(name, direction, payer, freight)
	return shipments.issue_label(name)


def _order_fees(order):
	return [(row.description, shipments.money(row.amount)) for row in frappe.get_doc("NGS Order", order.name).items
		if row.shipment_charge_ref]


def _balance(order):
	return tuple(str(shipments.money(frappe.db.get_value(doctype, name, field))) for doctype, name, field in (
		("NGS Order", order.name, "po_commitment"),
		("NGS Purchase Authorization", order.purchase_authorization, "used_amount"),
	))


def run_local_simulation():
	_require_local()
	actor = frappe.session.user
	frappe.set_user("Administrator")
	frappe.db.savepoint("ngs_shipping_smoke")
	sync_erp = ngs_order.sync_ngs_order_to_sales_order
	try:
		with (patch.dict(frappe.conf, {"ngs_enable_mock_shipping": 1}),
			patch.object(ngs_order, "sync_ngs_order_to_sales_order"),
			patch.object(ngs_order, "sync_ngs_order_to_frappe_crm_deal")):
			context, order, key = _setup()
			receipt = _receive(order, "RECEIVED-" + key, [1, 2, 3, 4])
			samples = receipt["samples"]
			assert _balance(order) == ("399.00", "399.00")
			frappe.set_user(context["email"])
			assert shipments.set_return_intent(receipt["project"], samples, "Yes") == {"updated": 4}
			_rejected(frappe.PermissionError, shipments.create_shipment, order.name, "Not allowed", "Inbound")
			frappe.set_user("Administrator")
			pending = shipments.create_shipment(order.name, "PENDING-" + key, "Return", [samples[0]])
			assert pending == shipments.create_shipment(order.name, "PENDING-" + key, "Return", [samples[0]])
			_rejected(frappe.ValidationError, shipments.issue_label, pending["name"])
			_rejected(frappe.ValidationError, shipments.confirm_terms,
				pending["name"], "Company", 1, 40, "No return approval")
			_rejected(frappe.ValidationError, shipments.create_shipment,
				order.name, "Duplicate sample", "Return", [samples[0]])
			shipments.void_label(pending["name"])
			assert _balance(order) == ("399.00", "399.00")

			first = _label(order, "RETURN-" + key, [samples[0], samples[1]])
			assert first == shipments.issue_label(first["name"])
			assert _balance(order) == ("399.00", "399.00")
			frappe.set_user(context["email"])
			_rejected(frappe.ValidationError, shipments.set_return_intent, receipt["project"], [samples[0]], "No")
			_rejected(frappe.PermissionError, shipments.confirm_dispatch, first["name"], 40)
			order_view = next(doc for doc in portal.get_portal_context()["orders"] if doc.name == order.name)
			assert first["name"] in order_view.shipments[0]["label_url"]
			shipments.download_mock_label(first["name"])
			assert frappe.local.response.filecontent.startswith(b"%PDF")
			frappe.set_user("Administrator")

			with patch.object(ngs_order, "sync_ngs_order_to_sales_order", side_effect=sync_erp):
				result = shipments.confirm_dispatch(first["name"], 40)
			sales_order = frappe.get_doc("Sales Order", frappe.db.get_value("NGS Order", order.name, "erpnext_sales_order"))
			assert sales_order.docstatus == 0
			assert [(row.description.split("<br>", 1)[0], shipments.money(row.amount)) for row in sales_order.items][-2:] == [
				("Sample Return Fee", shipments.money(100)), ("Return Shipping", shipments.money(42))]
			assert result["status"] == "Dispatched" and result["shipping_charge"] == 42 and result["return_fee"] == 100
			assert shipments.confirm_dispatch(first["name"], "40.00") == result
			_rejected(frappe.ValidationError, shipments.confirm_dispatch, first["name"], "40.01")
			_rejected(frappe.ValidationError, shipments.void_label, first["name"])
			assert _balance(order) == ("541.00", "541.00")
			assert _order_fees(order) == [("Sample Return Fee", shipments.money(100)), ("Return Shipping", shipments.money(42))]
			fees = [row for row in frappe.get_doc("NGS Order", order.name).items if row.shipment_charge_ref]
			_rejected(frappe.ValidationError, order_adjustments.adjust_order, order.name,
				items=[{"name": fees[0].name, "quantity": 0}], reason="Attempted removal")

			second = _label(order, "THIRD-" + key, [samples[2]], payer="Third party", freight=0)
			frappe.db.set_value("NGS Purchase Authorization", order.purchase_authorization, "ceiling", "640.99")
			_rejected(frappe.ValidationError, shipments.confirm_dispatch, second["name"], 40)
			assert frappe.db.get_value(shipments.SHIPMENT, second["name"], "status") == shipments.LABELED
			assert _balance(order) == ("541.00", "541.00")
			frappe.db.set_value("NGS Purchase Authorization", order.purchase_authorization, "ceiling", "641.00")
			assert shipments.confirm_dispatch(second["name"], 40)["shipping_charge"] == 0
			assert _balance(order) == ("641.00", "641.00") and len(_order_fees(order)) == 3
			third = _label(order, "NO-FREIGHT-" + key, payer="Company", freight=0)
			assert shipments.confirm_dispatch(third["name"], 40)["return_fee"] == 0
			assert _balance(order) == ("641.00", "641.00")
			assert _receive(order, "LATER-" + key, [5])["project"] == receipt["project"]

			fault = _label(order, "SYNC-FAIL-" + key, [samples[3]])
			frappe.db.set_value("NGS Purchase Authorization", order.purchase_authorization, "ceiling", "1000.00")
			with patch.object(ngs_order, "sync_ngs_order_to_sales_order", side_effect=RuntimeError("synthetic sync error")):
				_rejected(RuntimeError, shipments.confirm_dispatch, fault["name"], 40)
			assert frappe.db.get_value(shipments.SHIPMENT, fault["name"], "status") == shipments.LABELED
			assert _balance(order) == ("641.00", "641.00") and len(_order_fees(order)) == 3

			frappe.get_doc({"doctype": "NGS Invoice", "name": f"NGS-SHIP-TEST-{key}", "active_order": order.name,
				"order": order.name, "customer": context["customer"]}).db_insert()
			_rejected(frappe.ValidationError, shipments.confirm_dispatch, fault["name"], 40)
			assert frappe.db.get_value(shipments.SHIPMENT, fault["name"], "status") == shipments.LABELED
			other, _, _ = _setup()
			blanket = frappe.get_doc("NGS Purchase Authorization", other["blanket"])
			standard = frappe.get_doc({"doctype": "NGS Purchase Authorization", "status": "Active", "kind": "Standard",
				"quote": other["quotes"][1], "customer": other["customer"], "source_file": blanket.source_file,
				"issuer": "Synthetic Standard Buyer", "po_number": "ST-ship-" + key, "valid_from": blanket.valid_from,
				"valid_until": blanket.valid_until, "currency": "USD", "ceiling": 441,
				"authorized_services": blanket.authorized_services, "review_notes": "Synthetic PO permits freight",
			}).insert(ignore_permissions=True)
			registration = frappe.get_doc({"doctype": "File", "file_name": f"qa-standard-{key}.csv",
				"content": "sample\nQA-1\n", "is_private": 1}).insert(ignore_permissions=True)
			standard_order = frappe.get_doc("NGS Order", portal.place_authorized_order(standard.quote,
				other["customer"], standard.name, registration.file_url, registration.name)["name"])
			standard_label = _label(standard_order, "STANDARD-" + key)
			assert shipments.confirm_dispatch(standard_label["name"], 40)["shipping_charge"] == 42
			assert _balance(standard_order) == ("441.00", "441.00")
			frappe.set_user(other["email"])
			_rejected(frappe.PermissionError, shipments.set_return_intent, receipt["project"], samples, "No")
			_rejected(frappe.PermissionError, shipments.download_mock_label, first["name"])

		return {"company_return": "142.00", "third_party_return": "100.00", "company_no_freight": "0.00",
			"mock_pdf": True, "erp_draft_synced": True, "standard_po_freight": True,
			"exact_po_limit": True, "cent_above_limit_blocked": True,
			"idempotent_dispatch": True, "late_receipt_valid": True, "sync_failure_rolled_back": True,
			"invoiced_order_blocked": True, "cross_customer_blocked": True}
	finally:
		frappe.set_user(actor)
		frappe.db.rollback(save_point="ngs_shipping_smoke")


def run_local_concurrency():
	"""Use committed synthetic fixtures so separate database connections can race."""
	_require_local()
	assert shipments._mock_enabled()
	site, sites_path = frappe.local.site, frappe.local.sites_path
	actor = frappe.session.user
	frappe.set_user("Administrator")
	context, first_order, key = _setup()
	try:
		sample_file = frappe.get_doc({"doctype": "File", "file_name": f"qa-race-{key}.csv",
			"content": "sample\nQA-1\n", "is_private": 1}).insert(ignore_permissions=True)
		with (patch.object(ngs_order, "sync_ngs_order_to_sales_order"),
			patch.object(ngs_order, "sync_ngs_order_to_frappe_crm_deal")):
			second_order = frappe.get_doc("NGS Order", portal.place_authorized_order(
				context["quotes"][1], context["customer"], context["blanket"],
				sample_file.file_url, sample_file.name)["name"])
		first = _label(first_order, "RACE-A-" + key)
		second = _label(second_order, "RACE-B-" + key)
		frappe.db.set_value("NGS Purchase Authorization", context["blanket"], "ceiling", 840)
		frappe.db.commit()

		def race(names):
			start = Barrier(len(names))

			def attempt(name):
				frappe.init(site=site, sites_path=sites_path)
				frappe.connect()
				try:
					_require_local()
					frappe.set_user("Administrator")
					start.wait(timeout=10)
					outcome = shipments.confirm_dispatch(name, 40)
					frappe.db.commit()
					return outcome["name"], outcome["status"]
				except frappe.ValidationError as error:
					frappe.db.rollback()
					assert "available PO authorization" in str(error), str(error)
					return name, "Rejected"
				finally:
					frappe.destroy()

			with ThreadPoolExecutor(max_workers=len(names)) as pool:
				futures = [pool.submit(attempt, name) for name in names]
				return [future.result(timeout=45) for future in futures]

		results = race([first["name"], second["name"]])
		winner, = [name for name, state in results if state == shipments.DISPATCHED]
		loser, = [name for name, state in results if state == "Rejected"]
		assert race([winner, winner]) == [(winner, shipments.DISPATCHED)] * 2
		assert frappe.db.get_value(shipments.SHIPMENT, loser, "status") == shipments.LABELED
		assert sum(len(_order_fees(order)) for order in (first_order, second_order)) == 1
		assert _balance(first_order)[1] == "840.00"
		return {"two_orders_one_po": True, "one_dispatch_won": True, "concurrent_replay_once": True,
			"used_po_amount": "840.00"}
	finally:
		retire(context["email"])
		frappe.db.commit()
		frappe.set_user(actor)
