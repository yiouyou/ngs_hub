"""Disposable, synthetic Chase statement and cross-format ledger checks."""

import base64
import json
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

import frappe
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from ngs_hub.api import bank_statement_pdf as pdf
from ngs_hub.api import payment_reconciliation as ledger
from ngs_hub.api.test_payment_reconciliation_integration import MAPPING, _csv, _rejected


def _statement(*, ending="127.50", password=None, extra_page=False, fee_summary="1   -2.50",
	deposit_total="50.00", unsupported=False):
	writer = PdfWriter()
	pages = [
		["December 31, 2025 through January 30, 2026",
			"Beginning Balance       $100.00", "Deposits and Additions    1   50.00",
			"Electronic Withdrawals    1   -20.00", f"Fees    {fee_summary}",
			*(["Other Deposits   1   10.00", "Other Withdrawals   1   -10.00"] if unsupported else []),
			f"Ending Balance    {5 if unsupported else 3}   {ending}",
			"DEPOSITS AND ADDITIONS", "12/31   Synthetic ACH credit    50.00"],
		["December 31, 2025 through January 30, 2026", "DEPOSITS AND ADDITIONS (continued)",
			f"Total Deposits and Additions   {deposit_total}", "ELECTRONIC WITHDRAWALS",
			"01/05   Synthetic ACH debit    20.00", "Total Electronic Withdrawals    20.00",
			"FEES", "01/30   Synthetic fee    2.50", "Total Fees    2.50",
			"DAILY ENDING BALANCE", "01/30   127.50    01/29   130.00"],
	]
	for lines in pages:
		page = writer.add_blank_page(width=612, height=792)
		font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
			NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Courier")})
		page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
		stream = DecodedStreamObject()
		literals = [line.replace("(", r"\(").replace(")", r"\)") for line in lines]
		stream.set_data(("BT /F1 10 Tf 40 750 Td " + " 0 -16 Td ".join(f"({line}) Tj" for line in literals)
			+ " ET").encode("ascii"))
		page.replace_contents(stream)
	if extra_page:
		writer.add_blank_page(width=612, height=792)
	if password is not None:
		writer.encrypt(password, owner_password="synthetic-owner")
	stream = BytesIO()
	writer.write(stream)
	return base64.b64encode(stream.getvalue()).decode("ascii")


def _import(account, content, preview):
	return pdf.import_bank_pdf(account, content, preview["file_sha256"], preview["statement"]["review_sha256"])


def run_local_pdf_import():
	key = uuid4().hex[:10]
	account, other = f"mock-pdf-{key}", f"mock-pdf-other-{key}"
	previous = frappe.session.user
	frappe.set_user("Administrator")
	frappe.db.savepoint("bank_pdf_qa")
	try:
		content = _statement(password="")
		before_files = frappe.db.count("File")
		before_allocations = frappe.db.count(ledger.PAYMENT_ALLOCATION)
		with_hash = _csv(("2025-12-31", "50.00", f"synthetic-id-{key}", "Synthetic memo"))
		ledger.import_bank_csv(account, with_hash, MAPPING, "USD")
		preview = pdf.preview_bank_pdf(account, content)
		rows = preview["rows"]
		assert [row["amount"] for row in rows] == ["50.00", "-20.00", "-2.50"]
		assert [row["posting_date"] for row in rows] == ["2025-12-31", "2026-01-05", "2026-01-30"]
		assert all(not row["bank_transaction_id"] and not row["payer"] for row in rows)
		assert rows[0]["possible_duplicate"] and not any(row["possible_duplicate"] for row in rows[1:])
		assert frappe.db.count(ledger.BANK_TRANSACTION, {"bank_account_key": account}) == 1
		assert preview["statement"]["ending_balance"] == "127.50"
		_rejected(frappe.ValidationError, _import, account, _statement(extra_page=True), preview)
		_rejected(frappe.ValidationError, _import, other, content, preview)
		_rejected(frappe.ValidationError, pdf.preview_bank_pdf, account, _statement(ending="128.50"))
		_rejected(frappe.ValidationError, pdf.preview_bank_pdf, account, _statement(fee_summary="2   -2.50"))
		_rejected(frappe.ValidationError, pdf.preview_bank_pdf, account, _statement(deposit_total="-50.00"))
		_rejected(frappe.ValidationError, pdf.preview_bank_pdf, account, _statement(unsupported=True))
		_rejected(frappe.ValidationError, pdf.preview_bank_pdf, account, _statement(password="not-empty"))
		_rejected(frappe.ValidationError, pdf.preview_bank_pdf, account, "bad data")
		other_preview = pdf.preview_bank_pdf(other, content)
		first = _import(account, content, preview)
		assert first["inserted_count"] == 3 and first["possible_duplicate_count"] == 1
		assert _import(account, content, preview)["replayed"]
		assert all(row["already_imported"] for row in pdf.preview_bank_pdf(account, content)["rows"])
		_rejected(frappe.ValidationError, _import, other, content, other_preview)
		_rejected(frappe.ValidationError, pdf.preview_bank_pdf, other, content)
		actual_parse = pdf._parse_statement

		def changed_projection(pages):
			parsed, statement = actual_parse(pages)
			return [(day, amount, memo + " changed") for day, amount, memo in parsed], statement

		with patch.object(pdf, "_parse_statement", changed_projection):
			_rejected(frappe.ValidationError, pdf.preview_bank_pdf, account, content)
		assert frappe.db.get_value(ledger.BANK_TRANSACTION, rows[0]["name"], "duplicate_review_status") == "Pending Review"
		assert not frappe.db.get_value(ledger.BANK_TRANSACTION, rows[0]["name"], "verified_customer")
		other_content = _statement(extra_page=True)
		_import(other, other_content, pdf.preview_bank_pdf(other, other_content))
		_rejected(frappe.ValidationError, ledger.preview_bank_csv, other, with_hash, MAPPING, "USD")
		other_csv = _csv(("2025-12-31", "50.00", f"synthetic-other-{key}", "Synthetic memo"))
		assert ledger.preview_bank_csv(other, other_csv, MAPPING, "USD")["rows"][0]["possible_duplicate"]
		assert frappe.db.count("File") == before_files
		assert frappe.db.count(ledger.PAYMENT_ALLOCATION) == before_allocations
		frappe.set_user("Guest")
		_rejected(frappe.PermissionError, pdf.preview_bank_pdf, account, content)
		_rejected(frappe.PermissionError, _import, account, content, preview)
	finally:
		frappe.set_user(previous)
		frappe.db.rollback(save_point="bank_pdf_qa")
	print(json.dumps({"pdf_rows": 3, "cross_format_both_directions": True, "replay": True, "alias_reuse_rejected": True,
		"raw_file_not_retained": True, "allocations": 0, "guest_denied": True}))
