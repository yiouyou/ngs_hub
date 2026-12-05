frappe.ui.form.on("NGS Purchase Authorization", {
	refresh(frm) {
		if (frm.is_new() || frm.is_dirty() || !frm.doc.source_file) return;
		frm.add_custom_button(__("Download PO Original"), () => {
			const query = new URLSearchParams({ authorization: frm.doc.name });
			window.location.assign("/api/method/ngs_hub.api.purchase_authorization.download_po_original?" + query);
		});
	},
});
