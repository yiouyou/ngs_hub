// Copyright (c) 2026, sz and contributors
// For license information, please see license.txt

frappe.ui.form.on("NGS Order", {
	async validate(frm) {
		const state = frm.__ngs_sequencing_preview;
		while (state?.pending) await Promise.race([state.pending, state.change]);
		if (state?.error) frappe.throw(__("Resolve the order pricing preview error before saving."));
	},
	refresh(frm) {
		frappe.ngs_item_details?.render(frm);
		frm.add_custom_button(__("Customer"), () => {
			if (frm.doc.customer) frappe.set_route("Form", "NGS Customer", frm.doc.customer);
		}, __("Open"));
		frm.add_custom_button(__("Quote"), () => {
			if (frm.doc.quote) frappe.set_route("Form", "NGS Quote", frm.doc.quote);
		}, __("Open"));
		if (!frm.is_new()) {
			const grid = frm.fields_dict?.items?.grid;
			if (grid?.update_docfield_property) {
				for (const field of ["quote_item", "service", "project_type", "sample_type", "description", "quantity",
					"read_depth", "data_analysis", "onsite_service", "onsite_location", "onsite_address",
					"tissue_dissociation", "nuclei_extraction", "library_qc"]) {
					grid.update_docfield_property(field, "read_only", 1);
				}
			}
			add_review_buttons(frm);
			add_order_billing_buttons(frm);
			add_sample_intake_button(frm);
			add_mock_shipments_button(frm);
		}
	},
});

function add_sample_intake_button(frm) {
	const roles = frappe.user_roles || [];
	if (!roles.some(role => ["NGS Internal Staff", "System Manager"].includes(role))) return;
	const lines = (frm.doc.items || []).filter(row => !row.is_processing_fee && (row.service || row.quote_item));
	if (frm.doc.docstatus === 2 || !frm.doc.purchase_authorization || !lines.length ||
		!["Submitted", "In Review", "Accepted", "In Progress"].includes(frm.doc.status)) return;
	frm.add_custom_button(__("Confirm Sample Receipt"), () => {
		if (!saved_order_required(frm)) return;
		const list = (value) => (value || "").split(/\r?\n/).map(line => line.trim()).filter(Boolean);
		const dialog = new frappe.ui.Dialog({
			title: __("Confirm Sample Receipt"),
			fields: [
				{fieldname: "order_item", fieldtype: "Select", label: __("Service line"), reqd: 1,
					options: lines.map(row => ({value: row.name, label: `${row.idx}. ${row.project_type || row.service}`}))},
				{fieldname: "shipment_reference", fieldtype: "Data", label: __("Shipment or receipt reference"), reqd: 1},
				{fieldname: "mode", fieldtype: "Select", label: __("Receipt mode"), options: "Mail\nOnsite\nPickup\nDropoff", reqd: 1},
				{fieldname: "tracking_number", fieldtype: "Data", label: __("Tracking number")},
				{fieldname: "carrier", fieldtype: "Data", label: __("Carrier")},
				{fieldname: "sample_ids", fieldtype: "Small Text", label: __("Received sample IDs (one per line)"), reqd: 1},
				{fieldname: "expected_ids", fieldtype: "Small Text", label: __("Expected sample IDs (one per line)")},
				{fieldname: "return_requested", fieldtype: "Select", label: __("Return requested for these samples"),
					options: "Unconfirmed\nYes\nNo", default: "Unconfirmed"},
				{fieldname: "class_type", fieldtype: "Select", label: __("Lab class (for custom services)"),
					options: "\nDNAseq\nRNAseq\nSingleCell\nMeta"},
			],
			primary_action_label: __("Confirm Receipt"),
			async primary_action(values) {
				if (dialog.__ngs_busy) return;
				dialog.__ngs_busy = true;
				dialog.get_primary_btn().prop("disabled", true);
				try {
					const {sample_ids, expected_ids, return_requested, ...receipt} = values;
					const answer = await frappe.call({
						method: "ngs_hub.api.sample_intake.confirm_receipt", type: "POST", freeze: true,
						args: { ...receipt, order_name: frm.doc.name,
							samples: JSON.stringify(list(sample_ids).map(id => ({id, return_requested}))),
							expected_samples: expected_ids ? JSON.stringify(list(expected_ids)) : undefined },
					});
					if (answer.message?.transfer) {
						dialog.hide();
						frappe.set_route("Form", "NGS Sample Transfer", answer.message.transfer);
					}
				} finally {
					dialog.__ngs_busy = false;
					dialog.get_primary_btn().prop("disabled", false);
				}
			},
		});
		dialog.show();
	}, __("Actions"));
}

function add_mock_shipments_button(frm) {
	if (!(frappe.user_roles || []).some(role => ["NGS Internal Staff", "System Manager"].includes(role))) return;
	frm.add_custom_button(__("Mock Shipments"), () => open_mock_shipments(frm), __("Actions"));
}

function mock_shipment_checked(value) {
	return value === true || value === 1 || value === "1";
}

async function mock_shipment_call(action, args, write = false) {
	try {
		const response = await frappe.call({
			method: `ngs_hub.api.shipments.${action}`,
			type: write ? "POST" : "GET",
			args,
			freeze: write,
		});
		return response?.exc ? null : response;
	} catch (error) {
		if (!error?.responseJSON?._server_messages) {
			frappe.msgprint(__("The mock shipment request failed. Please try again."));
		}
		return null;
	}
}

async function open_mock_shipments(frm, selected = "") {
	if (frm.is_new() || !saved_order_required(frm) || frm.__ngs_mock_shipments_loading) return;
	if (frm.__ngs_mock_shipments_dialog?.is_visible) return;
	const order_name = frm.doc.name;
	frm.__ngs_mock_shipments_loading = true;
	try {
		const response = await mock_shipment_call("list_shipments", {order_name});
		if (!response || frm.doc.name !== order_name) return;
		const data = response.message;
		if (!mock_shipment_checked(data?.enabled)) {
			frappe.msgprint(__("Mock shipping is not enabled on this site."));
			return;
		}
		show_mock_shipments(frm, order_name, data, selected);
	} finally {
		frm.__ngs_mock_shipments_loading = false;
	}
}

function mock_shipment_element(parent, tag, text) {
	const element = document.createElement(tag);
	if (text != null) element.textContent = text;
	parent.append(element);
	return element;
}

function mock_shipment_label_url(value) {
	if (typeof value !== "string" || !value.trim()) return null;
	try {
		const url = new URL(value, window.location.origin);
		return (url.protocol === "http:" || url.protocol === "https:") &&
			url.origin === window.location.origin && !url.username && !url.password ? url.href : null;
	} catch {
		return null;
	}
}

function show_mock_shipments(frm, order_name, {shipments = [], returnable_samples = []}, selected) {
	const can_edit = frm.doc.docstatus === 0 &&
		["Submitted", "In Review", "Accepted", "In Progress", "Completed"].includes(frm.doc.status) &&
		frm.doc.purchase_authorization && frm.doc.quote && Number(frm.doc.po_commitment) > 0;
	const can_create = can_edit && frm.doc.status !== "Completed";
	const dialog = new frappe.ui.Dialog({
		title: __("Mock Shipments"),
		animate: false,
		fields: [{fieldname: "shipments", fieldtype: "HTML"}],
		secondary_action_label: can_create ? __("New Shipment") : undefined,
		secondary_action: can_create ? () => {
			dialog.hide();
			show_mock_shipment_create(frm, order_name, returnable_samples);
		} : undefined,
	});
	frm.__ngs_mock_shipments_dialog = dialog;
	dialog.$wrapper.one("hidden.bs.modal", () => {
		if (frm.__ngs_mock_shipments_dialog === dialog) frm.__ngs_mock_shipments_dialog = null;
		dialog.$wrapper.remove();
	});
	const root = dialog.fields_dict.shipments.$wrapper.get(0);
	if (!shipments.length) {
		mock_shipment_element(root, "p", __("No mock shipments for this order."));
	} else {
		const label = mock_shipment_element(root, "label", __("Shipment"));
		label.className = "control-label";
		const select = mock_shipment_element(label, "select");
		select.className = "form-control";
		const by_name = new Map(shipments.map(row => [row.name, row]));
		for (const row of shipments) {
			const option = mock_shipment_element(select, "option", [row.reference || row.name, row.direction, row.status].join(" / "));
			option.value = row.name;
		}
		if (by_name.has(selected)) select.value = selected;
		const details = mock_shipment_element(root, "div");
		const render = () => {
			const row = by_name.get(select.value);
			details.replaceChildren();
			if (!row) return;
			const list = mock_shipment_element(details, "dl");
			const yes_no = value => mock_shipment_checked(value) ? __("Yes") : __("No");
			const fields = [
				[__("Payer"), row.payer],
				[__("Freight authorized"), yes_no(row.allow_freight)],
				[__("FedEx fallback approved"), yes_no(row.allow_carrier_fallback)],
				[__("Estimated carrier cost"), row.estimated_cost],
				[__("Actual carrier cost"), row.actual_cost],
				[__("Shipping charge"), row.shipping_charge],
				[__("Simulated Carrier"), row.mock_carrier],
				[__("Tracking number"), row.tracking_number],
			];
			if (row.direction === "Return") {
				fields.splice(2, 0, [__("Return fee authorized"), yes_no(row.allow_return_fee)]);
				fields.splice(-1, 0, [__("Return fee"), row.return_fee]);
			}
			for (const [key, value] of fields) {
				if (value == null || value === "") continue;
				mock_shipment_element(list, "dt", key);
				mock_shipment_element(list, "dd", String(value));
			}
			if (["Label Ready", "Dispatched"].includes(row.status)) {
				const url = mock_shipment_label_url(row.label_url);
				if (url) {
					const link = mock_shipment_element(details, "a", __("Download / Reprint Label"));
					link.className = "btn btn-default btn-sm";
					link.href = url;
					link.target = "_blank";
					link.rel = "noopener noreferrer";
				}
			}
			if (!can_edit) return;
			const action = (label, run) => {
				const button = mock_shipment_element(details, "button", label);
				button.type = "button";
				button.className = "btn btn-default btn-sm";
				button.addEventListener("click", () => {
					if (!dialog.is_visible) return;
					dialog.hide();
					run();
				});
			};
			const terms = () => show_mock_shipment_terms(frm, order_name, row);
			const void_shipment = title => show_mock_shipment_action(frm, order_name, row, "void_label",
				title, __("Void this mock shipment? Any selected samples will be released."));
			switch (row.status) {
				case "Pending Terms":
					action(__("Confirm Terms"), terms);
					action(__("Void Shipment"), () => void_shipment(__("Void Shipment")));
					break;
				case "Ready for Label":
					if (mock_shipment_checked(row.terms_confirmed)) {
						action(__("Generate Label"), () => show_mock_shipment_action(frm, order_name, row, "issue_label",
							__("Generate Label"), __("Generate a simulated label for this shipment.")));
					}
					action(__("Edit Terms"), terms);
					action(__("Void Shipment"), () => void_shipment(__("Void Shipment")));
					break;
				case "Label Ready":
					action(__("Void Label"), () => void_shipment(__("Void Label")));
					action(__("Confirm Dispatch"), () => show_mock_shipment_action(frm, order_name, row, "confirm_dispatch",
						__("Confirm Dispatch"), __("Record dispatch and apply any authorized charges to the order."), [
							{fieldname: "actual_cost", fieldtype: "Currency", label: __("Actual carrier cost"), reqd: 1,
								non_negative: 1},
						]));
					break;
			}
		};
		select.addEventListener("change", render);
		render();
	}
	dialog.show();
}

function mock_shipment_form(frm, order_name, selected, title, fields, submit) {
	const dialog = new frappe.ui.Dialog({
		title,
		fields,
		animate: false,
		secondary_action_label: __("Back to Shipments"),
		secondary_action: () => {
			if (dialog.__ngs_busy) return;
			dialog.hide();
			void open_mock_shipments(frm, selected);
		},
		primary_action_label: title,
		async primary_action(values) {
			if (dialog.__ngs_busy || frm.doc.name !== order_name || !saved_order_required(frm)) return;
			dialog.__ngs_busy = true;
			dialog.get_primary_btn().prop("disabled", true);
			dialog.get_secondary_btn().prop("disabled", true);
			try {
				const result = await submit(values);
				if (!result) return;
				const reopen = dialog.is_visible && frm.doc.name === order_name;
				dialog.hide();
				if (!reopen) return;
				if (result.reload_order) {
					try {
						await frm.reload_doc();
					} catch {
						frappe.msgprint(__("Dispatch was recorded. Reload the order to see the updated charges."));
					}
				}
				if (frm.doc.name === order_name) await open_mock_shipments(frm, result.name || selected);
			} finally {
				dialog.__ngs_busy = false;
				dialog.get_primary_btn().prop("disabled", false);
				dialog.get_secondary_btn().prop("disabled", false);
			}
		},
	});
	dialog.$wrapper.one("hidden.bs.modal", () => dialog.$wrapper.remove());
	return dialog;
}

function show_mock_shipment_create(frm, order_name, samples) {
	const directions = samples.length ? "Inbound\nReturn" : "Inbound";
	let sample_list;
	const dialog = mock_shipment_form(frm, order_name, "", __("Create Mock Shipment"), [
		{fieldname: "reference", fieldtype: "Data", label: __("Shipment Reference"), reqd: 1},
		{fieldname: "direction", fieldtype: "Select", label: __("Direction"), options: directions, reqd: 1,
			default: "Inbound", onchange() {
				if (sample_list) sample_list.hidden = dialog.get_value("direction") !== "Return";
			}},
		{fieldname: "samples", fieldtype: "HTML"},
	], async values => {
		const reference = values.reference.trim();
		const names = values.direction === "Return"
			? Array.from(sample_list.querySelectorAll("input:checked"), input => input.value) : [];
		if (!reference || (values.direction === "Return" && !names.length)) {
			frappe.msgprint(!reference ? __("Enter a shipment reference.") : __("Select at least one sample to return."));
			return null;
		}
		const response = await mock_shipment_call("create_shipment", {
			order_name, reference, direction: values.direction, samples: JSON.stringify(names),
		}, true);
		return response && {name: response.message?.name};
	});
	sample_list = mock_shipment_element(dialog.fields_dict.samples.$wrapper.get(0), "fieldset");
	sample_list.hidden = dialog.get_value("direction") !== "Return";
	mock_shipment_element(sample_list, "legend", __("Return samples"));
	for (const sample of samples) {
		const row = mock_shipment_element(sample_list, "div");
		const label = mock_shipment_element(row, "label");
		const control = mock_shipment_element(label, "input");
		control.type = "checkbox";
		control.value = sample.name;
		label.append(document.createTextNode(` ${sample.label || sample.name}`));
	}
	dialog.show();
}

function show_mock_shipment_terms(frm, order_name, row) {
	const returning = row.direction === "Return";
	const title = row.status === "Ready for Label" ? __("Edit Terms") : __("Confirm Terms");
	const dialog = mock_shipment_form(frm, order_name, row.name, title, [
		{fieldname: "payer", fieldtype: "Select", label: __("Carrier Payer"),
			options: "Company\nCustomer\nThird party", default: row.payer || "Company", reqd: 1},
		{fieldname: "allow_freight", fieldtype: "Check", label: __("PO authorizes freight charges"),
			depends_on: "eval:doc.payer === 'Company'",
			default: mock_shipment_checked(row.allow_freight) ? 1 : 0},
		...(returning ? [{fieldname: "allow_return_fee", fieldtype: "Check", label: __("PO authorizes the return fee"),
			default: mock_shipment_checked(row.allow_return_fee) ? 1 : 0}] : []),
		{fieldname: "allow_carrier_fallback", fieldtype: "Check", label: __("Allow simulated FedEx fallback"),
			default: mock_shipment_checked(row.allow_carrier_fallback) ? 1 : 0},
		{fieldname: "estimated_cost", fieldtype: "Currency", label: __("Estimated carrier cost"),
			default: row.estimated_cost ?? 0, non_negative: 1, reqd: 1},
		{fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1},
	], async ({payer, allow_freight, allow_return_fee, allow_carrier_fallback, estimated_cost, reason}) => {
		if (returning && !mock_shipment_checked(allow_return_fee)) {
			frappe.msgprint(__("The PO must authorize the return fee before confirming return terms."));
			return null;
		}
		const response = await mock_shipment_call("confirm_terms", {
			shipment: row.name, payer, allow_freight: payer === "Company" && mock_shipment_checked(allow_freight) ? 1 : 0,
			allow_return_fee: allow_return_fee || 0, allow_carrier_fallback: allow_carrier_fallback || 0,
			estimated_cost, reason,
		}, true);
		return response && {};
	});
	dialog.show();
}

function show_mock_shipment_action(frm, order_name, row, method, title, description, fields = []) {
	const dialog = mock_shipment_form(frm, order_name, row.name, title,
		[{fieldname: "confirmation", fieldtype: "HTML"}, ...fields], async values => {
			const args = {shipment: row.name};
			if (method === "confirm_dispatch") args.actual_cost = values.actual_cost;
			const response = await mock_shipment_call(method, args, true);
			return response && {reload_order: method === "confirm_dispatch"};
		});
	const root = dialog.fields_dict.confirmation.$wrapper.get(0);
	mock_shipment_element(root, "p", row.reference || row.name);
	mock_shipment_element(root, "p", description);
	dialog.show();
}

function add_order_billing_buttons(frm) {
	const roles = frappe.user_roles || [];
	if (!roles.some(role => ["NGS Internal Staff", "System Manager"].includes(role))) return;
	if (frm.doc.docstatus === 0 && frm.doc.status !== "Cancelled") {
		frm.add_custom_button(__("Adjust Order"), () => show_order_adjustment(frm), __("Actions"));
	}
	const po_order = Boolean(frm.doc.purchase_authorization);
	const can_finish = po_order && ["Submitted", "In Review", "Accepted", "In Progress", "Completed"].includes(frm.doc.status);
	if (can_finish && (frm.doc.docstatus === 0 || (frm.doc.docstatus === 1 && frm.doc.status === "Completed"))) {
		const action = frm.doc.status === "Completed" ? __("Finalize Invoice") : __("Complete Order");
		frm.add_custom_button(action, async () => {
			if (!saved_order_required(frm) || frm.__ngs_invoice_busy) return;
			frm.__ngs_invoice_busy = true;
			try {
				const response = await frappe.call({
					method: "ngs_hub.api.invoicing.complete_order",
					type: "POST", args: { order_name: frm.doc.name }, freeze: true,
					freeze_message: __("Finalizing order billing..."),
				});
				if (response.message?.completion_status === "Pending Freight") {
					frappe.msgprint(__("Order completed. Resolve {0} outstanding shipment(s) before invoicing.", [
						response.message.pending_shipments.length,
					]));
					await frm.reload_doc();
					return;
				}
				if (response.message?.name) {
					frappe.show_alert({ message: response.message.existing
						? __("Existing invoice opened.")
						: __("Invoice generated."), indicator: "green" });
					frappe.set_route("Form", "NGS Invoice", response.message.name);
				}
			} finally {
				frm.__ngs_invoice_busy = false;
			}
		}, __("Invoices"));
	}
	frm.add_custom_button(__("View Invoices"), () => {
		frappe.route_options = { order: frm.doc.name };
		frappe.set_route("List", "NGS Invoice");
	}, __("Invoices"));
}

function saved_order_required(frm) {
	if (frm.is_dirty?.()) {
		frappe.msgprint(__("Save order changes first."));
		return false;
	}
	return true;
}

function show_order_adjustment(frm) {
	if (!saved_order_required(frm)) return;
	const dialog = new frappe.ui.Dialog({
		title: __("Adjust Order"), size: "extra-large",
		fields: [
			{ fieldname: "items", fieldtype: "Table", label: __("Order Items"),
				cannot_add_rows: true, cannot_delete_rows: true, in_place_edit: true,
				data: (frm.doc.items || []).filter(row => !row.shipment_charge_ref).map(row => ({ name: row.name, row_name: row.name,
					product: row.description || row.project_type, quantity: row.quantity,
					remove: 0,
					use_price_override: row.use_price_override || 0,
					override_unit_price: row.use_price_override ? row.override_unit_price || 0 : row.unit_price })),
				fields: [
					{ fieldname: "row_name", fieldtype: "Data", hidden: true },
					{ fieldname: "product", fieldtype: "Data", label: __("Product"), read_only: true, in_list_view: 1 },
					{ fieldname: "quantity", fieldtype: "Float", label: __("Quantity"), precision: 9, in_list_view: 1, reqd: 1 },
					{ fieldname: "remove", fieldtype: "Check", label: __("Remove"), in_list_view: 1 },
					{ fieldname: "use_price_override", fieldtype: "Check", label: __("Manual Price"), in_list_view: 1 },
					{ fieldname: "override_unit_price", fieldtype: "Currency", label: __("Manual Unit Price"), precision: 9, in_list_view: 1 },
				] },
			{ fieldname: "catalog_service", fieldtype: "Link", options: "NGS Service Catalog", label: __("Add Catalog Service"),
				get_query: () => ({ filters: { enabled: 1, project_type: "Custom Project",
					service_group: ["in", ["Custom", "Data Analysis", "Sample Processing"]] } }),
			},
			{ fieldname: "catalog_quantity", fieldtype: "Float", label: __("New Service Quantity"), precision: 9,
				default: 1, non_negative: 1, depends_on: "eval:doc.catalog_service",
				mandatory_depends_on: "eval:doc.catalog_service",
			},
			{ fieldname: "processing_fee", fieldtype: "Currency", label: __("Sample Processing Fee"), default: 0 },
			{ fieldname: "processing_description", fieldtype: "Small Text", label: __("Processing Description") },
			{ fieldname: "customer_discount_amount", fieldtype: "Currency", label: __("Customer Discount (USD)"),
				options: "USD", precision: 2, default: frm.doc.customer_discount_amount || 0 },
			{ fieldname: "set_final_total", fieldtype: "Check", label: __("Set Final Total") },
			{ fieldname: "final_total", fieldtype: "Currency", label: __("Final Total (After Discount)"),
				depends_on: "eval:doc.set_final_total", mandatory_depends_on: "eval:doc.set_final_total" },
			{ fieldname: "reason", fieldtype: "Small Text", label: __("Adjustment Reason"), reqd: 1 },
		],
		primary_action_label: __("Apply Adjustment"),
		async primary_action(values) {
			if (dialog.__ngs_busy) return;
			dialog.__ngs_busy = true;
			dialog.get_primary_btn().prop("disabled", true);
			try {
				const args = {
					order_name: frm.doc.name, reason: values.reason,
					items: JSON.stringify((values.items || []).map(row => ({ name: row.row_name,
						quantity: row.remove ? 0 : row.quantity, use_price_override: row.use_price_override || 0,
						override_unit_price: row.use_price_override ? row.override_unit_price || 0 : 0 }))),
					processing_fee: values.processing_fee || 0,
					processing_description: values.processing_description || "",
				};
				if (values.catalog_service) {
					args.catalog_item = JSON.stringify({ service: values.catalog_service, quantity: values.catalog_quantity });
				}
				if (values.set_final_total) args.final_total = values.final_total;
				if (Number(values.customer_discount_amount || 0) !== Number(frm.doc.customer_discount_amount || 0)) {
					args.customer_discount_amount = values.customer_discount_amount || 0;
				}
				await frappe.call({ method: "ngs_hub.api.order_adjustments.adjust_order", type: "POST",
					args, freeze: true, freeze_message: __("Updating order...") });
				dialog.hide();
				await frm.reload_doc();
			} finally {
				dialog.__ngs_busy = false;
				dialog.get_primary_btn().prop("disabled", false);
			}
		},
	});
	dialog.show();
	dialog.fields_dict?.items?.grid?.wrapper.find(
		".grid-add-row, .grid-add-multiple-rows, .grid-upload, .grid-download, .grid-duplicate-rows, .grid-remove-rows, .grid-remove-all-rows"
	).remove();
}

frappe.ui.form.on("NGS Order Item", {
	items_remove(frm) {
		frappe.ngs_item_details?.render(frm);
		return preview_order_sequencing(frm);
	},
	quantity(frm, cdt, cdn) {
		return update_order_item_amount(frm, cdt, cdn);
	},
	...Object.fromEntries([
		"project_type", "service", "sample_type", "species", "read_depth", "million_reads_per_sample",
		"data_analysis", "description", "notes", "onsite_service", "onsite_location", "onsite_address",
		"library_qc", "tissue_dissociation", "nuclei_extraction", "add_on_sequencing",
		"confirmed_tbd_fee", "use_price_override", "override_unit_price", "unit_price", "amount",
	].map((field) => [field, (frm) => frappe.ngs_item_details?.render(frm)])),
});

function update_order_item_amount(frm, cdt, cdn) {
	const row = locals[cdt][cdn];
	const state = frm.doc.sequencing_pricing_version && !frm.is_new?.() ? order_pricing_state(frm) : null;
	if (state) state.error = null;
	const task = frappe.model.set_value(cdt, cdn, "amount", flt(row.quantity) * flt(row.unit_price)).then(() => {
		frm.refresh_field("items");
		frappe.ngs_item_details?.render(frm);
		return preview_order_sequencing(frm);
	});
	if (state) {
		state.pending = task;
		wake_order_pricing(state);
		task.then(() => {
			if (state.pending === task) state.pending = null;
			wake_order_pricing(state);
		}, error => {
			if (state.pending === task) { state.pending = null; state.error = error; }
			wake_order_pricing(state);
		});
	}
	return task;
}

function wake_order_pricing(state) {
	state.wake?.();
	state.change = new Promise(resolve => { state.wake = resolve; });
}

function order_pricing_state(frm) {
	let state = frm.__ngs_sequencing_preview;
	if (!state || state.doc !== frm.doc) {
		state = frm.__ngs_sequencing_preview = { doc: frm.doc, token: 0, pending: null, error: null };
		wake_order_pricing(state);
	}
	return state;
}

function preview_order_sequencing(frm) {
	if (!frm.doc.sequencing_pricing_version || frm.is_new?.()) return Promise.resolve();
	const state = order_pricing_state(frm);
	const token = ++state.token;
	state.error = null;
	const quantities = () => (frm.doc.items || []).map(row => ({ name: row.name, quantity: row.quantity }));
	const inputs = JSON.stringify(quantities());
	if (!(frm.doc.items || []).some(row => row.project_type === "Sequencing Only - 1M Reads")) {
		state.pending = null;
		wake_order_pricing(state);
		return Promise.resolve();
	}
	const current = () => state.doc === frm.doc && token === state.token && inputs === JSON.stringify(quantities());
	const task = (async () => {
		try {
			const response = await frappe.call({
				method: "ngs_hub.api.desk_order.preview_order_sequencing",
				args: { order_name: frm.doc.name, items: inputs }, silent: true,
			});
			if (!current()) return;
			const rows = response.message?.items;
			if (!Array.isArray(rows) || rows.length !== frm.doc.items.length || new Set(rows.map(row => row.name)).size !== rows.length ||
				!rows.every(row => {
					const item = row && frm.doc.items.find(item => item.name === row.name);
					return item && Number.isFinite(row.unit_price) && row.unit_price >= 0 &&
						Number.isFinite(row.amount) && row.amount >= 0 &&
						Math.abs(row.unit_price * Number(item.quantity) - row.amount) <= 0.005 + 1e-9 &&
						(item.project_type !== "Sequencing Only - 1M Reads" ||
							typeof row.pricing_details === "string" && row.pricing_details.length > 0);
				})) {
				throw new Error(__("Invalid order pricing preview."));
			}
			for (const values of rows) {
				const row = frm.doc.items.find(item => item.name === values.name);
				for (const field of ["unit_price", "amount", "pricing_details", "notes"]) row[field] = values[field];
			}
			frm.refresh_field("items");
			frappe.ngs_item_details?.render(frm);
		} catch (error) {
			if (!current()) return;
			state.error = error;
			frappe.show_alert({ message: __("Order pricing preview failed. Edit the quantity to retry."), indicator: "red" });
		} finally {
			if (state.token === token) state.pending = null;
			wake_order_pricing(state);
		}
	})();
	state.pending = task;
	wake_order_pricing(state);
	return task;
}

function add_review_buttons(frm) {
	if (["Draft", "Submitted"].includes(frm.doc.status)) {
		frm.add_custom_button(__("Start Review"), () => {
			call_order_review(frm, "start_review");
		}, __("Review"));
	}
	if (["Submitted", "In Review"].includes(frm.doc.status)) {
		frm.add_custom_button(__("Accept Order"), () => {
			call_order_review(frm, "accept_order");
		}, __("Review"));
	}
	if (frm.doc.status === "Accepted") {
		frm.add_custom_button(__("Submit ERPNext Sales Order"), () => {
			frappe.confirm(
				__("Submit the linked ERPNext Sales Order? This makes the Sales Order official."),
				() => call_order_review(frm, "submit_erpnext_sales_order")
			);
		}, __("Review"));
	}
}

function call_order_review(frm, method) {
	frappe.call({
		method: `ngs_hub.api.order_review.${method}`,
		args: {
			order_name: frm.doc.name,
		},
		freeze: true,
		callback: () => {
			frm.reload_doc();
		},
	});
}
