(() => {
	const doctype = "NGS Payment Allocation";
	const roles = ["NGS Internal Staff", "System Manager"];

	frappe.ui.form.on(doctype, {
		async refresh(frm) {
			if (frm.is_new() || frm.doc.movement_type !== "Apply"
				|| !(frappe.session.user === "Administrator" || frappe.user_roles.some((role) => roles.includes(role)))) {
				return;
			}
			const allocation = frm.doc.name;
			try {
				const {message: reversals} = await frappe.call({
					method: "frappe.desk.reportview.get_list", type: "GET",
					args: {doctype, filters: {reverses: allocation}, fields: ["name"], limit: 1},
				});
				if (frm.doc.name === allocation && Array.isArray(reversals) && !reversals.length) {
					frm.add_custom_button(__("Reverse Payment"), () => reversePayment(frm.doc), __("Reconciliation"));
				}
			} catch {
				frappe.show_alert({indicator: "orange", message: __("Could not check reversal status. Refresh to try again.")});
			}
		},
	});

	function reversePayment(allocation) {
		let busy = false;
		const dialog = new frappe.ui.Dialog({
			title: __("Reverse Payment Allocation"),
			static: true,
			fields: [
				{fieldtype: "Data", fieldname: "invoice", label: __("Invoice"), default: allocation.invoice, read_only: 1},
				{fieldtype: "Data", fieldname: "amount", label: __("Amount to Reverse"),
					default: `${allocation.amount} ${allocation.currency}`, read_only: 1},
				{fieldtype: "Small Text", fieldname: "reason", label: __("Reason"), reqd: 1},
				{fieldtype: "Check", fieldname: "confirmed",
					label: __("I confirm this ledger reversal. It does not refund the bank payment.")},
				{fieldtype: "HTML", fieldname: "feedback"},
			],
			primary_action_label: __("Reverse Allocation"),
			secondary_action_label: __("Cancel"),
			secondary_action() {
				if (!busy) dialog.hide();
			},
			async primary_action(values) {
				if (busy) return;
				const feedback = dialog.fields_dict.feedback.$wrapper;
				if (Number(values.confirmed) !== 1 || !values.reason?.trim()) {
					feedback.text(__("Confirm the reversal and enter a reason."));
					return;
				}

				busy = true;
				const primary = dialog.get_primary_btn();
				const secondary = dialog.get_secondary_btn();
				primary.prop("disabled", true);
				secondary.prop("disabled", true);
				feedback.text(__("Reversing allocation..."));
				try {
					const {message} = await frappe.call({
						method: "ngs_hub.api.payment_reconciliation.reverse_payment",
						type: "POST",
						args: {
							allocation: allocation.name,
							request_key: `desk-reverse:${allocation.name}`,
							reason: values.reason.trim(),
						},
					});
					if (!message?.name) throw new Error(__("No confirmation was returned. Retry with the same reason."));
					dialog.hide();
					frappe.set_route("Form", doctype, message.name);
				} catch (error) {
					feedback.text(error instanceof Error ? error.message : __("Reversal failed. Review the error and try again."));
				} finally {
					busy = false;
					primary.prop("disabled", false);
					secondary.prop("disabled", false);
				}
			},
		});
		dialog.fields_dict.feedback.$wrapper.attr("role", "status");
		dialog.$wrapper.one("hidden.bs.modal", () => dialog.$wrapper.remove());
		dialog.show();
	}
})();
