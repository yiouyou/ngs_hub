(() => {
	const api = "ngs_hub.api.payment_reconciliation";
	const columns = [
		["posting_date", "Posting Date Header", true],
		["amount", "Amount Header", true],
		["currency", "Currency Header"],
		["bank_transaction_id", "Bank Transaction ID Header"],
		["payer", "Payer Header"],
		["memo", "Memo Header"],
	];

	frappe.listview_settings["NGS Bank Import"] = {
		onload(listview) {
			if (frappe.session.user === "Administrator"
				|| frappe.user_roles.some((role) => ["NGS Internal Staff", "System Manager"].includes(role))) {
				listview.page.add_inner_button(__("Import Bank CSV"), () => openPreview(listview));
			}
		},
	};

	function actionDialog(options, run) {
		let busy = false;
		const dialog = new frappe.ui.Dialog({
			...options,
			static: true,
			animate: false,
			fields: [...options.fields, {fieldtype: "HTML", fieldname: "feedback"}],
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
					await run(values, dialog);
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
		return dialog;
	}

	function openPreview(listview, defaults = {}, selectedFile) {
		let localFile = selectedFile;
		const dialog = actionDialog({
			title: __("Preview Bank CSV"),
			size: "large",
			primary_action_label: __("Preview"),
			fields: [
				{fieldtype: "Data", fieldname: "bank_account_key", label: __("Bank Account Alias"), reqd: 1,
					default: defaults.bank_account_key},
				{fieldtype: "Select", fieldname: "date_format", label: __("Date Format"), reqd: 1,
					options: "ISO\nMDY\nDMY", default: defaults.date_format || "ISO"},
				{fieldtype: "HTML", fieldname: "local_file"},
				{fieldtype: "Small Text", fieldname: "csv_text", label: __("Or Paste CSV"), default: defaults.csv_text},
				{fieldtype: "Section Break", label: __("CSV Column Headers")},
				...columns.map(([key, label, required]) => ({
					fieldtype: "Data", fieldname: key, label: __(label), reqd: required ? 1 : 0,
					default: defaults[key] ?? (required ? key : ""),
				})),
				{fieldtype: "Link", fieldname: "default_currency", label: __("Default Currency"), options: "Currency",
					default: defaults.default_currency},
			],
		}, async (values, previewDialog) => {
			const file = localFile;
			if (Boolean(file) === Boolean(values.csv_text?.trim())) {
				throw new Error(__("Choose a local CSV file or paste CSV text, not both."));
			}
			if (Boolean(values.currency) === Boolean(values.default_currency)) {
				throw new Error(__("Enter either the currency column header or a default currency."));
			}
			if (file?.size > 2 * 1024 * 1024) {
				throw new Error(__("The CSV must be at most 2 MiB."));
			}
			const column_mapping = Object.fromEntries(columns
				.filter(([key]) => values[key]).map(([key]) => [key, values[key]]));
			const csv_text = file ? await readCsv(file) : values.csv_text;
			const args = Object.freeze({
				bank_account_key: values.bank_account_key,
				date_format: values.date_format,
				currency: values.default_currency || undefined,
				column_mapping: JSON.stringify(column_mapping),
				csv_text,
			});
			const {message} = await frappe.call({method: `${api}.preview_bank_csv`, args, type: "POST"});
			if (!Array.isArray(message?.rows) || !/^[a-f0-9]{64}$/.test(message?.file_sha256)) {
				throw new Error(__("No valid preview was returned. Import is unavailable."));
			}
			const back = () => openPreview(listview, values, file);
			previewDialog.hide();
			openConfirm(listview, args, message, back);
		});

		const fileField = dialog.fields_dict.local_file.$wrapper;
		const label = document.createElement("label");
		label.className = "control-label";
		label.textContent = __("Local CSV File");
		const input = document.createElement("input");
		input.type = "file";
		input.accept = ".csv,text/csv";
		input.className = "form-control";
		input.setAttribute("aria-label", __("Local CSV File"));
		const retainedName = document.createElement("p");
		const clear = document.createElement("button");
		clear.type = "button";
		clear.className = "btn btn-default btn-xs";
		clear.textContent = __("Clear File");
		function showFile() {
			retainedName.textContent = localFile?.name || "";
			clear.hidden = !localFile;
		}
		input.addEventListener("change", () => {
			localFile = input.files[0];
			showFile();
		});
		clear.addEventListener("click", () => {
			input.value = "";
			localFile = undefined;
			showFile();
		});
		fileField.append(label, input, retainedName, clear);
		showFile();
		dialog.show();
	}

	async function readCsv(file) {
		try {
			return new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(await file.arrayBuffer());
		} catch {
			throw new Error(__("The local file could not be read as UTF-8."));
		}
	}

	function openConfirm(listview, args, preview, back) {
		const total = preview.rows.length;
		const skipped = preview.rows.filter((row) => row.already_imported).length;
		const flagged = preview.rows.filter((row) => !row.already_imported && row.possible_duplicate).length;
		const stats = [
			[__("CSV Rows"), total],
			[__("New Transactions"), total - skipped],
			[__("Known Duplicates Skipped"), skipped],
			[__("New Transactions Flagged for Review"), flagged],
			[__("File SHA-256"), preview.file_sha256],
		];
		const dialog = actionDialog({
			title: __("Confirm Bank CSV Import"),
			primary_action_label: __("Confirm Import"),
			fields: stats.map(([label, value], index) => ({
				fieldtype: "Data", fieldname: `preview_${index}`, label, default: String(value), read_only: 1,
			})),
		}, async (_values, confirmDialog) => {
			const {message} = await frappe.call({
				method: `${api}.import_bank_csv`, type: "POST",
				args: {...args, expected_sha256: preview.file_sha256},
			});
			if (!message?.name) throw new Error(__("No import confirmation was returned. You can retry this file."));
			confirmDialog.hide();
			frappe.show_alert({
				indicator: "green",
				message: message.replayed ? __("This file was already imported.") : __(
					"Imported {0}; skipped {1}; flagged {2} for review.",
					[Number(message.inserted_count), Number(message.skipped_count), Number(message.possible_duplicate_count)]
				),
			});
			listview.refresh();
			frappe.set_route("Form", "NGS Bank Import", message.name);
		});
		dialog.set_secondary_action_label(__("Back"));
		dialog.set_secondary_action(() => {
			if (dialog.get_secondary_btn().prop("disabled")) return;
			dialog.hide();
			back();
		});
		dialog.show();
	}
})();
