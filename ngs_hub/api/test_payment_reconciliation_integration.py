"""Synthetic, rolled-back reconciliation acceptance on muted local v16."""

import csv
import io
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from sys import modules
from threading import Barrier
from types import ModuleType
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.utils import add_days, today

from ngs_hub.api import payment_reconciliation as ledger

MAPPING = {
	"posting_date": "Posting Date", "amount": "Amount", "bank_transaction_id": "Reference",
	"payer": "Payer", "memo": "Memo",
}


def _rejected(error, fn, *args, **kwargs):
	messages = len(frappe.message_log)
	try:
		fn(*args, **kwargs)
	except error:
		del frappe.message_log[messages:]
		return
	raise AssertionError(f"{fn.__name__} should have failed with {error.__name__}")


def _csv(*rows):
	buffer = io.StringIO(newline="")
	writer = csv.writer(buffer)
	writer.writerow(MAPPING.values())
	writer.writerows((date, amount, reference, "Synthetic Payer", memo) for date, amount, reference, memo in rows)
	return buffer.getvalue()


def _docs(key):
	customer, other, order, project = [prefix + key for prefix in ("CUST-PAY-", "CUST-OTHER-", "ORD-PAY-", "PRJ-PAY-")]
	for name in (customer, other):
		frappe.get_doc({"doctype": "NGS Customer", "name": name}).db_insert()
	frappe.get_doc({"doctype": "NGS Order", "name": order, "customer": customer, "po_number": "PO-" + key}).db_insert()
	frappe.get_doc({"doctype": "NGS Project", "name": project, "customer": customer, "intake_order": order}).db_insert()
	invoices = ["INV-PAY-" + str(i) + "-" + key for i in range(5)]
	for name, amount, owner, currency, status in zip(
		invoices, (60, 60, 45, 100, 100), (customer, customer, customer, other, customer),
		("USD", "USD", "USD", "USD", "CAD"), ("Issued", "Issued", "Issued", "Issued", "Issued"),
	):
		frappe.get_doc({
			"doctype": ledger.INVOICE, "name": name, "customer": owner, "order": order,
			"currency": currency, "status": status, "po_number": "PO-" + key, "total_amount": amount,
			"issue_date": today(),
		}).db_insert()
	return customer, other, project, invoices


def run_smoke_test():
	with patch.object(ledger, "_refunded_amount", return_value=Decimal("0.00")):
		return _run_smoke_test()


def _run_smoke_test():
	if frappe.local.site != "v16.localhost" or not frappe.conf.get("mute_emails"):
		raise RuntimeError("Requires muted local v16.localhost")
	actor = frappe.session.user
	key = uuid4().hex[:14]
	frappe.db.savepoint("payment_reconciliation_smoke")
	try:
		frappe.set_user("Administrator")
		customer, other, project, (invoice, second, third, wrong_customer, wrong_currency) = _docs(key)
		account = "mock-bank-" + key
		date = add_days(today(), -3)
		csv = _csv(
			(date, "100.00", "stable-id", f"Payment {invoice}."),
			(date, "60.00", "", "No match"),
			(date, "-7.00", "debit", "Not a customer credit"),
		)
		preview = ledger.preview_bank_csv(account, csv, MAPPING, "USD")
		payment, no_id, debit = [row["name"] for row in preview["rows"]]
		assert not frappe.db.exists(ledger.BANK_TRANSACTION, payment)
		_rejected(frappe.ValidationError, ledger.import_bank_csv, account, csv, MAPPING, "USD", expected_sha256="wrong")
		_rejected(frappe.ValidationError, ledger.preview_bank_csv, account, csv, {"amount": "Unknown"}, "USD")
		_rejected(frappe.ValidationError, ledger.preview_bank_csv, account, _csv((date, "0.001", "", "")), MAPPING, "USD")
		result = ledger.import_bank_csv(account, csv, MAPPING, "USD", expected_sha256=preview["file_sha256"])
		assert result["inserted_count"] == 3
		assert ledger.import_bank_csv(account, csv, MAPPING, "USD")["replayed"]
		_rejected(frappe.ValidationError, ledger.import_bank_csv, account, csv, MAPPING, "CAD")
		_rejected(frappe.ValidationError, ledger.import_bank_csv, account, _csv((date, "999", "stable-id", "")), MAPPING, "USD")
		_rejected(frappe.ValidationError, ledger.preview_bank_csv, account + "-second", csv, MAPPING, "USD")
		_rejected(frappe.ValidationError, ledger.import_bank_csv, account + "-second", csv, MAPPING, "USD")
		assert not frappe.db.exists(ledger.BANK_IMPORT, {"bank_account_key": account + "-second"})
		new_csv = _csv(
			(date, "100.00", "stable-id", f"New text {invoice}"),
			(date, "60.00", "", "Same value, different entry"),
			(date, "60.00", "", "Repeated copy from original statement"),
		)
		rows = ledger.preview_bank_csv(account, new_csv, MAPPING, "USD")["rows"]
		assert rows[0]["already_imported"] and rows[1]["possible_duplicate"] and rows[2]["possible_duplicate"]
		distinct, copied = rows[1]["name"], rows[2]["name"]
		assert ledger.import_bank_csv(account, new_csv, MAPPING, "USD")["possible_duplicate_count"] == 2
		assert ledger.payment_unallocated(distinct) == Decimal("0.00")
		_rejected(frappe.ValidationError, ledger.verify_bank_transaction, distinct, customer, "Verified", False)
		assert ledger.resolve_bank_duplicate(distinct, "Different transfer in synthetic statement")["duplicate_review_status"] == "Confirmed Distinct"
		assert ledger.resolve_bank_duplicate(copied, "Same transfer in synthetic statement", no_id)["duplicate_review_status"] == "Duplicate"
		assert ledger.resolve_bank_duplicate(copied, "Same transfer in synthetic statement", no_id)["replayed"]
		assert ledger.payment_unallocated(distinct) == Decimal("60.00")
		assert ledger.payment_unallocated(copied) == Decimal("0.00")
		assert ledger.suggest_payment_invoice(payment) is None
		assert ledger.payment_invoice_candidates(payment)["candidates"] == []
		_rejected(frappe.ValidationError, ledger.apply_payment, payment, invoice, "1", "unverified", "Not verified")
		_rejected(frappe.ValidationError, ledger.verify_bank_transaction, debit, customer, "Debit", False)
		_rejected(frappe.ValidationError, ledger.verify_bank_transaction, payment, other, "Scope check", True, scope_project=project)
		verified = ledger.verify_bank_transaction(
			payment, customer, "Verified ACH instructions", True, scope_po="PO-" + key, scope_project=project,
		)
		assert not verified["replayed"]
		assert ledger.suggest_payment_invoice(payment)["invoice"] == invoice
		assert ledger.suggest_payment_invoice(payment)["basis"] == "memo"
		_rejected(frappe.ValidationError, ledger.verify_bank_transaction, payment, other, "Cannot replace", False)
		ledger.verify_bank_transaction(no_id, customer, "Verified separately", False)
		assert ledger.suggest_payment_invoice(no_id) is None, "Two $60 balances are ambiguous"
		candidates = ledger.payment_invoice_candidates(no_id)
		assert candidates["suggestion"] is None and not candidates["truncated"]
		assert {row["invoice"] for row in candidates["candidates"]} == {invoice, second}
		assert all(row["basis"] == "amount" and row["outstanding"] == "60.00" for row in candidates["candidates"])
		assert ledger.payment_unallocated(no_id) == Decimal("60.00")
		_rejected(frappe.ValidationError, ledger.apply_payment, payment, wrong_customer, "1", "wrong", "Wrong payer")
		_rejected(frappe.ValidationError, ledger.apply_payment, payment, wrong_currency, "1", "wrong", "Wrong currency")

		first = ledger.apply_payment(payment, invoice, "35", "receipt-1", "Partial payment")
		assert ledger.apply_payment(payment, invoice, "35.00", "receipt-1", "Partial payment")["replayed"]
		_rejected(frappe.ValidationError, ledger.apply_payment, payment, invoice, "36", "receipt-1", "Partial payment")
		_rejected(frappe.ValidationError, ledger.apply_payment, payment, invoice, "25.01", "limit", "Excess invoice")
		ledger.apply_payment(payment, second, "60", "receipt-2", "Split payment")
		_rejected(frappe.ValidationError, ledger.apply_payment, payment, third, "5.01", "limit", "Excess receipt")
		assert ledger.payment_unallocated(payment) == Decimal("5.00")
		assert ledger.payment_unallocated(payment, add_days(date, -1)) == Decimal("0.00")
		assert ledger.invoice_allocated(invoice, add_days(today(), -1)) == Decimal("0.00")
		assert ledger.invoice_allocated(invoice, today()) == Decimal("35.00")
		ledger.apply_payment(no_id, invoice, "25", "top-up", "Remainder from a different receipt")
		assert ledger.invoice_allocated(invoice) == Decimal("60.00")
		assert ledger.suggest_payment_invoice(no_id) is None
		original_posting_date = today()
		with patch.object(ledger, "today", return_value=add_days(original_posting_date, 1)):
			reversal = ledger.reverse_payment(first["name"], "reversal", "Booked against the wrong invoice")
			assert reversal["amount"] == "-35.00" and reversal["reverses"] == first["name"]
			assert ledger.reverse_payment(first["name"], "reversal", "Booked against the wrong invoice")["replayed"]
			_rejected(frappe.ValidationError, ledger.reverse_payment, first["name"], "again", "No double reversal")
			_rejected(frappe.ValidationError, ledger.reverse_payment, reversal["name"], "again", "No reversing a reversal")
		assert ledger.invoice_allocated(invoice, original_posting_date) == Decimal("60.00")
		assert ledger.invoice_allocated(invoice) == Decimal("25.00")
		assert ledger.payment_unallocated(payment) == Decimal("40.00")
		_rejected(frappe.ValidationError, ledger._write_movement, payment, invoice, Decimal("35.00"),
			"stale-auto-prepayment", "A worker selected this pair before the reversal", automatic=True)
		assert ledger.invoice_allocated(invoice) == Decimal("25.00")
		frappe.db.set_value(ledger.INVOICE, third, "status", "Void")
		_rejected(frappe.ValidationError, ledger.apply_payment, payment, third, "1", "void", "Cannot pay a void invoice")

		doc = frappe.get_doc(ledger.BANK_TRANSACTION, payment)
		doc.amount = "1"
		_rejected(frappe.PermissionError, doc.save, ignore_permissions=True)
		move = frappe.get_doc(ledger.PAYMENT_ALLOCATION, first["name"])
		move.amount = "1"
		_rejected(frappe.PermissionError, move.save, ignore_permissions=True)
		_rejected(frappe.PermissionError, frappe.delete_doc, ledger.BANK_IMPORT, result["name"], ignore_permissions=True)
		rollback_csv = _csv((date, "987", "", ""), (date, "988", "", ""))
		rollback_rows = ledger.preview_bank_csv(account, rollback_csv, MAPPING, "USD")["rows"]
		insert = ledger._new_record

		def fail_second(doctype, values):
			if values["name"] == max(row["name"] for row in rollback_rows):
				raise RuntimeError("Synthetic insert fault")
			return insert(doctype, values)

		with patch.object(ledger, "_new_record", side_effect=fail_second):
			_rejected(RuntimeError, ledger.import_bank_csv, account, rollback_csv, MAPPING, "USD")
		assert not any(frappe.db.exists(ledger.BANK_TRANSACTION, row["name"]) for row in rollback_rows)
		frappe.set_user("Guest")
		_rejected(frappe.PermissionError, ledger.preview_bank_csv, account, csv, MAPPING, "USD")
		_rejected(frappe.PermissionError, ledger.apply_payment, payment, invoice, 1, "guest", "Denied")
		return {"import_and_preview": True, "duplicate_review": True, "verified_scope": True, "split_and_reverse": True,
			"date_cutoff": True, "atomic_import": True, "immutable": True, "guest_blocked": True}
	finally:
		frappe.set_user(actor)
		frappe.db.rollback(save_point="payment_reconciliation_smoke")


def run_refund_adapter_test():
	"""Test the actual lazy import, amount and cutoff contract without writing refund records."""
	if frappe.local.site != "v16.localhost" or not frappe.conf.get("mute_emails"):
		raise RuntimeError("Requires muted local v16.localhost")
	actor = frappe.session.user
	key = uuid4().hex[:14]
	frappe.db.savepoint("payment_refund_adapter")
	try:
		frappe.set_user("Administrator")
		customer, _, _, invoices = _docs(key)
		account = "mock-refund-" + key
		date, refund_date = add_days(today(), -4), add_days(today(), -2)
		contents = _csv((date, "50.00", "receipt", ""), (date, "-10.00", "unlinked-debit", ""))
		payment = ledger.preview_bank_csv(account, contents, MAPPING, "USD")["rows"][0]["name"]
		ledger.import_bank_csv(account, contents, MAPPING, "USD")
		ledger.verify_bank_transaction(payment, customer, "Synthetic payer confirmed", True)
		calls = []
		adapter = ModuleType("ngs_hub.api.bank_refunds")

		def refunded_amount(name, cutoff=None, for_update=False):
			calls.append((name, cutoff, for_update))
			return Decimal("30.00") if cutoff is None or str(cutoff) >= refund_date else Decimal("0.00")

		adapter.refunded_amount = refunded_amount
		with patch.dict(modules, {adapter.__name__: adapter}):
			assert ledger.payment_unallocated(payment, cutoff=date) == Decimal("50.00")
			assert ledger.payment_unallocated(payment, cutoff=refund_date) == Decimal("20.00")
			_rejected(frappe.ValidationError, ledger.apply_payment, payment, invoices[0], "20.01", "limit", "Synthetic")
			ledger.apply_payment(payment, invoices[0], "20.00", "available", "Synthetic")
			assert ledger.payment_unallocated(payment) == Decimal("0.00")
		assert (payment, None, True) in calls
		return {"lazy_refund_lookup": True, "inclusive_refund_date": True, "verified_refund_caps_allocation": True}
	finally:
		frappe.set_user(actor)
		frappe.db.rollback(save_point="payment_refund_adapter")


def run_local_concurrency():
	# Refund linking has its own integration scenarios and may have an independent schema rollout.
	with patch.object(ledger, "_refunded_amount", return_value=Decimal("0.00")):
		return _run_local_concurrency()


def _run_local_concurrency():
	"""Commit and clean up uniquely named synthetic fixtures for separate connections."""
	if frappe.local.site != "v16.localhost" or not frappe.conf.get("mute_emails"):
		raise RuntimeError("Requires muted local v16.localhost")
	key = uuid4().hex[:14]
	account = "mock-race-" + key
	site, sites_path, actor = frappe.local.site, frappe.local.sites_path, frappe.session.user
	frappe.set_user("Administrator")

	def race(fn, calls):
		barrier = Barrier(len(calls))

		def attempt(args):
			frappe.init(site=site, sites_path=sites_path)
			frappe.connect()
			try:
				assert frappe.local.site == "v16.localhost" and frappe.conf.get("mute_emails")
				frappe.set_user("Administrator")
				barrier.wait(timeout=10)
				result = fn(*args)
				frappe.db.commit()
				return result
			except frappe.ValidationError as error:
				frappe.db.rollback()
				return str(error)
			finally:
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=len(calls)) as pool:
			futures = [pool.submit(attempt, call) for call in calls]
			return [future.result(timeout=25) for future in futures]

	try:
		customer, _, _, invoices = _docs(key)
		first, second, third, *_ = invoices
		date = add_days(today(), -2)
		csv_a = _csv((date, "60.00", "stable-a", ""), (date, "60.00", "stable-b", ""))
		csv_b = _csv((date, "60.00", "stable-a", ""), (date, "40.00", "stable-c", ""))
		a, b = [row["name"] for row in ledger.preview_bank_csv(account, csv_a, MAPPING, "USD")["rows"]]
		_, c = [row["name"] for row in ledger.preview_bank_csv(account, csv_b, MAPPING, "USD")["rows"]]
		frappe.db.commit()
		imports = race(ledger.import_bank_csv, [(account, csv_a, MAPPING, "USD"), (account, csv_b, MAPPING, "USD")])
		assert len(imports) == 2 and sum(row["inserted_count"] for row in imports) == 3, imports
		file_a = _csv((date, "19.00", "", "No ID, first statement"))
		file_b = _csv((date, "19.00", "", "No ID, second statement"))
		no_id_imports = race(ledger.import_bank_csv, [(account, file_a, MAPPING, "USD"), (account, file_b, MAPPING, "USD")])
		assert sorted(row["possible_duplicate_count"] for row in no_id_imports) == [0, 1], no_id_imports
		assert all(row["inserted_count"] == 1 for row in no_id_imports)
		same_file_imports = race(ledger.import_bank_csv, [(account, _csv((date, "99", "", "")), MAPPING, "USD")] * 2)
		assert {row["replayed"] for row in same_file_imports} == {False, True}, same_file_imports
		frappe.db.rollback()
		for name in (a, b, c):
			ledger.verify_bank_transaction(name, customer, "Synthetic verified funds", False)
		frappe.db.commit()
		unrelated_movements = race(ledger.apply_payment, [
			(b, second, "1", "unrelated-1", "Synthetic"), (c, third, "1", "unrelated-2", "Synthetic"),
		])
		assert all(isinstance(result, dict) for result in unrelated_movements), unrelated_movements
		crossed_movements = race(ledger.apply_payment, [
			(b, third, "1", "crossed-1", "Synthetic"), (c, second, "1", "crossed-2", "Synthetic"),
		])
		assert all(isinstance(result, dict) for result in crossed_movements), crossed_movements
		competing_invoices = race(ledger.apply_payment, [
			(a, second, "40", "receipt-race-1", "Synthetic"),
			(a, third, "40", "receipt-race-2", "Synthetic"),
		])
		assert sum(isinstance(result, dict) for result in competing_invoices) == 1, competing_invoices
		assert any("remaining funds" in result for result in competing_invoices if isinstance(result, str))
		competing_receipts = race(ledger.apply_payment, [
			(b, first, "35", "invoice-race-1", "Synthetic"), (c, first, "35", "invoice-race-2", "Synthetic"),
		])
		assert sum(isinstance(result, dict) for result in competing_receipts) == 1, competing_receipts
		assert any("outstanding balance" in result for result in competing_receipts if isinstance(result, str))
		winner = next(result for result in competing_receipts if isinstance(result, dict))
		replayed = race(ledger.reverse_payment, [(winner["name"], "reverse-concurrent", "Synthetic reversal")] * 2)
		assert {row["replayed"] for row in replayed} == {False, True}, replayed
		frappe.db.rollback()
		assert ledger.invoice_allocated(first) == Decimal("0.00")
		assert ledger.payment_unallocated(a) == Decimal("20.00")
		return {"cross_file_stable_id": True, "concurrent_no_id_review": True, "concurrent_same_file_replay": True,
			"unrelated_and_crossed_movements": True, "concurrent_receipt_limit": True,
			"concurrent_invoice_limit": True, "concurrent_reverse_replay": True}
	finally:
		frappe.db.rollback()
		payments = frappe.get_all(ledger.BANK_TRANSACTION, filters={"bank_account_key": account}, pluck="name")
		if payments:
			frappe.db.delete(ledger.PAYMENT_ALLOCATION, {"bank_transaction": ["in", payments]})
			frappe.db.delete(ledger.BANK_TRANSACTION, {"name": ["in", payments]})
		frappe.db.delete(ledger.BANK_IMPORT, {"bank_account_key": account})
		frappe.db.delete(ledger.INVOICE, {"name": ["in", ["INV-PAY-" + str(i) + "-" + key for i in range(5)]]})
		frappe.db.delete("NGS Project", {"name": "PRJ-PAY-" + key})
		frappe.db.delete("NGS Order", {"name": "ORD-PAY-" + key})
		frappe.db.delete("NGS Customer", {"name": ["in", ["CUST-PAY-" + key, "CUST-OTHER-" + key]]})
		frappe.db.commit()
		frappe.set_user(actor)
