// Copyright (c) 2025, sz and contributors
// For license information, please see license.txt

// frappe.ui.form.on("NGS Project", {
// 	refresh(frm) {

// 	},
// });
frappe.ui.form.on('NGS Project', {
  refresh(frm) {
    if (frm.doc.intake_released_at && !frm.doc.work_started_at && frm.doc.docstatus !== 2
      && (frappe.session.user === 'Administrator'
        || frappe.user_roles.some(role => ['NGS Internal Staff', 'System Manager'].includes(role)))) {
      frm.add_custom_button(__('Record Work Started'), () => {
        frappe.confirm(__('Confirm that lab work has started for this project.'), async () => {
          await frappe.call({
            method: 'ngs_hub.ngs_hub.doctype.ngs_project.ngs_project.record_work_started',
            type: 'POST', args: { project_name: frm.doc.name }, freeze: true,
          });
          await frm.reload_doc();
        });
      });
    }
    frm.add_custom_button(__('→ Customer'), () => {
      if (frm.doc.customer) {
        frappe.set_route('Form', 'NGS Customer', frm.doc.customer);
      } else {
        frappe.msgprint(__('No associated Customer found.'));
      }
    });
    frm.add_custom_button(__('+ Sample Transfer'), () => {
      frappe.new_doc('NGS Sample Transfer', {}, (doc) => {
        doc.customer = frm.doc.customer
        doc.class_type = frm.doc.class_type;
        doc.project = frm.doc.project_id;
        doc.save();
      });
    });
  }
});
