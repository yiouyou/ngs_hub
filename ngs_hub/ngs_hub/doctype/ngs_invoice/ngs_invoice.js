frappe.ui.form.on("NGS Invoice", {
	refresh(frm) {
		if (frm.is_new()) return;
		if (frm.doc.pdf_file) {
			frm.add_custom_button(__("Download PDF"), () => {
				window.open(
					"/api/method/ngs_hub.api.invoicing.download_invoice?invoice_name=" +
						encodeURIComponent(frm.doc.name),
					"_blank",
					"noopener"
				);
			});
		}
		if (["Portal", "Both"].includes(frm.doc.invoice_delivery_method)) {
			frm.add_custom_button(__("Portal Delivery"), () => open_invoice_portal_delivery(frm), __("Delivery"));
		}
		if (frm.doc.status !== "Issued" || !frappe.model.can_write("NGS Invoice")) return;
		if (frm.doc.invoice_delivery_method !== "Portal") {
			frm.add_custom_button(__("Resend Invoice"), () => {
				frappe.confirm(
					__("Queue this invoice again to {0}?", [
						frappe.utils.escape_html(frm.doc.invoice_email_address),
					]),
					() => frappe.call({
						method: "ngs_hub.api.invoicing.resend_invoice",
						type: "POST", args: { invoice_name: frm.doc.name },
						freeze: true,
						callback: () => frappe.show_alert({ message: __("Invoice email queued"), indicator: "green" }),
					})
				);
			});
		}
		frm.add_custom_button(__("Void Invoice"), () => {
			frappe.prompt(
				{ fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1 },
				({ reason }) => frappe.confirm(
					__("Void this invoice? Its number and original PDF will be retained. Pending emails will be stopped; previously sent copies remain with recipients. Do not retry or force-send its cancelled Email Queue entries."),
					() => frappe.call({
						method: "ngs_hub.api.invoicing.void_invoice",
						type: "POST", args: { invoice_name: frm.doc.name, reason },
						freeze: true,
						callback: () => frm.reload_doc(),
					})
				),
				__("Void Invoice"),
				__("Continue")
			);
		});
	},
});

async function open_invoice_portal_delivery(frm) {
	const invoice_name = frm.doc.name;
	const result = await frappe.call({
		method: "ngs_hub.api.invoice_delivery.portal_history",
		type: "GET", args: { invoice_name },
	});
	if (!result.message || frm.doc.name !== invoice_name) return;
	const {status, events, open_attempt} = result.message;
	const writable = frm.doc.status === "Issued" && frappe.model.can_write("NGS Invoice");
	const dialog = new frappe.ui.Dialog({
		title: __("Portal Delivery"),
		fields: [{fieldname: "history", fieldtype: "HTML"}],
		primary_action_label: open_attempt ? __("Record Decision") : __("Record Submission"),
		primary_action: !writable || status === "Accepted" ? undefined : () => {
			const fields = [
				...(open_attempt ? [{
					fieldname: "decision", fieldtype: "Select", label: __("Decision"),
					options: "\nAccepted\nRejected", reqd: 1,
				}] : []),
				{fieldname: "receipt", fieldtype: "Data", label: __("Portal Receipt Reference"), reqd: 1},
				{fieldname: "notes", fieldtype: "Small Text", label: __("Notes or Rejection Reason")},
			];
			frappe.prompt(fields, async (values) => {
				const action = open_attempt ? "record_portal_decision" : "record_portal_submission";
				await frappe.call({
					method: `ngs_hub.api.invoice_delivery.${action}`,
					type: "POST", freeze: true,
					args: {invoice_name, ...values, ...(open_attempt ? {attempt: open_attempt} : {})},
				});
				dialog.hide();
				await frm.reload_doc();
				await open_invoice_portal_delivery(frm);
			}, open_attempt ? __("Record Portal Decision") : __("Record Portal Submission"), __("Save"));
		},
	});
	const root = dialog.fields_dict.history.$wrapper.get(0);
	const add = (parent, tag, value) => {
		const element = document.createElement(tag);
		element.textContent = value;
		parent.append(element);
		return element;
	};
	add(root, "p", __(status));
	if (frm.doc.customer_portal_url) {
		const url = new URL(frm.doc.customer_portal_url);
		if (url.protocol === "https:" && !url.username && !url.password) {
			const link = add(root, "a", __("Open Customer Portal"));
			link.href = url.href;
			link.target = "_blank";
			link.rel = "noopener noreferrer";
		}
	}
	if (frm.doc.portal_submission_rules) add(root, "p", frm.doc.portal_submission_rules);
	const history = add(root, "ol", "");
	for (const event of events) {
		const summary = [__(event.event), event.receipt, event.recorded_by,
			frappe.datetime.str_to_user(event.recorded_at)].join(" / ");
		const row = add(history, "li", summary);
		if (event.notes) add(row, "p", event.notes);
	}
	dialog.$wrapper.one("hidden.bs.modal", () => dialog.$wrapper.remove());
	dialog.show();
}
