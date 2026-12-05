"""Import the supported Chase text statement layout through the bank ledger."""

import base64
import binascii
import csv
import hashlib
import json
import re
from collections import Counter
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO

import frappe
from frappe import _
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from ngs_hub.api import payment_reconciliation as ledger

MAX_PDF_BYTES = 2 * 1024 * 1024
MAX_PAGES = 24
_MAX_TEXT = 512 * 1024
_SECTIONS = {"deposits and additions": 1, "electronic withdrawals": -1, "fees": -1}
_COLUMNS = {"posting_date": "Date", "amount": "Amount", "memo": "Description"}
_LABELS = "|".join(_SECTIONS)
_MONEY = r"-?\$?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)\.[0-9]{2}"
_SECTION = re.compile(rf"^({_LABELS})(?:\s*\(continued\))?$", re.I)
_TOTAL = re.compile(rf"^total ({_LABELS})\s+({_MONEY})$", re.I)
_SUMMARY = re.compile(rf"^({_LABELS}|beginning balance|ending balance)\s+(?:([0-9]+)\s+)?({_MONEY})$", re.I)
_ROW = re.compile(rf"^([0-9]{{2}}/[0-9]{{2}})\s{{2,}}(.+?)\s{{2,}}({_MONEY})$")
_ROW_DATE = re.compile(r"^[0-9]{2}/[0-9]{2}\b")
_MONTHS = {month: i for i, month in enumerate((
	"january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
	"december",
), 1)}
_DATE = rf"({'|'.join(_MONTHS)})\s+([0-9]{{1,2}}),\s+([0-9]{{4}})"
_PERIOD = re.compile(rf"\b{_DATE}\s+through\s+{_DATE}\b", re.I)


def _amount(text):
	return Decimal(text.replace("$", "").replace(",", ""))


def _posting_date(mmdd, start, end):
	month, day = map(int, mmdd.split("/"))
	possible = []
	for year in {start.year, end.year}:
		try:
			value = date(year, month, day)
		except ValueError:
			continue
		if start <= value <= end:
			possible.append(value)
	if len(possible) != 1:
		raise ValueError("Transaction falls outside statement period")
	return possible[0]


def _extract_pages(content):
	if not (content.startswith(b"%PDF-") and len(content) <= MAX_PDF_BYTES):
		raise ValueError("Invalid PDF data")
	reader = PdfReader(BytesIO(content), strict=True)
	if (reader.is_encrypted and not reader.decrypt("")) or not 1 <= len(reader.pages) <= MAX_PAGES:
		raise ValueError("Encrypted or unsupported page count")
	length = 0
	for page in reader.pages:
		stream = page.get_contents()
		if stream is None:
			continue
		if len(stream.get_data()) > MAX_PDF_BYTES:
			raise ValueError("Page content exceeds the extraction limit")
		# Preserve the small gap before the amount on long ACH descriptions.
		text = page.extract_text(
			extraction_mode="layout", layout_mode_space_vertically=False, layout_mode_scale_weight=2,
		)
		length += len(text)
		if length > _MAX_TEXT:
			raise ValueError("Statement text exceeds the extraction limit")
		yield text


def _parse_statement(pages):
	periods, summary, totals, rows = set(), {}, {}, []
	counts, sums = Counter(), Counter()
	section = None
	for page in pages:
		for raw in page.splitlines():
			line = raw.strip()
			label = " ".join(line.split())
			if match := _PERIOD.search(label):
				periods.add(tuple(date(int(year), _MONTHS[month.lower()], int(day))
					for month, day, year in (match.groups()[:3], match.groups()[3:])))
			if match := _SECTION.fullmatch(label):
				name = match[1].lower()
				if name in totals or (section is not None and section != name):
					raise ValueError("Unexpected section header")
				section = name
			elif match := _TOTAL.fullmatch(label):
				if section != match[1].lower() or not counts[section]:
					raise ValueError("Unexpected section total")
				total = _amount(match[2])
				if total < 0 and _SECTIONS[section] > 0:
					raise ValueError("Unexpected section total sign")
				totals[section] = abs(total)
				section = None
			elif match := _SUMMARY.fullmatch(label):
				name, value = match[1].lower(), _amount(match[3])
				if section is not None or name in summary:
					raise ValueError("Unexpected statement summary")
				summary[name] = (value, int(match[2]) if match[2] else None)
			elif label and "beginning balance" in summary and "ending balance" not in summary:
				raise ValueError("Unsupported statement summary category")
			elif section and _ROW_DATE.match(line):
				match = _ROW.fullmatch(line)
				if not match or len(rows) >= ledger._MAX_ROWS:
					raise ValueError("Unsupported transaction row")
				amount = _amount(match[3])
				if not amount or (amount < 0 and _SECTIONS[section] > 0):
					raise ValueError("Unexpected transaction sign")
				counts[section] += 1
				sums[section] += abs(amount)
				rows.append((match[1], _SECTIONS[section] * abs(amount), " ".join(match[2].split())))
	if section or len(periods) != 1 or not rows or set(totals) != set(counts):
		raise ValueError("Incomplete statement")
	if (not {"beginning balance", "ending balance"} <= summary.keys()
		or set(summary) - {"beginning balance", "ending balance"} != totals.keys()):
		raise ValueError("Unsupported statement summary")
	for name, total in totals.items():
		if total != sums[name] or summary[name] != (_SECTIONS[name] * total, counts[name]):
			raise ValueError("Section count or amount does not reconcile")
	beginning = summary["beginning balance"][0]
	ending, count = summary["ending balance"]
	if count != len(rows) or beginning + sum(row[1] for row in rows) != ending:
		raise ValueError("Statement balance does not reconcile")
	start, end = periods.pop()
	if not 0 <= (end - start).days <= 62:
		raise ValueError("Unsupported statement period")
	return [(_posting_date(mmdd, start, end), amount, memo) for mmdd, amount, memo in rows], {
		"start": start.isoformat(), "end": end.isoformat(), "beginning_balance": str(beginning),
		"ending_balance": str(ending),
	}


def _prepare_pdf(bank_account_key, pdf_base64):
	try:
		if not isinstance(pdf_base64, str) or len(pdf_base64) > 4 * ((MAX_PDF_BYTES + 2) // 3):
			raise ValueError("Invalid PDF size")
		content = base64.b64decode(pdf_base64, validate=True)
		transactions, statement = _parse_statement(_extract_pages(content))
	except (binascii.Error, PdfReadError, ValueError, OverflowError, RecursionError):
		frappe.throw(_("This Chase PDF could not be reconciled. Use a supported text statement or a CSV export."))
	buffer = StringIO(newline="")
	writer = csv.writer(buffer, lineterminator="\n")
	writer.writerow(_COLUMNS.values())
	writer.writerows(transactions)
	canonical_text = buffer.getvalue()
	file_hash = hashlib.sha256(content).hexdigest()
	statement["review_sha256"] = ledger._key("", bank_account_key, file_hash, canonical_text, statement)
	source, rows = ledger._parse_csv(
		bank_account_key, canonical_text, _COLUMNS, "USD", "ISO", statement_sha256=file_hash,
	)
	# Retain the reviewed projection in the import's existing mapping audit metadata.
	source["column_mapping"] = json.dumps({**_COLUMNS, "_pdf_review_sha256": statement["review_sha256"]}, sort_keys=True)
	return source, rows, statement


@frappe.whitelist(methods=["POST"])
def preview_bank_pdf(bank_account_key, pdf_base64):
	ledger._require_staff()
	source, rows, statement = _prepare_pdf(bank_account_key, pdf_base64)
	return {**ledger._preview_statement(source, rows), "statement": statement}


@frappe.whitelist(methods=["POST"])
def import_bank_pdf(bank_account_key, pdf_base64, expected_sha256, expected_review_sha256):
	ledger._require_staff()
	source, rows, statement = _prepare_pdf(bank_account_key, pdf_base64)
	if expected_sha256 != source["file_sha256"] or expected_review_sha256 != statement["review_sha256"]:
		frappe.throw(_("The PDF or its preview changed. Preview it again before importing."))
	return ledger._import_statement(source, rows)
