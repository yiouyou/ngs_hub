"""Read-only source switch, verified against an isolated Frappe ledger."""

import csv
import io
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from hashlib import sha256
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.utils import add_days, getdate, today

from ngs_hub.api import bank_daily_simulation as daily
from ngs_hub.api import bank_refunds
from ngs_hub.api import payment_reconciliation as ledger
from ngs_hub.api.test_payment_reconciliation_integration import MAPPING, _csv, _docs, _rejected
from ngs_hub.ngs_hub.report.ngs_finance_activity.ngs_finance_activity import execute as finance_report


def _daily_csv(*rows):
	buffer = io.StringIO(newline="")
	writer = csv.writer(buffer)
	writer.writerow(daily.DAILY_COLUMNS.values())
	writer.writerows((getdate(day).strftime("%m/%d/%Y"), amount, "usd", reference,
		"Synthetic Counterparty", memo) for day, amount, reference, memo in rows)
	return buffer.getvalue()


def _identity_snapshot(name):
	fields = ["memo", "payer", "bank_import", "verified_customer", "verified_at", "is_prepayment"]
	return frappe.db.get_value(ledger.BANK_TRANSACTION, name, fields, as_dict=True)


def _unassigned_inclusive_net(start, end):
	assert "System Manager" in frappe.get_roles()
	_, rows = finance_report({"from_date": start, "to_date": end, "period": "Year"})
	return sum((Decimal(str(row["bank_net"])) for row in rows), Decimal(0))


def _run_source_switch(key):
	account, other_account = "mock-daily-" + key, "mock-other-" + key
	day, refund_day = add_days(today(), -4), add_days(today(), -3)
	customer, _, _, (invoice, *_rest) = _docs(key)
	manual = _csv((day, "100.00", "ACH-01", f"Original memo {invoice}"),
		(refund_day, "-20.00", "REF-01", "Posted refund"),
		(day, "125.00", "", "Older credit has no bank ID"),
		(refund_day, "-7.00", "", "Older debit has no bank ID"))
	manual_preview = ledger.preview_bank_csv(account, manual, MAPPING, "USD")
	receipt, refund, sparse_receipt, sparse_debit = (row["name"] for row in manual_preview["rows"])
	first = ledger.import_bank_csv(account, manual, MAPPING, "USD", expected_sha256=manual_preview["file_sha256"])
	assert first["inserted_count"] == 4 and not first["possible_duplicate_count"]
	ledger.verify_bank_transaction(receipt, customer, "Synthetic verified remittance", True)
	ledger.verify_bank_transaction(sparse_receipt, customer, "Synthetic manual credit", True)
	allocation = ledger.apply_payment(receipt, invoice, "40", "mock-allocation", "Synthetic partial payment")
	refund_link = bank_refunds.confirm_bank_refund(refund, receipt, "Synthetic posted refund")
	assert refund_link["amount"] == "20.00"
	assert ledger.payment_unallocated(receipt) == Decimal("40.00")
	assert ledger.suggest_payment_invoice(receipt)["basis"] == "memo"
	before = {name: _identity_snapshot(name) for name in (receipt, refund, sparse_receipt, sparse_debit)}
	bank_before = _unassigned_inclusive_net(day, refund_day)

	contents = _daily_csv((refund_day, "-20", "REF-01", "Reworded refund"),
		(day, "+100", "ACH-01", "Reworded credit"), (day, "+125.0", "NOW-125", "New ID, same amount"),
		(refund_day, "-7", "NOW-7", "New ID, same debit"), (day, "+31", "NEW-31", "Distinct daily credit"))
	preview = daily.preview_simulated_daily(account, contents)
	rows = preview["rows"]
	assert [row["name"] for row in rows[:2]] == [refund, receipt]
	assert [row["already_imported"] for row in rows] == [True, True, False, False, False]
	assert [row["possible_duplicate"] for row in rows] == [False, False, True, True, False]
	shadow_receipt, shadow_debit, fresh = (row["name"] for row in rows[2:])
	_rejected(frappe.ValidationError, daily.import_simulated_daily, account, contents, "wrong-sha256")
	second = daily.import_simulated_daily(account, contents, preview["file_sha256"])
	assert second["name"] != first["name"] and (second["skipped_count"], second["inserted_count"],
		second["possible_duplicate_count"]) == (2, 3, 2)
	assert daily.import_simulated_daily(account, contents, preview["file_sha256"]) == {**second, "replayed": True}
	assert _unassigned_inclusive_net(day, refund_day) - bank_before == Decimal("31.00")
	assert {name: _identity_snapshot(name) for name in before} == before
	assert not frappe.db.get_value(ledger.BANK_TRANSACTION, fresh, "verified_customer")
	assert ledger.payment_unallocated(shadow_receipt) == Decimal("0.00")
	_rejected(frappe.ValidationError, ledger.verify_bank_transaction, shadow_receipt, customer, "No override", True)
	_rejected(frappe.ValidationError, ledger.apply_payment, shadow_receipt, invoice, "1", "shadow", "Unverified overlap")
	_rejected(frappe.ValidationError, bank_refunds.confirm_bank_refund, shadow_debit, receipt, "No second refund")
	assert ledger.resolve_bank_duplicate(shadow_receipt, "Same transfer verified against synthetic statement",
		sparse_receipt)["duplicate_review_status"] == "Duplicate"
	assert ledger.resolve_bank_duplicate(shadow_debit, "Same refund debit in both synthetic sources",
		sparse_debit)["duplicate_review_status"] == "Duplicate"

	back_to_manual = _csv((day, "31.00", "", "Manual copy without the daily ID"))
	back = ledger.preview_bank_csv(account, back_to_manual, MAPPING, "USD")["rows"][0]
	assert back["possible_duplicate"]
	assert ledger.import_bank_csv(account, back_to_manual, MAPPING, "USD")["possible_duplicate_count"] == 1
	assert ledger.payment_unallocated(back["name"]) == Decimal("0.00")
	assert _unassigned_inclusive_net(day, refund_day) - bank_before == Decimal("31.00")
	ledger.resolve_bank_duplicate(back["name"], "Same transfer with its daily reference", fresh)
	other_stable = _daily_csv((day, "31", "SEPARATE-31", "Another transfer with its own stable ID"))
	other_stable_preview = daily.preview_simulated_daily(account, other_stable)
	assert not other_stable_preview["rows"][0]["possible_duplicate"]
	assert daily.import_simulated_daily(account, other_stable, other_stable_preview["file_sha256"])["inserted_count"] == 1

	distinct = _daily_csv((day, "125", "DISTINCT-125", "Distinct after external evidence"))
	distinct_preview = daily.preview_simulated_daily(account, distinct)
	distinct_row, = distinct_preview["rows"]
	assert distinct_row["possible_duplicate"]
	daily.import_simulated_daily(account, distinct, distinct_preview["file_sha256"])
	ledger.resolve_bank_duplicate(distinct_row["name"], "Separate payment verified from offline evidence")
	assert ledger.payment_unallocated(distinct_row["name"]) == Decimal("125.00")
	assert not frappe.db.get_value(ledger.BANK_TRANSACTION, distinct_row["name"], "verified_customer")
	_rejected(frappe.ValidationError, ledger.apply_payment, distinct_row["name"], invoice, 1, "distinct", "Unverified")
	different_id = _daily_csv((day, "125", "UNRESOLVED-125", "A conflicting stable ID"))
	different_preview = daily.preview_simulated_daily(account, different_id)
	different_row, = different_preview["rows"]
	assert different_row["possible_duplicate"]
	daily.import_simulated_daily(account, different_id, different_preview["file_sha256"])
	with TestCase().assertRaisesRegex(frappe.ValidationError, "without conflicting bank IDs"):
		ledger.resolve_bank_duplicate(different_row["name"], "IDs must agree", distinct_row["name"])
	other = _daily_csv((day, "125", "NOW-125", "Same bank ID on a different account"))
	other_preview = daily.preview_simulated_daily(other_account, other)
	other_row = other_preview["rows"][0]
	assert other_row["name"] != shadow_receipt and not other_row["possible_duplicate"]
	assert daily.import_simulated_daily(other_account, other, other_preview["file_sha256"])["inserted_count"] == 1
	totals = {name: frappe.db.count(name) for name in (ledger.BANK_IMPORT, ledger.BANK_TRANSACTION)}
	missing_id = _daily_csv((day, "125", "", "Missing daily ID"))
	with TestCase().assertRaisesRegex(frappe.ValidationError, "without a stable bank reference"):
		daily.import_simulated_daily(account, missing_id, sha256(missing_id.encode()).hexdigest())
	for altered in (
			_daily_csv((day, "101", "ACH-01", "Conflicting amount"), (day, "19", "OTHER", "Must not import")),
			_daily_csv((refund_day, "100", "ACH-01", "Conflicting posting date")),
			_daily_csv((day, "-100", "ACH-01", "Conflicting direction")),
			_daily_csv((day, "100", "ACH-01", "Conflicting currency")).replace(",usd,", ",CAD,")):
		with TestCase().assertRaisesRegex(frappe.ValidationError, "already exists with a different date, amount or currency"):
			daily.import_simulated_daily(account, altered, sha256(altered.encode()).hexdigest())
	assert {name: frappe.db.count(name) for name in totals} == totals
	assert ledger.invoice_allocated(invoice) == Decimal("40.00")
	assert ledger.payment_unallocated(receipt) == Decimal("40.00")
	assert ledger.payment_unallocated(sparse_receipt) == Decimal("125.00")
	assert ledger.suggest_payment_invoice(receipt)["basis"] == "memo"
	assert frappe.db.get_value(ledger.PAYMENT_ALLOCATION, allocation["name"], "bank_transaction") == receipt
	assert frappe.db.get_value(bank_refunds.REFUND, refund_link["name"], "debit") == refund
	assert bank_refunds.refunded_amount(receipt) == Decimal("20.00")
	return {"stable_id_overlap_skipped": 2, "sparse_credit_and_debit_held": 2, "manual_without_id_held": True,
		"daily_without_id_denied": True, "daily_replay": True, "different_account_separate": True,
		"distinct_ids_not_merged": True, "resolved_sparse_excluded_from_candidate_matches": True,
		"pending_overlap_excluded_from_bank_net": True, "confirmed_distinct_still_requires_verification": True,
		"conflicted_file_left_no_rows": True, "allocation_unchanged": "40.00", "refund_unchanged": "20.00",
		"original_available_unchanged": "40.00"}


def run_local_daily_switch():
	daily._require_isolated()
	actor = frappe.session.user
	key = uuid4().hex[:12]
	try:
		frappe.set_user("Administrator")
		with patch.object(frappe.db, "commit", side_effect=AssertionError("Daily simulation must be rollback-only")):
			result = _run_source_switch(key)
	finally:
		frappe.db.rollback()
		frappe.set_user(actor)
	assert not frappe.db.exists(ledger.BANK_TRANSACTION, {"bank_account_key": "mock-daily-" + key})
	return {**result, "rollback_verified": True}


def run_local_source_switch_race():
	"""In isolated QA, race two sources against the actual database import lock."""
	daily._require_isolated()
	actor = frappe.session.user
	frappe.set_user("Administrator")
	day = add_days(today(), -1)
	key = "mock-source-race-" + uuid4().hex[:12]
	site, sites_path = frappe.local.site, frappe.local.sites_path
	manual = _csv((day, "77", "", "Synthetic manual without ID"))
	contents = _daily_csv((day, "+77.00", "DAILY-77", "Synthetic daily with ID"))
	expected = daily.preview_simulated_daily(key, contents)["file_sha256"]
	start = Barrier(2)

	def run(importer, *args):
		frappe.init(site=site, sites_path=sites_path)
		frappe.connect()
		try:
			frappe.set_user("Administrator")
			start.wait(timeout=10)
			result = importer(*args)
			frappe.db.commit()
			return result
		finally:
			frappe.destroy()

	try:
		with ThreadPoolExecutor(max_workers=2) as pool:
			first = pool.submit(run, ledger.import_bank_csv, key, manual, MAPPING, "USD")
			second = pool.submit(run, daily.import_simulated_daily, key, contents, expected)
			batches = [first.result(timeout=30), second.result(timeout=30)]
		assert sorted(batch["possible_duplicate_count"] for batch in batches) == [0, 1], batches
		frappe.db.rollback()
		payments = frappe.get_all(ledger.BANK_TRANSACTION, filters={"bank_account_key": key}, pluck="name")
		assert len(payments) == 2
		assert sorted(ledger.payment_unallocated(payment) for payment in payments) == [Decimal("0"), Decimal("77")]
		return {"simultaneous_manual_and_daily_one_eligible": True, "pending_review_rows": 1}
	finally:
		frappe.db.rollback()
		frappe.db.delete(ledger.BANK_TRANSACTION, {"bank_account_key": key})
		frappe.db.delete(ledger.BANK_IMPORT, {"bank_account_key": key})
		frappe.db.commit()
		frappe.set_user(actor)
