"""Record physical arrivals and confirm receipts against authorized order lines."""

import json

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from ngs_hub.api.order_pricing import order_total
from ngs_hub.api.purchase_authorization import AUTH, check_use, fingerprint, money

PROJECT = "NGS Project"
TRANSFER = "NGS Sample Transfer"
SAMPLE = "NGS Sample Info"
ARRIVAL = "NGS Intake Arrival"
OPEN_ORDERS = {"Submitted", "In Review", "Accepted", "In Progress"}
CLASSES = {"DNAseq", "RNAseq", "SingleCell", "Meta"}
MODES = {"Mail", "Onsite", "Pickup", "Dropoff"}
RETURN_CHOICES = {"Unconfirmed", "Yes", "No"}


def _require_intake_staff():
	if not {"NGS Internal Staff", "System Manager"}.intersection(frappe.get_roles()):
		frappe.throw(_("Only authorized lab staff can register samples."), frappe.PermissionError)


def _staff_order(order_name, *, for_update=False):
	_require_intake_staff()
	order = frappe.get_doc("NGS Order", order_name, for_update=for_update)
	order.check_permission("write")
	return order


def _text(value, label, limit=140):
	if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
		frappe.throw(_("{0} must be between 1 and {1} characters.").format(label, limit))
	return value.strip()


def _decode(value):
	try:
		return json.loads(value) if isinstance(value, str) else value
	except ValueError:
		frappe.throw(_("The sample list is not valid JSON."))


def _samples(raw):
	raw = _decode(raw)
	if not isinstance(raw, list) or not 1 <= len(raw) <= 500:
		frappe.throw(_("A receipt requires between 1 and 500 samples."))
	out = {}
	for entry in raw:
		if not isinstance(entry, dict):
			frappe.throw(_("Each sample must contain an identifier."))
		key = _text(entry.get("id"), _("Sample ID"))
		if key in out:
			frappe.throw(_("Repeated sample ID: {0}").format(key))
		return_requested = entry.get("return_requested") or "Unconfirmed"
		if not isinstance(return_requested, str) or return_requested not in RETURN_CHOICES:
			frappe.throw(_("Invalid return selection."))
		out[key] = {"name": _text(entry.get("name") or key, _("Sample name")),
			"return_requested": return_requested}
	return out


def _expected(raw):
	raw = _decode(raw)
	if raw is None:
		return None
	if not isinstance(raw, list) or not 1 <= len(raw) <= 2000:
		frappe.throw(_("Provide between 1 and 2000 expected sample IDs."))
	values = {_text(item, _("Expected sample ID")) for item in raw}
	if len(values) != len(raw):
		frappe.throw(_("The expected sample list contains duplicates."))
	return sorted(values)


def project_class(project_type):
	type_name = (project_type or "").lower()
	if not type_name or type_name in {"custom project", "onsite service"}:
		return None
	if "10x" in type_name or "singlecell" in type_name:
		return "SingleCell"
	if "rnaseq" in type_name or "rna-seq" in type_name:
		return "RNAseq"
	if "shotgun" in type_name or "metagenom" in type_name:
		return "Meta"
	if any(prefix in type_name for prefix in ("wgs", "dna", "microbial genome", "sequencing only")):
		return "DNAseq"
	return None


def _verify_po(order, *, allow_completed=False):
	if order.docstatus == 2 or (order.status not in OPEN_ORDERS
			and not (allow_completed and order.status == "Completed")):
		frappe.throw(_("Only active orders can receive samples."))
	if not order.purchase_authorization or not order.quote or money(order.po_commitment) <= 0:
		frappe.throw(_("An active, committed purchase authorization is required."))
	auth = frappe.db.get_value(AUTH, order.purchase_authorization, "*", as_dict=True, for_update=True)
	if not auth or auth.po_number != order.po_number:
		frappe.throw(_("The order does not have a valid purchase authorization."))
	total = money(order_total(order))
	if total != money(order.po_commitment):
		frappe.throw(_("The order total does not match its committed purchase authorization."))
	check_use(auth, order.customer, order.quote, order.items, total, previous=order.po_commitment, order_name=order.name)


def _receipt_summary(transfer, *, reused=False):
	samples = frappe.get_all(SAMPLE, filters={"sample_transfer": transfer.name, "project": transfer.project,
		"customer": transfer.customer}, pluck="name", order_by="name asc")
	return {"project": transfer.project, "transfer": transfer.name, "samples": samples, "reused": reused}


def _arrival_details(shipment_reference, samples, mode, tracking_number, carrier):
	if not isinstance(mode, str) or mode not in MODES:
		frappe.throw(_("Select a supported receipt mode."))
	shipment = _text(shipment_reference, _("Shipment reference"))
	tracking = _text(tracking_number, _("Tracking number")) if tracking_number else None
	carrier = _text(carrier, _("Carrier")) if carrier else None
	return shipment, _samples(samples), mode, tracking, carrier


def _lock_arrival_queue():
	# A direct receipt and a queued arrival must not create records for the same reference.
	frappe.db.get_value("DocType", ARRIVAL, "name", for_update=True)


@frappe.whitelist(methods=["POST"])
def record_arrival(shipment_reference, samples, mode="Mail", tracking_number=None, carrier=None, customer=None):
	"""Log an unlinked physical receipt; the custody reference is its retry key."""
	_require_intake_staff()
	if not frappe.has_permission(ARRIVAL, "read"):
		frappe.throw(_("You do not have access to the intake queue."), frappe.PermissionError)
	shipment, items, mode, tracking, carrier = _arrival_details(
		shipment_reference, samples, mode, tracking_number, carrier)
	customer = _text(customer, _("Customer")) if customer else None
	if customer:
		frappe.get_doc("NGS Customer", customer).check_permission("read")
	sample_data = json.dumps([{"id": key, **items[key]} for key in sorted(items)], sort_keys=True)
	name = f"ARR-{fingerprint(shipment)}"
	details = {"shipment_reference": shipment, "samples_json": sample_data, "mode": mode,
		"tracking_number": tracking, "carrier": carrier, "customer": customer}
	_lock_arrival_queue()
	if not frappe.db.get_value(ARRIVAL, name, "name", for_update=True):
		if frappe.db.get_value(TRANSFER, {"intake_batch_ref": shipment}, "name", for_update=True):
			frappe.throw(_("This custody reference is already recorded on an order."))
		frappe.get_doc({"doctype": ARRIVAL, **details, "received_at": now_datetime(),
			"status": "Unlinked"}).insert(ignore_permissions=True, set_name=name)
	arrival = frappe.get_doc(ARRIVAL, name, for_update=True)
	arrival.check_permission("read")
	if any((arrival.get(field) or None) != value for field, value in details.items()):
		frappe.throw(_("This custody reference was already recorded with different details."))
	return {"name": arrival.name}


@frappe.whitelist(methods=["POST"])
def claim_arrival(arrival_name, order_name, order_item, expected_samples=None, class_type=None):
	"""Release the recorded receipt to one explicitly selected order line."""
	_require_intake_staff()
	_lock_arrival_queue()
	arrival = frappe.get_doc(ARRIVAL, _text(arrival_name, _("Intake arrival")), for_update=True)
	arrival.check_permission("read")
	order = _staff_order(_text(order_name, _("Order")), for_update=True)
	if arrival.customer and arrival.customer != order.customer:
		frappe.throw(_("The arrival and Order belong to different customers."), frappe.PermissionError)
	claimed = arrival.status == "Claimed"
	if claimed and (arrival.claimed_order != order.name or arrival.claimed_order_item != order_item):
		frappe.throw(_("This arrival was already claimed by another order line."))
	if (claimed and not arrival.claimed_transfer) or (not claimed and arrival.status != "Unlinked"):
		frappe.throw(_("This arrival is not in a claimable state."))

	receipt = _arrival_details(arrival.shipment_reference, arrival.samples_json,
		arrival.mode, arrival.tracking_number, arrival.carrier)
	frappe.db.savepoint("ngs_claim_arrival")
	try:
		result = _confirm_receipt(order, order_item, receipt, _expected(expected_samples), class_type,
			arrival=arrival)
		if not claimed:
			arrival.db_set({"status": "Claimed", "claimed_order": order.name, "claimed_order_item": order_item,
				"claimed_transfer": result["transfer"], "claimed_at": now_datetime(), "claimed_by": frappe.session.user})
		return result
	except Exception:
		frappe.db.rollback(save_point="ngs_claim_arrival")
		raise


@frappe.whitelist(methods=["POST"])
def confirm_receipt(order_name, order_item, shipment_reference, samples, expected_samples=None, mode="Mail",
		tracking_number=None, carrier=None, class_type=None):
	_require_intake_staff()
	receipt = _arrival_details(shipment_reference, samples, mode, tracking_number, carrier)
	_lock_arrival_queue()
	order = _staff_order(order_name, for_update=True)
	if frappe.db.get_value(ARRIVAL, f"ARR-{fingerprint(receipt[0])}", "name", for_update=True):
		frappe.throw(_("This custody reference is in the intake queue. Use the queued receipt."))
	return _confirm_receipt(order, order_item, receipt, _expected(expected_samples), class_type)


def _confirm_receipt(order, order_item, receipt, plan, class_type, *, arrival=None):
	row = next((item for item in order.items if item.name == order_item), None)
	if not row or not row.project_type:
		frappe.throw(_("Select a service line belonging to this order."))
	product = (row.project_type or "").casefold()
	if (not (row.service or (row.quote_item and product == "custom project"))
			or row.get("is_processing_fee") or any(label in product for label in
			("shipping", "discount", "return fee", "processing fee", "onsite service", "on-site service"))):
		frappe.throw(_("Fee lines do not create lab projects."))
	mapped = project_class(row.project_type)
	class_type = class_type or mapped
	if not isinstance(class_type, str) or class_type not in CLASSES or (mapped and class_type != mapped):
		frappe.throw(_("Select a lab class appropriate for the service."))
	shipment, items, mode, tracking, carrier = receipt

	key = fingerprint(order.name, row.name, shipment)
	signature = fingerprint(json.dumps([items, plan, class_type, mode, tracking, carrier], sort_keys=True))
	disposition = frappe.db.get_value(TRANSFER, {"intake_batch_key": key},
		["name", "project", "customer", "intake_signature"], as_dict=True, for_update=True)
	if disposition:
		if arrival and disposition.name != arrival.claimed_transfer:
			frappe.throw(_("This order line already has a receipt for this shipment reference."))
		if disposition.customer != order.customer or disposition.intake_signature != signature:
			frappe.throw(_("This shipment was already confirmed with different details."))
		return _receipt_summary(disposition, reused=True)
	if arrival and arrival.claimed_transfer:
		frappe.throw(_("The previously claimed receipt is no longer available."))

	_verify_po(order)
	project_name = frappe.db.get_value(PROJECT, {"intake_order_item": row.name}, "name", for_update=True)
	project = frappe.get_doc(PROJECT, project_name, for_update=True) if project_name else None
	if project and (project.docstatus == 2 or project.customer != order.customer
			or project.intake_order != order.name or project.class_type != class_type):
		frappe.throw(_("The existing project does not match this order and service."))
	old_plan = json.loads(project.intake_expected_samples or "null") if project else None
	variable_plan = plan if plan is not None else old_plan
	already = set(frappe.get_all(SAMPLE, filters={"project": project.name, "customer": order.customer,
		"intake_sample_id": ("is", "set")}, pluck="intake_sample_id")) if project else set()
	if already.intersection(items):
		frappe.throw(_("A sample in this shipment was already received in this project."))
	if variable_plan is not None and not (already | items.keys()) <= set(variable_plan):
		frappe.throw(_("The expected sample list must cover all registered and received sample IDs."))

	frappe.db.savepoint("ngs_confirm_receipt")
	try:
		received_at = now_datetime()
		if not project:
			project = frappe.get_doc({"doctype": PROJECT, "customer": order.customer, "class_type": class_type,
				"intake_order": order.name, "intake_order_item": row.name,
				"intake_expected_samples": json.dumps(variable_plan) if variable_plan else None,
				"intake_released_at": received_at}).insert(ignore_permissions=True)
		elif plan is not None and plan != old_plan:
			project.db_set("intake_expected_samples", json.dumps(plan))
		transfer = frappe.get_doc({"doctype": TRANSFER, "customer": order.customer, "project": project.name,
			"class_type": class_type, "mode": mode, "arrival_status": "Passed",
			"arrival_time": arrival.received_at if arrival else received_at,
			"intake_batch_ref": shipment, "intake_batch_key": key, "intake_signature": signature,
			"tracking_number": tracking, "transportation_company": carrier}).insert(ignore_permissions=True)
		for sample_id, details in items.items():
			frappe.get_doc({"doctype": SAMPLE, "customer": order.customer, "project": project.name,
				"class_type": class_type, "sample_transfer": transfer.name,
				"sample_name": details["name"], "intake_sample_id": sample_id,
				"intake_sample_key": fingerprint(project.name, sample_id),
				"intake_return_requested": details["return_requested"]}).insert(ignore_permissions=True)
		return _receipt_summary(transfer)
	except Exception:
		frappe.db.rollback(save_point="ngs_confirm_receipt")
		raise


@frappe.whitelist()
def simulate_shipping(order_name, direction="Inbound", payer="Company", actual_cost="40", shipped=0):
	"""Return fictional label data and fee arithmetic. No carrier or billing side effects."""
	if not cint(frappe.conf.get("ngs_enable_mock_shipping")):
		frappe.throw(_("Shipping simulations are not enabled on this site."), frappe.PermissionError)
	_staff_order(order_name)
	if direction not in ("Inbound", "Return") or payer not in ("Company", "Customer", "Third party"):
		frappe.throw(_("Invalid shipping simulation options."))
	cost = money(actual_cost)
	is_shipped = bool(cint(shipped))
	freight = money(cost * money("1.05")) if payer == "Company" and is_shipped else money(0)
	return_fee = money(100) if direction == "Return" and is_shipped else money(0)
	return {"simulated": True, "label": f"SIMULATION ONLY / UPS / {order_name} / {direction}",
		"shipping": str(freight), "return_fee": str(return_fee), "total": str(freight + return_fee)}
