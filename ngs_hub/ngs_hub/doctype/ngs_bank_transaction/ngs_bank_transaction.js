(() => {
	const doctype = "NGS Bank Transaction";
	const api = "ngs_hub.api.payment_reconciliation";
	const financeRoles = ["NGS Internal Staff", "System Manager"];
	const reason = {fieldtype: "Small Text", fieldname: "reason", label: __("Reason"), reqd: 1};
	const ask = {fieldtype: "Check", fieldname: "confirmed", label: __("I verified this allocation"), default: 0};

	frappe.ui.form.on(doctype, {
		refresh(frm) {
			if (frm.is_new() || !(frappe.session.user === "Administrator"
				|| frappe.user_roles.some((role) => financeRoles.includes(role)))) return;

			const bank = frm.doc;
			const add = (label, action) => frm.add_custom_button(__(label), action, __("Reconciliation"));
			if (bank.duplicate_review_status === "Pending Review") {
				add("Review Duplicate", () => reviewDuplicate(frm));
				return;
			}
			if (bank.duplicate_review_status === "Duplicate") return;

			const amount = Number(bank.amount);
			const accepted = Number(bank.possible_duplicate) !== 1 || bank.duplicate_review_status === "Confirmed Distinct";
			if (amount > 0 && accepted) {
				if (bank.verified_customer) add("Apply Payment", () => applyPayment(frm));
				else add("Verify Receipt", () => verifyReceipt(frm));
			} else if (amount < 0 && accepted && frappe.model.can_read("NGS Bank Refund")) {
				add("Link Bank Refund", () => linkRefund(frm));
			}
		},
	});

	const call = async (method, args, namespace = api) =>
		(await frappe.call({method: `${namespace}.${method}`, args, type: "POST"})).message;

	function actionDialog(title, fields, actionLabel, submit) {
		let busy = false;
		const dialog = new frappe.ui.Dialog({
			title: __(title),
			fields: [...fields, {fieldtype: "HTML", fieldname: "feedback"}],
			static: true,
			primary_action_label: __(actionLabel),
			secondary_action_label: __("Cancel"),
			secondary_action() {
				if (!busy) dialog.hide();
			},
			async primary_action(values) {
				if (busy) return;
				busy = true;
				const primary = dialog.get_primary_btn();
				const secondary = dialog.get_secondary_btn();
				const feedback = dialog.fields_dict.feedback.$wrapper;
				primary.prop("disabled", true);
				secondary.prop("disabled", true);
				feedback.text(__("Working..."));
				try {
					const enteredReason = values.reason?.trim();
					if (!enteredReason) throw new Error(__("Enter a reason."));
					await submit({...values, reason: enteredReason}, dialog);
				} catch (error) {
					feedback.text(error instanceof Error ? error.message : __("Request failed. Review the error and try again."));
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
		return dialog;
	}

	function link(fieldname, label, options, reqd = 0, get_query) {
		return {fieldtype: "Link", fieldname, label: __(label), options, reqd, get_query};
	}

	function readOnly(fieldname, label, value) {
		return {fieldtype: "Data", fieldname, label: __(label), default: value, read_only: 1};
	}

	function confirmResponse(result) {
		if (!result?.name) throw new Error(__("No confirmation was returned. Retry with the same values."));
		return result.name;
	}

	function reviewDuplicate(frm) {
		const bank = frm.doc;
		const fields = [
			{fieldtype: "Select", fieldname: "decision", label: __("Decision"), options: "\nDistinct\nDuplicate",
				reqd: 1},
			{...link("duplicate_of", "Original Bank Transaction", doctype, 0, () => ({filters: {
				name: ["!=", bank.name], bank_account_key: bank.bank_account_key, amount: bank.amount,
				posting_date: bank.posting_date, currency: bank.currency,
				duplicate_review_status: ["in", ["Not Flagged", "Confirmed Distinct"]],
			}})), depends_on: "eval:doc.decision === 'Duplicate'", mandatory_depends_on: "eval:doc.decision === 'Duplicate'"},
			{...reason},
		];
		actionDialog("Review Bank Duplicate", fields, "Confirm Decision", async (values, dialog) => {
			const duplicate = values.decision === "Duplicate";
			if (duplicate && !values.duplicate_of) throw new Error(__("Select the original bank transaction."));
			confirmResponse(await call("resolve_bank_duplicate", {
				name: bank.name, reason: values.reason, duplicate_of: duplicate ? values.duplicate_of : undefined,
			}));
			dialog.hide();
			frm.reload_doc();
		});
	}

	function invoiceFilters(bank, customer, po, invoice) {
		return {
			customer, currency: bank.currency, status: "Issued",
			...(po ? {po_number: po} : {}),
			...(invoice ? {name: invoice} : {}),
		};
	}

	function verifyReceipt(frm) {
		const bank = frm.doc;
		let dialog;
		dialog = actionDialog("Verify Bank Receipt", [
			readOnly("payer", "Payer From Bank", bank.payer),
			link("customer", "Verified Customer", "NGS Customer", 1),
			{fieldtype: "Select", fieldname: "prepayment", label: __("Receipt Type"), options: "\nPayment\nPrepayment", reqd: 1},
			{fieldtype: "Data", fieldname: "scope_po", label: __("Scope: PO Number")},
			link("scope_project", "Scope: Project", "NGS Project", 0, () => ({filters: {
				customer: dialog.get_value("customer") || "", intake_order: ["is", "set"],
			}})),
			link("scope_invoice", "Scope: Invoice", "NGS Invoice", 0, () => ({filters: invoiceFilters(
				bank, dialog.get_value("customer") || "", dialog.get_value("scope_po")
			)})),
			{...reason},
		], "Confirm Verification", async (values, activeDialog) => {
			confirmResponse(await call("verify_bank_transaction", {
				name: bank.name, customer: values.customer, is_prepayment: Number(values.prepayment === "Prepayment"),
				scope_po: values.scope_po, scope_project: values.scope_project, scope_invoice: values.scope_invoice,
				reason: values.reason,
			}));
			activeDialog.hide();
			frm.reload_doc();
		});
	}

	function applyPayment(frm) {
		const bank = frm.doc;
		const requestKeys = new Map();
		const dialog = actionDialog("Apply Verified Payment", [
			readOnly("verified_customer", "Verified Customer", bank.verified_customer),
			readOnly("bank_amount", "Bank Receipt", `${bank.amount} ${bank.currency}`),
			{fieldtype: "HTML", fieldname: "suggestion"},
			link("invoice", "Invoice to Apply", "NGS Invoice", 1, () => ({filters: invoiceFilters(
				bank, bank.verified_customer, bank.scope_po, bank.scope_invoice
			)})),
			{fieldtype: "Data", fieldname: "amount", label: __("Amount to Apply ({0})", [bank.currency]), reqd: 1},
			{...reason},
			{...ask},
		], "Apply Payment", async (values, activeDialog) => {
			if (Number(values.confirmed) !== 1) throw new Error(__("Confirm the invoice and amount before applying."));
			const amount = String(values.amount).trim();
			if (!/^\d+(\.\d{1,2})?$/.test(amount) || !/[1-9]/.test(amount)) {
				throw new Error(__("Enter a positive amount with at most two decimal places."));
			}
			const [whole, cents = ""] = amount.split(".");
			const dollars = whole.replace(/^0+(?=\d)/, "");
			if (dollars.length > 10) throw new Error(__("The amount exceeds the supported limit."));
			const normalizedAmount = `${dollars}.${cents.padEnd(2, "0")}`;
			const identity = JSON.stringify([values.invoice, normalizedAmount, values.reason]);
			if (!requestKeys.has(identity)) {
				requestKeys.set(identity, Array.from(crypto.getRandomValues(new Uint8Array(16)),
					(byte) => byte.toString(16).padStart(2, "0")).join(""));
			}
			const name = confirmResponse(await call("apply_payment", {
				name: bank.name, invoice: values.invoice, amount: normalizedAmount, reason: values.reason,
				request_key: requestKeys.get(identity),
			}));
			activeDialog.hide();
			frappe.set_route("Form", "NGS Payment Allocation", name);
		});
		const suggestion = dialog.fields_dict.suggestion.$wrapper.attr("role", "status");
		suggestion.text(__("Checking for an invoice suggestion..."));
		call("payment_invoice_candidates", {name: bank.name}).then((result) => {
			const candidate = result?.suggestion;
			if (!candidate?.invoice) {
				const choices = result?.candidates || [];
				if (!choices.length) {
					suggestion.text(__("No invoice candidate."));
					return;
				}
				const balances = choices.map(row => `${row.invoice} (${row.outstanding} ${bank.currency})`).join("; ");
				suggestion.text(result.truncated ? __("First {0} candidates: {1}", [choices.length, balances])
					: __("Candidates for review: {0}", [balances]));
				return;
			}
			const basis = candidate.basis === "memo" ? __("Bank memo") : __("Amount match");
			suggestion.text(__("Suggested: {0} | Outstanding: {1} {2} | Basis: {3}",
				[candidate.invoice, candidate.outstanding, bank.currency, basis]));
		}).catch(() => suggestion.text(__("Invoice suggestion is unavailable.")));
	}

	function linkRefund(frm) {
		const bank = frm.doc;
		actionDialog("Link Bank Refund", [
			readOnly("debit", "Bank Debit", `${bank.amount} ${bank.currency}`),
			link("receipt", "Original Verified Receipt", doctype, 1, () => ({filters: {
				bank_account_key: bank.bank_account_key, currency: bank.currency,
				verified_customer: ["is", "set"], amount: [">", 0], posting_date: ["<=", bank.posting_date],
			}})),
			{...reason},
		], "Confirm Refund Link", async (values, dialog) => {
			const name = confirmResponse(await call("confirm_bank_refund", {
				debit: bank.name, receipt: values.receipt, reason: values.reason,
			}, "ngs_hub.api.bank_refunds"));
			dialog.hide();
			frappe.set_route("Form", "NGS Bank Refund", name);
		});
	}
})();
