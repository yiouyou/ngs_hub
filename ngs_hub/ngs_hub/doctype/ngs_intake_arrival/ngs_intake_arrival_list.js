frappe.listview_settings["NGS Intake Arrival"] = {
	filters: [["status", "=", "Unlinked"]],
	onload(listview) {
		if (!(frappe.user_roles || []).some(role => ["NGS Internal Staff", "System Manager"].includes(role))) return;
		listview.page.add_inner_button(__("Record Physical Arrival"), () => {
			const dialog = new frappe.ui.Dialog({
				title: __("Record Physical Arrival"),
				fields: [
					{fieldname: "shipment_reference", fieldtype: "Data", label: __("Custody Reference"), reqd: 1},
					{fieldname: "customer", fieldtype: "Link", label: __("Known Customer"), options: "NGS Customer"},
					{fieldname: "mode", fieldtype: "Select", label: __("Mode"),
						options: "Mail\nOnsite\nPickup\nDropoff", reqd: 1},
					{fieldname: "tracking_number", fieldtype: "Data", label: __("Tracking Number")},
					{fieldname: "carrier", fieldtype: "Data", label: __("Carrier")},
					{fieldname: "sample_ids", fieldtype: "Small Text", label: __("Received Sample IDs (one per line)"), reqd: 1},
					{fieldname: "return_requested", fieldtype: "Select", label: __("Return Requested"),
						options: "Unconfirmed\nYes\nNo", default: "Unconfirmed"},
				],
				primary_action_label: __("Record Arrival"),
				async primary_action({sample_ids, return_requested, ...details}) {
					if (dialog.__ngs_busy) return;
					dialog.__ngs_busy = true;
					dialog.get_primary_btn().prop("disabled", true);
					try {
						const samples = sample_ids.split(/\r?\n/).map(id => id.trim()).filter(Boolean)
							.map(id => ({id, return_requested}));
						const result = await frappe.call({
							method: "ngs_hub.api.sample_intake.record_arrival", type: "POST", freeze: true,
							args: {...details, samples: JSON.stringify(samples)},
						});
						if (result.message?.name) {
							dialog.hide();
							frappe.set_route("Form", "NGS Intake Arrival", result.message.name);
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
};
