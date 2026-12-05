frappe.ui.form.on("NGS Intake Arrival", {
	refresh(frm) {
		if (frm.doc.status !== "Unlinked" ||
			!(frappe.user_roles || []).some(role => ["NGS Internal Staff", "System Manager"].includes(role))) return;
		frm.add_custom_button(__("Claim for Order"), () => {
			let load = 0;
			const dialog = new frappe.ui.Dialog({
				title: __("Claim for Order"),
				fields: [
					{fieldname: "order_name", fieldtype: "Link", label: __("Order"), options: "NGS Order", reqd: 1,
						get_query: () => ({filters: {
							status: ["in", ["Submitted", "In Review", "Accepted", "In Progress"]],
							...(frm.doc.customer ? {customer: frm.doc.customer} : {}),
						}}),
						async onchange() {
							const request = ++load;
							const name = dialog.get_value("order_name");
							dialog.set_df_property("order_item", "options", [""]);
							await dialog.set_value("order_item", "");
							if (!name) return;
							const order = await frappe.db.get_doc("NGS Order", name);
							if (request !== load || name !== dialog.get_value("order_name")) return;
							const lines = (order.items || []).filter(row => !row.is_processing_fee &&
								(row.service || (row.quote_item && row.project_type?.toLowerCase() === "custom project")));
							dialog.set_df_property("order_item", "options", ["", ...lines.map(row => ({
								value: row.name, label: `${row.idx}. ${row.project_type || row.service}`,
							}))]);
						}},
					{fieldname: "order_item", fieldtype: "Select", label: __("Service Line"), reqd: 1},
					{fieldname: "expected_ids", fieldtype: "Small Text", label: __("Expected Sample IDs (one per line)")},
					{fieldname: "class_type", fieldtype: "Select", label: __("Lab Class (for custom services)"),
						options: "\nDNAseq\nRNAseq\nSingleCell\nMeta"},
				],
				primary_action_label: __("Claim Arrival"),
				async primary_action({expected_ids, ...target}) {
					if (dialog.__ngs_busy) return;
					dialog.__ngs_busy = true;
					dialog.get_primary_btn().prop("disabled", true);
					try {
						const expected = (expected_ids || "").split(/\r?\n/).map(id => id.trim()).filter(Boolean);
						const result = await frappe.call({
							method: "ngs_hub.api.sample_intake.claim_arrival", type: "POST", freeze: true,
							args: {...target, arrival_name: frm.doc.name,
								expected_samples: expected.length ? JSON.stringify(expected) : undefined},
						});
						if (result.message?.transfer) {
							dialog.hide();
							await frm.reload_doc();
						}
					} finally {
						dialog.__ngs_busy = false;
						dialog.get_primary_btn().prop("disabled", false);
					}
				},
			});
			dialog.show();
		});
	},
});
