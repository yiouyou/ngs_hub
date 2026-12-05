(() => {
	const types = {
		"NGS DNAseq Library Construction": "dna",
		"NGS RNAseq Library Construction": "rna",
		"NGS SingleCell Library Construction": "singlecell",
		"NGS Meta Library Construction": "meta",
	};
	for (const [doctype, libraryType] of Object.entries(types)) {
		frappe.ui.form.on(doctype, {
			refresh(frm) {
				const roles = frappe.user_roles || [];
				if (!roles.some(role => ["NGS Internal Staff", "System Manager"].includes(role))) return;
				if (frm.doc.docstatus !== 1 || frm.doc.customer_qc_released_at || !["PASS", "FAIL"].includes(frm.doc.qc_status)) return;
				frm.add_custom_button(__("Publish QC to Customer"), async () => {
					if (frm.is_dirty() || frm.__ngs_qc_busy) return;
					frm.__ngs_qc_busy = true;
					try {
						await frappe.call({
							method: "ngs_hub.api.project_qc.publish_library_qc", type: "POST", freeze: true,
							args: { library_type: libraryType, library_name: frm.doc.name },
						});
						await frm.reload_doc();
					} finally {
						frm.__ngs_qc_busy = false;
					}
				}, __("Actions"));
			},
		});
	}
})();
