const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {webcrypto} = require("node:crypto");
const test = require("node:test");

function element() {
	return {
		files: [], events: {}, properties: {}, children: [], textContent: "",
		addEventListener(name, handler) { this.events[name] = handler; },
		append(...children) { this.children.push(...children); },
		createTHead() { const head = element(); this.append(head); return head; },
		createTBody() { const body = element(); this.append(body); return body; },
		insertRow() { const row = element(); this.append(row); return row; },
		insertCell() { const cell = element(); this.append(cell); return cell; },
		attr() { return this; },
		setAttribute(name, value) { this.properties[name] = value; },
		text(value) { this.textContent = value; return this; },
		prop(name, ...values) {
			if (values.length) this.properties[name] = values[0];
			return this.properties[name];
		},
		one(_name, handler) { this.onHidden = handler; },
		remove() {},
	};
}

function setup(script, responders = {}, {roles = ["NGS Internal Staff"], canRead = false} = {}) {
	const dialogs = [], calls = [], routes = [], forms = {}, alerts = [];
	const listview_settings = {};
	class Dialog {
		constructor(opts) {
			this.opts = opts;
			this.fields_dict = Object.fromEntries(opts.fields.map((df) => [df.fieldname, {df, $wrapper: element()}]));
			this.values = Object.fromEntries(opts.fields.map((df) => [df.fieldname, df.default]));
			this.$wrapper = element();
			this.primary = element();
			this.secondary = element();
			dialogs.push(this);
		}
		get_value(name) { return this.values[name]; }
		set_df_property(name, property, value) { this.fields_dict[name].df[property] = value; }
		get_primary_btn() { return this.primary; }
		get_secondary_btn() { return this.secondary; }
		set_secondary_action(handler) { this.opts.secondary_action = handler; }
		set_secondary_action_label(label) { this.opts.secondary_action_label = label; }
		show() { this.visible = true; }
		hide() { this.visible = false; this.$wrapper.onHidden?.(); }
		submit(values) { return this.opts.primary_action({...this.values, ...values}); }
	}
	const frappe = {
		session: {user: "test-staff@example.test"}, user_roles: roles, listview_settings,
		model: {can_read: () => canRead}, ui: {Dialog, form: {on: (name, handlers) => { forms[name] = handlers; }}},
		show_alert: (alert) => alerts.push(alert), set_route: (...route) => routes.push(route),
		async call(request) {
			calls.push(structuredClone(request));
			const handler = responders[request.method.split(".").at(-1)];
			assert.ok(handler, `Unexpected RPC ${request.method}`);
			return {message: await handler(request.args)};
		},
	};
	const filename = path.join(__dirname, "../ngs_hub/ngs_hub/doctype", script);
	vm.runInNewContext(fs.readFileSync(filename, "utf8"), {
		frappe, document: {createElement: element}, crypto: webcrypto, TextDecoder, btoa, Error,
		__: (value, args = []) => value.replace(/\{(\d+)\}/g, (_match, index) => args[index]),
	}, {filename});
	return {dialogs, calls, routes, forms, listview_settings, alerts};
}

function form(doc) {
	return {
		doc, buttons: {}, reloads: 0, is_new: () => false,
		add_custom_button(label, action) { this.buttons[label] = action; },
		reload_doc() { this.reloads += 1; },
	};
}

const imports = "ngs_bank_import/ngs_bank_import_list.js";
const bank = "ngs_bank_transaction/ngs_bank_transaction.js";
const allocations = "ngs_payment_allocation/ngs_payment_allocation.js";
const hash = "f".repeat(64);
const bankRow = {
	name: "BNK-1", amount: 90, currency: "USD", bank_account_key: "chase",
	posting_date: "2026-12-01", duplicate_review_status: "Not Flagged",
};
const allocation = {name: "PAY-1", amount: 44, currency: "USD", invoice: "INV-1", movement_type: "Apply"};

function importList(ctx) {
	const list = {page: {add_inner_button: (_label, handler) => { list.open = handler; }}, refresh() {}};
	ctx.listview_settings["NGS Bank Import"].onload(list);
	return list;
}

test("import previews counts and retries the same file and server hash on failure", async () => {
	let fail = true;
	const ctx = setup(imports, {
		preview_bank_csv: () => ({file_sha256: hash, rows: [{}, {already_imported: true}, {possible_duplicate: true}]}),
		import_bank_csv: () => {
			if (fail) throw new Error("Server rejected the import");
			return {name: "IMP-1", inserted_count: 2, skipped_count: 1, possible_duplicate_count: 1};
		},
	});
	importList(ctx).open();
	const csv = "posting_date,amount\n2026-12-01,10\n";
	const edit = ctx.dialogs[0];
	await edit.submit({csv_text: csv, date_format: "ISO", bank_account_key: "chase", default_currency: "USD"});
	const preview = ctx.dialogs[1];
	assert.deepEqual(Object.values(preview.values).slice(0, 5), ["3", "2", "1", "1", hash]);
	assert.equal(ctx.calls.length, 1);
	await preview.submit();
	assert.equal(preview.visible, true);
	assert.equal(preview.primary.prop("disabled"), false);
	assert.equal(preview.fields_dict.feedback.$wrapper.textContent, "Server rejected the import");
	fail = false;
	await preview.submit();
	assert.deepEqual(ctx.calls[1].args, {...ctx.calls[0].args, expected_sha256: hash});
	assert.deepEqual(ctx.calls[2].args, ctx.calls[1].args);
	assert.deepEqual(ctx.routes[0], ["Form", "NGS Bank Import", "IMP-1"]);
});

test("local file preview keeps CRLF and BOM; invalid preview cannot import", async () => {
	const ctx = setup(imports, {preview_bank_csv: () => ({rows: [], file_sha256: "invalid"})});
	importList(ctx).open();
	const dialog = ctx.dialogs[0];
	const input = dialog.fields_dict.local_file.$wrapper.children[1];
	const csv = "\ufeffPosting Date,Amount\r\n12/01/2026,10\r\n";
	const bytes = new TextEncoder().encode(csv);
	input.files.push({name: "bank.txt", size: bytes.byteLength, arrayBuffer: async () => bytes.buffer});
	input.events.change();
	await dialog.submit({bank_account_key: "chase", date_format: "MDY", posting_date: "Posting Date",
		amount: "Amount", default_currency: "USD"});
	assert.equal(ctx.calls[0].args.csv_text, csv);
	assert.equal(ctx.dialogs.length, 1);
	assert.match(dialog.fields_dict.feedback.$wrapper.textContent, /Import is unavailable/);
});

test("Chase PDF preview displays rows as text and confirms the same PDF and review hashes", async () => {
	const reviewHash = "e".repeat(64);
	const desc = "<b>Synthetic receipt</b>";
	const ctx = setup(imports, {
		preview_bank_pdf: () => ({file_sha256: hash, statement: {review_sha256: reviewHash, start: "2026-01-01",
			end: "2026-01-31", beginning_balance: "0.00", ending_balance: "25.00"},
			rows: [{posting_date: "2026-01-31", amount: "25.00", memo: desc, possible_duplicate: true}]}),
		import_bank_pdf: () => ({name: "PDF-1", inserted_count: 1, skipped_count: 0, possible_duplicate_count: 1}),
	});
	importList(ctx).open();
	const dialog = ctx.dialogs[0];
	const fileField = dialog.fields_dict.local_file.$wrapper;
	const input = fileField.children[1];
	const bytes = new TextEncoder().encode("%PDF-synthetic");
	const file = {name: "bank.PDF", size: bytes.byteLength, arrayBuffer: async () => bytes.buffer};
	input.files.push(file);
	input.events.change();
	assert.equal(dialog.fields_dict.date_format.df.hidden, true);
	await dialog.submit({bank_account_key: "chase"});
	assert.deepEqual(ctx.calls[0].args, {bank_account_key: "chase", pdf_base64: Buffer.from(bytes).toString("base64")});
	const preview = ctx.dialogs[1];
	const table = preview.fields_dict.transaction_preview.$wrapper.children[0].children[0];
	assert.deepEqual(table.children[1].children[0].children.map((cell) => cell.textContent),
		["2026-01-31", "25.00", desc, "Review"]);
	preview.opts.secondary_action();
	const reopened = ctx.dialogs[2];
	assert.equal(reopened.fields_dict.date_format.df.hidden, true);
	await reopened.submit();
	await ctx.dialogs[3].submit();
	assert.deepEqual(ctx.calls[2].args, {...ctx.calls[0].args, expected_sha256: hash, expected_review_sha256: reviewHash});
	assert.deepEqual(ctx.routes[0], ["Form", "NGS Bank Import", "PDF-1"]);
});

test("non-finance users are not shown controls", async () => {
	assert.equal(importList(setup(imports, {}, {roles: ["NGS External Customer"]})).open, undefined);
	const ctx = setup(bank, {}, {roles: []});
	const frm = form(bankRow);
	ctx.forms["NGS Bank Transaction"].refresh(frm);
	assert.deepEqual(frm.buttons, {});
	const alloc = setup(allocations, {}, {roles: []});
	await alloc.forms["NGS Payment Allocation"].refresh(form(allocation));
	assert.equal(alloc.calls.length, 0);
});

test("pending duplicates must be reviewed; receipt verification requires staff-selected scope", async () => {
	const ctx = setup(bank, {resolve_bank_duplicate: () => ({name: "BNK-1"}),
		verify_bank_transaction: () => ({name: "BNK-1"})});
	const handler = ctx.forms["NGS Bank Transaction"].refresh;
	const pending = form({...bankRow, possible_duplicate: 1, duplicate_review_status: "Pending Review"});
	handler(pending);
	assert.deepEqual(Object.keys(pending.buttons), ["Review Duplicate"]);
	pending.buttons["Review Duplicate"]();
	await ctx.dialogs[0].submit({decision: "Duplicate", reason: "matched"});
	assert.equal(ctx.calls.length, 0);
	await ctx.dialogs[0].submit({decision: "Duplicate", duplicate_of: "BNK-0", reason: " matched "});
	assert.deepEqual(ctx.calls[0].args, {name: "BNK-1", duplicate_of: "BNK-0", reason: "matched"});
	const accepted = form(bankRow);
	handler(accepted);
	accepted.buttons["Verify Receipt"]();
	await ctx.dialogs[1].submit({customer: "CUST-1", prepayment: "Prepayment", scope_po: "PO-1",
		scope_project: "PRJ-1", scope_invoice: "INV-1", reason: "verified"});
	assert.deepEqual(ctx.calls[1].args, {name: "BNK-1", customer: "CUST-1", is_prepayment: 1, scope_po: "PO-1",
		scope_project: "PRJ-1", scope_invoice: "INV-1", reason: "verified"});
	assert.equal(accepted.reloads, 1);
});

test("suggestion never assigns invoice; apply is guarded and failed requests retain their key", async () => {
	let fail;
	let attempts = 0;
	const ctx = setup(bank, {
		payment_invoice_candidates: () => ({suggestion: {invoice: "INV-1", basis: "memo", outstanding: "90.00"}}),
		apply_payment: () => ++attempts === 1 ? new Promise((_resolve, reject) => { fail = reject; }) : {name: "PAY-1"},
	});
	const frm = form({...bankRow, verified_customer: "CUST-1"});
	ctx.forms["NGS Bank Transaction"].refresh(frm);
	frm.buttons["Apply Payment"]();
	const dialog = ctx.dialogs[0];
	await new Promise(setImmediate);
	assert.match(dialog.fields_dict.suggestion.$wrapper.textContent, /INV-1/);
	assert.equal(dialog.get_value("invoice"), undefined);
	await dialog.submit({invoice: "INV-1", amount: "44.2", reason: "verified"});
	assert.equal(ctx.calls.length, 1);
	const values = {invoice: "INV-1", amount: "044.2", reason: "verified", confirmed: 1};
	const pending = dialog.submit(values);
	await dialog.submit(values);
	assert.equal(attempts, 1);
	assert.equal(dialog.primary.prop("disabled"), true);
	fail(new Error("No response"));
	await pending;
	assert.equal(dialog.primary.prop("disabled"), false);
	await dialog.submit({...values, amount: "44.20"});
	assert.equal(ctx.calls[1].args.amount, "44.20");
	assert.equal(ctx.calls[2].args.request_key, ctx.calls[1].args.request_key);
	assert.deepEqual(ctx.routes[0], ["Form", "NGS Payment Allocation", "PAY-1"]);
});

test("ambiguous matches show all candidates without selecting or posting an invoice", async () => {
	const ctx = setup(bank, {payment_invoice_candidates: () => ({suggestion: null, candidates: [
		{invoice: "INV-A", basis: "amount", outstanding: "90.00"},
		{invoice: "INV-B", basis: "amount", outstanding: "90.00"},
	]})});
	const frm = form({...bankRow, verified_customer: "CUST-1"});
	ctx.forms["NGS Bank Transaction"].refresh(frm);
	frm.buttons["Apply Payment"]();
	await new Promise(setImmediate);
	const dialog = ctx.dialogs[0];
	assert.match(dialog.fields_dict.suggestion.$wrapper.textContent, /INV-A.*INV-B/);
	assert.equal(dialog.get_value("invoice"), undefined);
	assert.equal(ctx.calls.length, 1);
});

test("refund is separate and available only on eligible negative bank rows", async () => {
	const ctx = setup(bank, {confirm_bank_refund: () => ({name: "BRF-1"})}, {canRead: true});
	const frm = form({...bankRow, amount: -90});
	ctx.forms["NGS Bank Transaction"].refresh(frm);
	assert.deepEqual(Object.keys(frm.buttons), ["Link Bank Refund"]);
	frm.buttons["Link Bank Refund"]();
	await ctx.dialogs[0].submit({receipt: "BNK-0", reason: "customer refund"});
	assert.deepEqual(ctx.calls[0].args, {debit: "BNK-1", receipt: "BNK-0", reason: "customer refund"});
	assert.match(ctx.calls[0].method, /bank_refunds/);
});

test("one explicit reversal is allowed only on active original allocations", async () => {
	let reversed = false;
	const ctx = setup(allocations, {
		get_list: () => reversed ? [{name: "REV-1"}] : [],
		reverse_payment: () => { reversed = true; return {name: "REV-1"}; },
	});
	const handler = ctx.forms["NGS Payment Allocation"].refresh;
	const frm = form(allocation);
	await handler(frm);
	frm.buttons["Reverse Payment"]();
	await ctx.dialogs[0].submit({reason: "mistaken allocation"});
	assert.equal(ctx.calls.length, 1);
	await ctx.dialogs[0].submit({confirmed: 1, reason: "mistaken allocation"});
	assert.deepEqual(ctx.calls[1].args,
		{allocation: "PAY-1", request_key: "desk-reverse:PAY-1", reason: "mistaken allocation"});
	assert.deepEqual(ctx.routes[0], ["Form", "NGS Payment Allocation", "REV-1"]);
	const current = form(allocation);
	await handler(current);
	assert.deepEqual(current.buttons, {});
	const reverse = form({...allocation, movement_type: "Reverse"});
	await handler(reverse);
	assert.deepEqual(reverse.buttons, {});
});
