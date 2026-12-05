"""Offline fixture adapter for a simulated daily bank statement; no bank transport."""

import frappe

from ngs_hub.api import payment_reconciliation as ledger

DAILY_COLUMNS = {
	"posting_date": "Posted On", "amount": "Signed Amount", "currency": "Currency",
	"bank_transaction_id": "Bank Reference", "payer": "Counterparty", "memo": "Description",
}


def _require_isolated():
	if (frappe.local.site != "v16.localhost" or not frappe.conf.get("mute_emails")
			or not frappe.conf.get("pause_scheduler") or frappe.conf.db_host != "db"
			or frappe.conf.db_name not in {"qa_clean", "qa_upgrade"}):
		raise frappe.PermissionError("Simulated daily imports require an isolated, muted v16.localhost bench.")


def preview_simulated_daily(bank_account_key, contents):
	_require_isolated()
	if not isinstance(bank_account_key, str) or not bank_account_key.startswith("mock-"):
		raise frappe.ValidationError("Use a synthetic alias for the same physical bank account.")
	result = ledger.preview_bank_csv(bank_account_key, contents, DAILY_COLUMNS, date_format="MDY")
	if any(not row["bank_transaction_id"] for row in result["rows"]):
		raise frappe.ValidationError("Daily rows without a stable bank reference require manual review.")
	return result


def import_simulated_daily(bank_account_key, contents, expected_sha256):
	preview = preview_simulated_daily(bank_account_key, contents)
	if preview["file_sha256"] != expected_sha256:
		raise frappe.ValidationError("The daily file changed after preview.")
	return ledger.import_bank_csv(bank_account_key, contents, DAILY_COLUMNS, date_format="MDY",
		expected_sha256=expected_sha256)
