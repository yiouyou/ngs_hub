"""Local mock labels and audited per-shipment order charges."""

import json
from collections import defaultdict
from decimal import Decimal
from html import escape
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.utils import cint, now_datetime
from frappe.utils.pdf import get_pdf

from ngs_hub.api.order_adjustments import _check_adjustable, apply_shipment_fees, require_order_adjuster
from ngs_hub.api.project_qc import _portal_customer
from ngs_hub.api.purchase_authorization import fingerprint, money
from ngs_hub.api.sample_intake import OPEN_ORDERS, PROJECT, RETURN_CHOICES, SAMPLE, TRANSFER, _staff_order, _text, _verify_po

SHIPMENT = "NGS Shipment"
RETURN_FEE = "Sample Return Fee"
RETURN_FREIGHT = "Return Shipping"
INBOUND_FREIGHT = "Inbound Shipping"
PENDING = "Pending Terms"
READY = "Ready for Label"
LABELED = "Label Ready"
DISPATCHED = "Dispatched"
VOIDED = "Voided"
MOCK_CARRIERS = {"UPS": "MOCK-", "FedEx": "MOCK-FDX-"}
UNAVAILABLE_CARRIERS = "ngs_mock_unavailable_carriers"
DETAILS = ["name", "order", "customer", "reference", "direction", "status", "mock_carrier", "tracking_number", "payer",
	"allow_freight", "allow_return_fee", "allow_carrier_fallback", "estimated_cost", "actual_cost", "return_fee", "shipping_charge",
	"terms_confirmed", "dispatched_at"]


def _mock_enabled():
	return (frappe.local.site.endswith(".localhost") and frappe.are_emails_muted()
		and cint(frappe.conf.get("ngs_enable_mock_shipping")))


def _require_mock():
	if not _mock_enabled():
		frappe.throw(_("Mock shipments require an enabled, muted local site."), frappe.PermissionError)


def _select_mock_carrier(allow_fallback):
	unavailable = frappe.conf.get(UNAVAILABLE_CARRIERS, [])
	if not isinstance(unavailable, list) or any(
			not isinstance(name, str) or name not in MOCK_CARRIERS for name in unavailable):
		frappe.throw(_("Invalid mock carrier availability. Use a list containing UPS or FedEx."))
	if "UPS" not in unavailable:
		return "UPS", MOCK_CARRIERS["UPS"]
	if not allow_fallback:
		frappe.throw(_("Simulated UPS is unavailable and carrier substitution was not approved for this shipment."))
	if "FedEx" not in unavailable:
		return "FedEx", MOCK_CARRIERS["FedEx"]
	frappe.throw(_("Both simulated carriers are unavailable. No label was created."))


def _active_order(order, *, allow_completed=False):
	if order.docstatus != 0 or (order.status not in OPEN_ORDERS and not (allow_completed and order.status == "Completed")):
		frappe.throw(_("Mock shipments require an active draft order."))


def _sample_ids(value):
	try:
		values = json.loads(value) if isinstance(value, str) else value
	except ValueError:
		frappe.throw(_("Invalid shipment sample list."))
	if (not isinstance(values, list) or len(values) > 500
			or any(not isinstance(item, str) or not 0 < len(item) <= 140 for item in values)
			or len(set(values)) != len(values)):
		frappe.throw(_("Use up to 500 distinct sample IDs."))
	return sorted(values)


def _samples_on_order(order, *, for_update=False):
	base = {"customer": order.customer, "docstatus": ("<", 2)}
	projects = frappe.db.get_values(PROJECT, {**base, "intake_order": order.name}, "name",
		pluck=True, for_update=for_update)
	if not projects:
		return {}
	filters = {**base, "project": ("in", projects)}
	transfers = {r.name: r.project for r in frappe.db.get_values(TRANSFER, filters,
		["name", "project"], as_dict=True, for_update=for_update)}
	return {r.name: r for r in frappe.db.get_values(SAMPLE, filters, ["name", "project",
		"sample_transfer", "sample_name", "intake_sample_id", "intake_sample_key", "intake_return_requested"],
		as_dict=True, for_update=for_update)
		if transfers.get(r.sample_transfer) == r.project}


def _return_sample_names(shipment, samples, *, strict=False):
	if not shipment.get("return_sample_keys"):
		return _sample_ids(shipment.sample_ids)
	keys = _sample_ids(shipment.return_sample_keys)
	names = {row.intake_sample_key: name for name, row in samples.items() if row.intake_sample_key}
	if strict and any(key not in names for key in keys):
		frappe.throw(_("A stable sample reference is no longer available for this shipment."))
	return sorted(names[key] for key in keys if key in names)


def _return_sample_keys(names, samples):
	keys = [samples[name].intake_sample_key for name in names if name in samples]
	return json.dumps(sorted(keys)) if keys and len(keys) == len(names) and all(keys) else None


def _reserved_samples(order, *, excluding=None, for_update=False, owned=None):
	owned = _samples_on_order(order, for_update=for_update) if owned is None else owned
	samples = set()
	for shipment in frappe.db.get_values(SHIPMENT,
		{"order": order.name, "direction": "Return", "status": ("!=", VOIDED)},
		["name", "sample_ids", "return_sample_keys"], as_dict=True, for_update=for_update):
		if shipment.name != excluding:
			samples.update(_return_sample_names(shipment, owned))
	return samples


def _assert_return_samples(order, names, *, excluding=None):
	samples = _samples_on_order(order, for_update=True)
	if not names or any(name not in samples or samples[name].intake_return_requested != "Yes" for name in names):
		frappe.throw(_("Only received samples from this order with confirmed return intent can be dispatched."))
	if set(names) & _reserved_samples(order, excluding=excluding, for_update=True, owned=samples):
		frappe.throw(_("A selected sample already belongs to a return shipment."))
	return samples


def _public_fields(row):
	fields = {key: row.get(key) for key in DETAILS}
	if not fields["tracking_number"]:
		fields["mock_carrier"] = None
	for key in ("estimated_cost", "actual_cost", "return_fee", "shipping_charge"):
		fields[key] = float(money(fields[key]))
	for key in ("terms_confirmed", "allow_freight", "allow_return_fee", "allow_carrier_fallback"):
		fields[key] = cint(fields[key])
	fields["label_url"] = None
	if row.status in (LABELED, DISPATCHED):
		fields["label_url"] = "/api/method/ngs_hub.api.shipments.download_mock_label?" + urlencode({"shipment": row.name})
	return fields


def decorate_customer_portal(customer, orders, projects):
	if not _mock_enabled() or _portal_customer() != customer:
		return
	order_names = {order.name for order in orders} | {project["order"] for project in projects if project.get("order")}
	if not order_names:
		return
	filters = {"name": ("in", sorted(order_names)), "customer": customer}
	active = {order.name for order in frappe.get_all("NGS Order", filters={**filters, "docstatus": 0,
		"status": ("in", sorted(OPEN_ORDERS))}, fields=["name"])}
	reserved = defaultdict(set)
	returned = defaultdict(dict)
	owned = defaultdict(dict)
	visible_names = {sample["name"] for project in projects for batch in project["batches"] for sample in batch["samples"]}
	stable_ids = {row.name: row for row in frappe.get_all(SAMPLE, filters={"name": ("in", sorted(visible_names)),
		"customer": customer, "docstatus": ("<", 2)}, fields=["name", "intake_sample_key"])} if visible_names else {}
	for project in projects:
		for batch in project["batches"]:
			for sample in batch["samples"]:
				if sample["name"] in stable_ids:
					owned[project.get("order")][sample["name"]] = stable_ids[sample["name"]]
	visible = defaultdict(list)
	for row in frappe.get_all(SHIPMENT, filters={"customer": customer, "order": ("in", sorted(order_names)),
		"status": ("!=", VOIDED)}, fields=[*DETAILS, "sample_ids", "return_sample_keys"], order_by="creation desc"):
		if row.direction == "Return":
			samples = owned.get(row.order, {})
			for name in _return_sample_names(row, samples):
				if name in samples:
					reserved[row.order].add(name)
					if row.return_sample_keys:
						returned[row.order].setdefault(name, {"reference": row.reference,
							"status": "Dispatched" if row.status == DISPATCHED else "Reserved",
							"dispatched_at": row.dispatched_at})
		if row.status in (LABELED, DISPATCHED):
			summary = _public_fields(row)
			visible[row.order].append({name: summary[name] for name in (
				"reference", "direction", "status", "mock_carrier", "tracking_number", "label_url", "return_fee", "shipping_charge")})
	for order in orders:
		order.shipments = visible[order.name]
	for project in projects:
		project["allow_return_intent"] = project.get("order") in active
		for batch in project["batches"]:
			for sample in batch["samples"]:
				sample["return_locked"] = sample["name"] in reserved[project.get("order")]
				sample["return_shipment"] = returned[project.get("order")].get(sample["name"])


def _for_staff(shipment):
	_require_mock()
	require_order_adjuster()
	name = frappe.db.get_value(SHIPMENT, shipment, "order")
	if not name:
		frappe.throw(_("Shipment not available."), frappe.PermissionError)
	order = _staff_order(name, for_update=True)
	row = frappe.get_doc(SHIPMENT, shipment, for_update=True)
	if row.order != order.name or row.customer != order.customer:
		frappe.throw(_("Shipment not available for this order."), frappe.PermissionError)
	return order, row


@frappe.whitelist()
def list_shipments(order_name):
	require_order_adjuster()
	order = _staff_order(order_name)
	if not _mock_enabled():
		return {"enabled": False, "shipments": [], "returnable_samples": []}
	owned = _samples_on_order(order)
	reserved = _reserved_samples(order, owned=owned)
	available = [{"name": name, "label": row.intake_sample_id or row.sample_name or name}
		for name, row in owned.items() if row.intake_return_requested == "Yes"
		and name not in reserved]
	shipments = frappe.get_all(SHIPMENT, filters={"order": order.name, "customer": order.customer},
		fields=DETAILS, order_by="creation desc")
	return {"enabled": True, "shipments": [_public_fields(row) for row in shipments], "returnable_samples": available}


@frappe.whitelist(methods=["POST"])
def create_shipment(order_name, reference, direction, samples=None):
	_require_mock()
	require_order_adjuster()
	order = _staff_order(order_name, for_update=True)
	_active_order(order, allow_completed=True)
	_verify_po(order, allow_completed=True)
	ref = _text(reference, _("Shipment reference"), 100)
	if direction not in ("Inbound", "Return"):
		frappe.throw(_("Select a supported shipment direction."))
	names = _sample_ids([] if samples is None else samples)
	if direction == "Inbound" and names:
		frappe.throw(_("Do not select already received samples for an inbound label."))
	key = "SHP-" + fingerprint(order.name, direction, ref.casefold())
	if frappe.db.get_value(SHIPMENT, key, "name", for_update=True):
		row = frappe.get_doc(SHIPMENT, key, for_update=True)
		owned = _samples_on_order(order, for_update=True) if row.get("return_sample_keys") else {}
		if _return_sample_names(row, owned, strict=True) != names or row.customer != order.customer:
			frappe.throw(_("This shipment reference already has different details."))
		return _public_fields(row)
	keys = _return_sample_keys(names, _assert_return_samples(order, names)) if direction == "Return" else None
	if direction == "Return" and not keys:
		frappe.throw(_("Return shipments require stable intake keys for all selected samples."))
	row = frappe.get_doc({"doctype": SHIPMENT, "order": order.name, "customer": order.customer,
		"reference": ref, "direction": direction, "status": PENDING,
		"sample_ids": json.dumps(names), "return_sample_keys": keys}).insert(ignore_permissions=True, set_name=key)
	return _public_fields(row)


@frappe.whitelist(methods=["POST"])
def confirm_legacy_return_samples(shipment, samples, reason):
	"""Record a staff-confirmed mapping for a legacy, not-yet-dispatched return."""
	order, row = _for_staff(shipment)
	if row.direction != "Return" or row.status in (DISPATCHED, VOIDED) or row.return_sample_keys:
		frappe.throw(_("Only an unbound return awaiting dispatch can be linked."))
	_active_order(order, allow_completed=True)
	_verify_po(order, allow_completed=True)
	names = _sample_ids(samples)
	if len(names) != len(_sample_ids(row.sample_ids)):
		frappe.throw(_("The verified sample list must match the legacy shipment count."))
	decision = _text(reason, _("Verified legacy sample mapping"), 1000)
	keys = _return_sample_keys(names, _assert_return_samples(order, names, excluding=row.name))
	if not keys:
		frappe.throw(_("Legacy return verification requires stable intake keys."))
	frappe.db.savepoint("ngs_bind_legacy_return")
	try:
		row.db_set("return_sample_keys", keys)
		row.add_comment("Info", text=escape(decision))
	except Exception:
		frappe.db.rollback(save_point="ngs_bind_legacy_return")
		raise
	return _public_fields(row)


def _bool(value):
	if value in (0, 1, "0", "1"):
		return cint(value)
	frappe.throw(_("Choose Yes or No for the charge authorization."))


@frappe.whitelist(methods=["POST"])
def confirm_terms(shipment, payer, allow_freight, estimated_cost, reason, allow_return_fee=0, allow_carrier_fallback=0):
	order, row = _for_staff(shipment)
	_active_order(order, allow_completed=True)
	_verify_po(order, allow_completed=True)
	if row.status not in (PENDING, READY):
		frappe.throw(_("Terms cannot change after issuing a label. Void it first."))
	freight, return_fee = _bool(allow_freight), _bool(allow_return_fee)
	fallback = _bool(allow_carrier_fallback)
	if (payer not in ("Company", "Customer", "Third party") or (payer != "Company" and freight)
			or (row.direction == "Return") != bool(return_fee)):
		frappe.throw(_("Confirm the payer and the applicable PO freight and return fee authorizations."))
	reason = _text(reason, _("PO terms decision"), 1000)
	row.db_set({"status": READY, "payer": payer, "allow_freight": freight, "allow_return_fee": return_fee,
		"allow_carrier_fallback": fallback,
		"terms_confirmed": 1, "estimated_cost": float(money(estimated_cost)), "terms_reason": reason,
		"approved_by": frappe.session.user, "approved_at": now_datetime()})
	return _public_fields(row)


@frappe.whitelist(methods=["POST"])
def issue_label(shipment):
	order, row = _for_staff(shipment)
	_active_order(order, allow_completed=True)
	if row.status in (LABELED, DISPATCHED):
		return _public_fields(row)
	if row.status != READY or not row.terms_confirmed:
		frappe.throw(_("Confirm this shipment's PO terms before issuing a label."))
	_verify_po(order, allow_completed=True)
	if row.allow_freight or row.allow_return_fee:
		_check_adjustable(order)
		if frappe.db.get_value("NGS Invoice", {"active_order": order.name}, "name", for_update=True):
			frappe.throw(_("The order already has an active invoice. No chargeable label was issued."))
	carrier, prefix = _select_mock_carrier(row.allow_carrier_fallback)
	row.db_set({"status": LABELED, "mock_carrier": f"{carrier} (simulation)",
		"tracking_number": prefix + row.name[4:20].upper()})
	return _public_fields(row)


@frappe.whitelist(methods=["POST"])
def void_label(shipment):
	_order, row = _for_staff(shipment)
	if row.status == DISPATCHED:
		frappe.throw(_("A dispatched shipment cannot be voided."))
	if row.status != VOIDED:
		row.db_set("status", VOIDED)
	return _public_fields(row)


def _charge_dict(row):
	freight = RETURN_FREIGHT if row.direction == "Return" else INBOUND_FREIGHT
	return {label: amount for label, amount in (
		(RETURN_FEE, money(row.return_fee)), (freight, money(row.shipping_charge))) if amount}


def verify_charge_rows(order_name, customer, items):
	"""Verify shipment fee rows before excluding them from the PO's service-code scope."""
	grouped = {}
	services = []
	for item in items:
		ref = item.get("shipment_charge_ref")
		if not ref:
			services.append(item)
			continue
		if (not item.get("is_processing_fee") or item.get("project_type") != "Custom Project"
				or item.get("service") or item.get("quote_item") or Decimal(str(item.quantity)) != 1):
			frappe.throw(_("Invalid shipment fee line."))
		fees = grouped.setdefault(ref, {})
		if item.description in fees:
			frappe.throw(_("A shipment charge appears more than once."))
		fees[item.description] = money(item.amount)
	for ref, fees in grouped.items():
		row = frappe.db.get_value(SHIPMENT, ref, ["order", "customer", "status", "direction", "terms_confirmed",
			"allow_freight", "allow_return_fee", "shipping_charge", "return_fee"], as_dict=True, for_update=True)
		if (not row or not order_name or row.order != order_name or row.customer != customer
				or row.status != DISPATCHED or not row.terms_confirmed or fees != _charge_dict(row)
				or (money(row.shipping_charge) and not row.allow_freight)
				or (money(row.return_fee) and not row.allow_return_fee)):
			frappe.throw(_("Shipment fee lines do not match a confirmed, authorized dispatch."))
	return services


@frappe.whitelist(methods=["POST"])
def confirm_dispatch(shipment, actual_cost):
	order, row = _for_staff(shipment)
	if actual_cost is None or actual_cost == "":
		frappe.throw(_("Record the actual carrier cost, including zero if applicable."))
	actual = money(actual_cost)
	if row.status == DISPATCHED:
		if actual != money(row.actual_cost):
			frappe.throw(_("This shipment was dispatched with a different carrier cost."))
		return _public_fields(row)
	_active_order(order, allow_completed=True)
	_verify_po(order, allow_completed=True)
	if row.status != LABELED or not row.terms_confirmed:
		frappe.throw(_("Issue an authorized label before confirming dispatch."))
	if row.direction == "Return":
		if not row.return_sample_keys:
			frappe.throw(_("Confirm the legacy sample identities before dispatch."))
		owned = _samples_on_order(order, for_update=True)
		_assert_return_samples(order, _return_sample_names(row, owned, strict=True), excluding=row.name)
	shipping = money(actual * Decimal("1.05")) if row.payer == "Company" and row.allow_freight else money(0)
	return_fee = money(100) if row.direction == "Return" and row.allow_return_fee else money(0)
	frappe.db.savepoint("ngs_mock_dispatch")
	try:
		row.db_set({"status": DISPATCHED, "actual_cost": float(actual), "shipping_charge": float(shipping),
			"return_fee": float(return_fee), "dispatched_by": frappe.session.user, "dispatched_at": now_datetime()})
		if fees := _charge_dict(row):
			apply_shipment_fees(order, row.name, fees)
		return _public_fields(row)
	except Exception:
		frappe.db.rollback(save_point="ngs_mock_dispatch")
		raise


@frappe.whitelist(methods=["GET"])
def download_mock_label(shipment):
	_require_mock()
	row = frappe.get_doc(SHIPMENT, shipment)
	if "System User" == frappe.db.get_value("User", frappe.session.user, "user_type"):
		_staff_order(row.order)
	elif _portal_customer() != row.customer:
		frappe.throw(_("Shipment label unavailable."), frappe.PermissionError)
	if (row.status not in (LABELED, DISPATCHED)
			or frappe.db.get_value("NGS Order", row.order, "customer") != row.customer):
		frappe.throw(_("Shipment label unavailable."), frappe.PermissionError)
	markup = (
		"<h1>SIMULATION ONLY</h1><h2>NOT VALID FOR SHIPPING</h2>"
		f"<p>{escape(row.mock_carrier)} / {escape(row.direction)}</p>"
		f"<p>Shipment: {escape(row.reference)}</p><p>Order: {escape(row.order)}</p>"
		f"<p>Mock tracking: {escape(row.tracking_number)}</p>"
	)
	frappe.local.response.filename = f"{row.tracking_number}.pdf"
	frappe.local.response.filecontent = get_pdf(markup, {"page-width": "4in", "page-height": "6in"})
	frappe.local.response.type = "download"


@frappe.whitelist(methods=["POST"])
def set_return_intent(project, samples, choice):
	_require_mock()
	customer = _portal_customer()
	link = frappe.db.get_value(PROJECT, project, ["customer", "intake_order", "docstatus"], as_dict=True)
	if not customer or not link or link.customer != customer or not link.intake_order or link.docstatus == 2:
		frappe.throw(_("Project not available."), frappe.PermissionError)
	order = frappe.get_doc("NGS Order", link.intake_order, for_update=True)
	if order.customer != customer:
		frappe.throw(_("Project not available."), frappe.PermissionError)
	_active_order(order)
	names = _sample_ids(samples)
	owned = _samples_on_order(order, for_update=True)
	if not names or choice not in RETURN_CHOICES or any(name not in owned or owned[name].project != project for name in names):
		frappe.throw(_("Select received samples in this project and a return preference."))
	if set(names) & _reserved_samples(order, for_update=True, owned=owned):
		frappe.throw(_("A return shipment already reserves a selected sample. Contact the lab to make changes."))
	for name in names:
		frappe.db.set_value(SAMPLE, name, "intake_return_requested", choice)
	return {"updated": len(names)}
