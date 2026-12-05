# Copyright (c) 2026, sz and contributors
# For license information, please see license.txt

from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.naming import parse_naming_series

from ngs_hub.api.desk_item_details import legacy_order_detail_fallbacks
from ngs_hub.api.erpnext_sync import sync_ngs_order_to_sales_order
from ngs_hub.api.frappe_crm_sync import sync_ngs_order_to_frappe_crm_deal
from ngs_hub.api.order_adjustments import (
	added_catalog_price,
	is_controlled_adjustment,
	record_nonsequencing_pricing,
	validate_controlled_changes,
	validate_customer_discount,
)
from ngs_hub.api.purchase_authorization import release, reserve
from ngs_hub.api.sequencing_pricing import (
	SMALL_FRAGMENT_DNA,
	apply_document_sequencing,
	catalog_price,
	decimal_value,
)
from ngs_hub.api.service_summary import build_project_summary


def next_order_sequence(key, digits):
	# Upsert before reading: two first-of-day requests must not both lock a missing row.
	frappe.db.multisql({
		"mariadb": """INSERT INTO `tabSeries` (`name`, `current`) VALUES (%s, 1)
			ON DUPLICATE KEY UPDATE `current` = COALESCE(`current`, 0) + 1""",
		"postgres": """INSERT INTO "tabSeries" ("name", "current") VALUES (%s, 1)
			ON CONFLICT ("name") DO UPDATE SET "current" = COALESCE("tabSeries"."current", 0) + 1""",
	}, (key,))
	series = frappe.qb.DocType("Series")
	current = frappe.qb.from_(series).select(series.current).where(series.name == key).for_update().run()[0][0]
	return f"{current:0{digits}d}"


class NGSOrder(Document):
	def onload(self):
		self.set_onload("item_detail_fallbacks", legacy_order_detail_fallbacks(self))

	def before_insert(self):
		if not self.order_id:
			self.order_id = parse_naming_series("ORD-.YY.-.MM.-.DD.-.###", number_generator=next_order_sequence)
		self.name = self.order_id

	def validate(self):
		self.validate_and_price_items()
		validate_customer_discount(self)
		from ngs_hub.api.invoicing import assert_order_invoice_unchanged

		assert_order_invoice_unchanged(self)
		reserve(self, self.get_doc_before_save())

	def validate_and_price_items(self):
		previous = None
		quote = None
		if self.is_new():
			self.sequencing_pricing_version = 1
			self.sequencing_pricing_rates = None
		else:
			previous = self.get_doc_before_save()
			if previous:
				self.sequencing_pricing_version = previous.get("sequencing_pricing_version") or 0
				self.sequencing_pricing_rates = previous.get("sequencing_pricing_rates")
		if self.quote:
			quote = frappe.get_cached_doc("NGS Quote", self.quote)
			if self.is_new():
				self.sequencing_pricing_version = quote.get("sequencing_pricing_version") or 0
				self.sequencing_pricing_rates = quote.get("sequencing_pricing_rates")
			self.customer = self.customer or quote.customer
			if quote.customer != self.customer:
				frappe.throw(_("Quote {0} is not linked to customer {1}").format(self.quote, self.customer))
			if not self.items:
				self.copy_items_from_quote(quote)
		validate_controlled_changes(self, previous, quote)
		previous_items = {row.name: row for row in previous.items} if previous else {}
		if not self.customer:
			frappe.throw(_("Customer is required to generate Order"))
		if not self.sample_registration_form:
			frappe.throw(_("Upload the sample registration form before placing an order."))
		for item in self.items:
			try:
				decimal_value(item.quantity, positive=True)
			except ValueError:
				frappe.throw(_("Quantity must be finite and greater than zero for order item {0}").format(item.idx))
			if item.onsite_service and not item.onsite_location:
				frappe.throw(_("On-site service requires a location for order item {0}").format(item.idx))
			if item.onsite_service and not item.onsite_address:
				frappe.throw(_("On-site service requires an address for order item {0}").format(item.idx))
			old_item = previous_items.get(item.name)
			if old_item and not is_controlled_adjustment(self):
				item.unit_price = old_item.unit_price
				item.amount = old_item.amount
				continue
			catalog_rate = added_catalog_price(self, item)
			if item.get("use_price_override"):
				try:
					item.unit_price = float(decimal_value(item.get("override_unit_price")))
				except ValueError:
					frappe.throw(_("Manual unit price must be finite and nonnegative."))
			elif catalog_rate is not None:
				item.unit_price = float(catalog_rate)
			elif old_item and not old_item.get("use_price_override"):
				item.unit_price = old_item.unit_price
			elif item.quote_item:
				item.unit_price = frappe.db.get_value("NGS Quote Item", item.quote_item, "unit_price") or 0
			elif item.service:
				item.unit_price = frappe.db.get_value("NGS Service Catalog", item.service, "unit_price") or 0
				if item.project_type == SMALL_FRAGMENT_DNA and not is_controlled_adjustment(self):
					from ngs_hub.ngs_hub.doctype.ngs_quote.ngs_quote import NGSQuote
					preview = NGSQuote({"doctype": "NGS Quote", "items": [{
						"project_type": item.project_type, "service": item.service,
						"quantity": item.quantity, "million_reads_per_sample": item.million_reads_per_sample,
						"sample_type": item.sample_type, "data_analysis": item.data_analysis,
					}]})
					preview.apply_quote_rules()
					for field in ("service", "sample_type", "description", "species", "data_analysis",
						"million_reads_per_sample", "add_on_sequencing", "library_qc", "unit_price", "pricing_details"):
						item.set(field, preview.items[0].get(field))
					item.notes = preview.items[0].rule_notes
			item.amount = float((Decimal(str(item.quantity)) * Decimal(str(item.unit_price or 0))).quantize(
				Decimal("0.01"), rounding=ROUND_HALF_UP,
			))
			if is_controlled_adjustment(self):
				record_nonsequencing_pricing(item, old_item, catalog_price=catalog_rate)
		if self.sequencing_pricing_version and (not previous or is_controlled_adjustment(self)):
			try:
				self.sequencing_pricing_rates = apply_document_sequencing(
					self.items, catalog_price,
					self.sequencing_pricing_rates,
				)
			except (ValueError, ArithmeticError) as error:
				frappe.throw(_("Invalid whole-order sequencing pricing: {0}").format(str(error)))
		self.project_summary = build_project_summary(self.items)

	def before_cancel(self):
		release(self, frappe.get_doc(self.doctype, self.name, for_update=True))

	def on_trash(self):
		if self.get("purchase_authorization") and self.get("po_commitment"):
			frappe.throw(_("Cancel this order before deleting it to release its PO commitment."))

	def after_insert(self):
		self.attach_uploaded_files()
		self.link_quote()
		sync_ngs_order_to_sales_order(self)
		sync_ngs_order_to_frappe_crm_deal(self)

	def on_update(self):
		self.attach_uploaded_files()
		self.link_quote()
		sync_ngs_order_to_sales_order(self)
		sync_ngs_order_to_frappe_crm_deal(self)

	def copy_items_from_quote(self, quote):
		for quote_item in quote.items:
			read_depth = quote_item.read_depth
			if not read_depth and quote_item.million_reads_per_sample:
				read_depth = f"{quote_item.million_reads_per_sample:.15g}M"
			self.append("items", {
				"quote_item": quote_item.name,
				"service": quote_item.service,
				"project_type": quote_item.project_type,
				"sample_type": quote_item.sample_type,
				"description": quote_item.description,
				"quantity": quote_item.quantity,
				"species": quote_item.species,
				"read_depth": read_depth,
				"million_reads_per_sample": quote_item.million_reads_per_sample,
				"add_on_sequencing": quote_item.add_on_sequencing,
				"data_analysis": quote_item.data_analysis,
				"onsite_service": quote_item.onsite_service,
				"onsite_location": quote_item.onsite_location,
				"onsite_address": quote_item.onsite_address,
				"tissue_dissociation": quote_item.tissue_dissociation,
				"nuclei_extraction": quote_item.nuclei_extraction,
				"library_qc": quote_item.library_qc,
				"confirmed_tbd_fee": quote_item.confirmed_tbd_fee,
				"use_price_override": quote_item.get("use_price_override"),
				"override_unit_price": quote_item.get("override_unit_price"),
				"details_snapshot_version": 1,
				"unit_price": quote_item.unit_price,
				"amount": quote_item.amount,
				"notes": quote_item.rule_notes,
				"pricing_details": quote_item.get("pricing_details"),
			})

	def attach_uploaded_files(self):
		email_sample = self.flags.pop("sample_registration_source_id", None)
		if email_sample:
			file = frappe.get_doc("File", email_sample)
			frappe.get_doc({
				"doctype": "File", "file_name": file.file_name, "file_url": file.file_url, "is_private": 1,
				"attached_to_doctype": self.doctype, "attached_to_name": self.name,
				"attached_to_field": "sample_registration_form",
			}).insert(ignore_permissions=True)
		for fieldname in ("po_file", "sample_registration_form"):
			file_url = self.get(fieldname)
			if not file_url:
				continue
			file_name = self.flags.get("sample_registration_file_id") if fieldname == "sample_registration_form" else None
			if not file_name:
				file_name = frappe.db.get_value("File", {
					"file_url": file_url, "attached_to_doctype": self.doctype,
					"attached_to_name": self.name, "attached_to_field": fieldname,
				}, "name")
			if not file_name and not self.get("purchase_authorization"):
				file_name = frappe.db.get_value("File", {"file_url": file_url}, "name")
			if not file_name:
				continue
			file_doc = frappe.get_doc("File", file_name)
			if (
				file_doc.attached_to_doctype == self.doctype
				and file_doc.attached_to_name == self.name
				and file_doc.attached_to_field == fieldname
			):
				continue
			file_doc.db_set("attached_to_doctype", self.doctype, update_modified=False)
			file_doc.db_set("attached_to_name", self.name, update_modified=False)
			file_doc.db_set("attached_to_field", fieldname, update_modified=False)

	def link_quote(self):
		if is_controlled_adjustment(self):
			return
		if self.quote and frappe.db.exists("NGS Quote", self.quote):
			frappe.db.set_value("NGS Quote", self.quote, "order", self.name, update_modified=False)
			frappe.db.set_value("NGS Quote", self.quote, "status", "Converted to Order", update_modified=False)
