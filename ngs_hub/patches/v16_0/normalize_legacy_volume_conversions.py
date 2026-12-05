"""Remove exact redundant reciprocal records previously shipped by NGS Hub."""

import frappe


def execute():
	doctype = "UOM Conversion Factor"
	if not frappe.db.table_exists(doctype):
		return

	for forward, reverse, from_uom, to_uom in (
		("MAT-UOM-CNV-00236", "MAT-UOM-CNV-00237", "mL", "uL"),
		("MAT-UOM-CNV-00238", "MAT-UOM-CNV-00239", "L", "mL"),
	):
		if not frappe.db.exists(doctype, {
			"name": forward, "category": "Volume", "from_uom": from_uom, "to_uom": to_uom, "value": 1000,
		}):
			continue
		if frappe.db.exists(doctype, {
			"name": reverse, "category": "Volume", "from_uom": to_uom, "to_uom": from_uom, "value": "0.001",
		}):
			frappe.delete_doc(doctype, reverse, ignore_permissions=True)
