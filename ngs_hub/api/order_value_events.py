"""Capture order value on the business date rather than the last edited date."""

import json
from collections import defaultdict
from decimal import Decimal

import frappe
from frappe.utils import today

from ngs_hub.api.purchase_authorization import fingerprint, money

DOCTYPE = "NGS Order Value Event"
ORDERS_WITH_VALUE = {"Submitted", "In Review", "Accepted", "In Progress", "Completed"}
SHIPPING_LABELS = {"Return Shipping", "Inbound Shipping"}


def _snapshot(order):
	if not order or order.docstatus == 2 or order.status not in ORDERS_WITH_VALUE:
		return None
	rows = defaultdict(Decimal)
	for item in order.items:
		if item.get("shipment_charge_ref"):
			key = ("Shipping" if item.description in SHIPPING_LABELS else "Return Fee", item.description)
		elif item.get("is_processing_fee"):
			key = ("Processing Fee", "Sample processing")
		else:
			key = ("Service", item.service or item.project_type or "Service")
		rows[key] += money(item.amount)
	discount = money(order.get("customer_discount_amount"))
	if discount:
		rows[("Discount", "Fixed customer discount")] = -discount
	return dict(rows)


def record_order_value(order, method=None):
	# ERP synchronization can load the newly inserted order as the saved snapshot.
	previous = None if order.flags.in_insert else _snapshot(order.get_doc_before_save())
	current = _snapshot(order)
	if current is None and previous is None:
		return
	if current is None:
		kind = "Cancelled"
	elif previous is None:
		kind = "Confirmed"
	else:
		kind = "Adjusted"
	before, after = previous or {}, current or {}
	delta = {key: after.get(key, Decimal(0)) - before.get(key, Decimal(0)) for key in before.keys() | after.keys()}
	if kind == "Adjusted" and not any(delta.values()):
		return
	changes = [{"category": category, "name": name, "amount": str(amount)}
		for (category, name), amount in sorted(delta.items()) if amount]
	name = "OVE-" + fingerprint(order.name, str(order.modified), kind)
	if frappe.db.exists(DOCTYPE, name):
		return
	frappe.get_doc({"doctype": DOCTYPE, "order": order.name, "customer": order.customer, "event_kind": kind,
		"event_date": today(), "signed_amount": float(sum(delta.values())),
		"shipping_delta": float(sum(value for key, value in delta.items() if key[0] == "Shipping")),
		"discount_delta": -float(sum(value for key, value in delta.items() if key[0] == "Discount")),
		"net_after": float(sum(after.values())), "dimensions": json.dumps(changes),
	}).insert(ignore_permissions=True, set_name=name)
