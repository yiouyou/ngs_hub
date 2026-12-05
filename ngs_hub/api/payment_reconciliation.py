"""Append-only bank import and manual reconciliation for NGS invoices."""

import csv
import hashlib
import io
import json
import re
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from uuid import uuid4

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.functions import Sum
from frappe.utils import now_datetime, today
from pypika.terms import Case

BANK_IMPORT = "NGS Bank Import"
BANK_TRANSACTION = "NGS Bank Transaction"
PAYMENT_ALLOCATION = "NGS Payment Allocation"
INVOICE = "NGS Invoice"
_WRITE_TOKEN = object()
_VERIFY_TOKEN = object()
_DEDUP_TOKEN = object()
_CENT = Decimal("0.01")
_MAX_AMOUNT = Decimal("9999999999.99")
_MAX_BYTES = 2 * 1024 * 1024
_MAX_ROWS = 5000
_DATE_FORMATS = {"ISO": "%Y-%m-%d", "MDY": "%m/%d/%Y", "DMY": "%d/%m/%Y"}
_COLUMN_NAMES = {"posting_date", "amount", "currency", "bank_transaction_id", "payer", "memo"}
_ASSIGNMENT_FIELDS = (
	"verified_customer", "is_prepayment", "scope_po", "scope_project", "scope_invoice",
	"verification_reason", "verified_by", "verified_at",
)
_DUPLICATE_FIELDS = (
	"duplicate_review_status", "duplicate_of", "duplicate_review_reason", "duplicate_reviewed_by", "duplicate_reviewed_at",
)


def _require_staff():
	from ngs_hub.api.invoicing import require_invoice_staff

	require_invoice_staff()


class AppendOnlyLedgerDocument(Document):
	def before_naming(self):
		if self.flags.ledger_token is not _WRITE_TOKEN:
			frappe.throw(_("Create ledger records through reconciliation."), frappe.PermissionError)

	def validate(self):
		if self.is_new() and self.flags.ledger_token is _WRITE_TOKEN:
			return
		if not self.is_new() and self.doctype == BANK_TRANSACTION:
			previous = self.get_doc_before_save()
			if previous:
				changed = {field.fieldname for field in self.meta.fields if self.has_value_changed(field.fieldname)}
				if (
					self.flags.ledger_token is _VERIFY_TOKEN and not previous.verified_customer
					and self.verified_customer and changed.issubset(_ASSIGNMENT_FIELDS)
				):
					return
				if (
					self.flags.ledger_token is _DEDUP_TOKEN and previous.duplicate_review_status == "Pending Review"
					and self.duplicate_review_status in ("Confirmed Distinct", "Duplicate")
					and changed.issubset(_DUPLICATE_FIELDS)
				):
					return
		frappe.throw(_("Ledger records cannot be edited."), frappe.PermissionError)

	def on_trash(self):
		frappe.throw(_("Ledger records cannot be deleted."), frappe.PermissionError)


def _key(prefix, *parts):
	encoded = json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
	return prefix + hashlib.sha256(encoded).hexdigest()


def _text(value, label, limit, *, required=False, multiline=False):
	if value is None:
		value = ""
	if not isinstance(value, str):
		frappe.throw(_("{0} must be text.").format(label))
	value = value.strip()
	if len(value) > limit or (required and not value) or any(
		ord(char) < 32 and (not multiline or char not in "\r\n\t") for char in value
	):
		frappe.throw(_("Invalid {0}.").format(label))
	return value


def _currency(value):
	value = _text(value, _("currency"), 3, required=True).upper()
	if not re.fullmatch(r"[A-Z]{3}", value) or not frappe.db.exists("Currency", value):
		frappe.throw(_("Select a valid currency."))
	return value


def _amount(value, *, positive=False):
	try:
		number = Decimal(str(value))
		if (
			not number.is_finite()
			or number.copy_abs() > _MAX_AMOUNT
			or number != number.quantize(_CENT)
			or (positive and number <= 0)
		):
			raise InvalidOperation
		return number.quantize(_CENT) if number else Decimal("0.00")
	except (InvalidOperation, ValueError):
		frappe.throw(_("Use a valid amount with at most two decimal places."))


def _date(value, date_format="ISO"):
	if not isinstance(date_format, str) or date_format not in _DATE_FORMATS:
		frappe.throw(_("Select ISO, MDY or DMY as the bank date format."))
	try:
		return datetime.strptime(str(value).strip(), _DATE_FORMATS[date_format]).date()
	except ValueError:
		frappe.throw(_("Invalid posting date for the selected date format."))


def _parse_csv(account_key, csv_text, column_mapping, currency, date_format, *, statement_sha256=None):
	account_key = _text(account_key, _("bank account alias"), 100, required=True)
	if not re.fullmatch(r"[a-z][a-z0-9_-]{0,99}", account_key):
		frappe.throw(_("Use a lowercase bank account alias, not the bank account number."))
	if not isinstance(csv_text, str) or not csv_text or len(csv_text) > _MAX_BYTES:
		frappe.throw(_("Provide a UTF-8 CSV of at most 2 MiB."))
	try:
		encoded = csv_text.encode("utf-8")
	except UnicodeEncodeError:
		frappe.throw(_("The CSV must be valid UTF-8."))
	if len(encoded) > _MAX_BYTES or "\x00" in csv_text:
		frappe.throw(_("Provide a valid UTF-8 CSV of at most 2 MiB."))
	try:
		mapping = json.loads(column_mapping) if isinstance(column_mapping, str) else column_mapping
	except ValueError:
		frappe.throw(_("Column mapping must be a JSON object."))
	if (
		not isinstance(mapping, dict)
		or not {"posting_date", "amount"} <= mapping.keys() <= _COLUMN_NAMES
		or any(not isinstance(value, str) or not value for value in mapping.values())
		or len(set(mapping.values())) != len(mapping)
		or ("currency" in mapping) == bool(currency)
	):
		frappe.throw(_("Map distinct CSV columns for date and amount. Specify exactly one currency source."))
	currency = _currency(currency) if currency else ""
	if not isinstance(date_format, str) or date_format not in _DATE_FORMATS:
		frappe.throw(_("Select ISO, MDY or DMY as the bank date format."))
	file_hash = statement_sha256 or hashlib.sha256(encoded).hexdigest()
	source = {
		"bank_account_key": account_key,
		"file_sha256": file_hash,
		"column_mapping": json.dumps(mapping, sort_keys=True, separators=(",", ":"), ensure_ascii=True),
		"default_currency": currency,
		"date_format": date_format,
	}
	source["name"] = _key("BNK-IMP-", account_key, file_hash)
	reader = csv.reader(io.StringIO(csv_text.removeprefix("\ufeff"), newline=""), strict=True)
	rows = []
	seen = {}
	currencies = {}
	try:
		headers = next(reader, [])
		if not headers or len(set(headers)) != len(headers) or not set(mapping.values()) <= set(headers):
			frappe.throw(_("CSV headers must be unique and include all mapped columns."))
		positions = {key: headers.index(value) for key, value in mapping.items()}
		for position, cells in enumerate(reader, start=2):
			if not cells or all(not cell.strip() for cell in cells):
				continue
			if len(cells) != len(headers):
				frappe.throw(_("CSV record {0} has the wrong number of columns.").format(position))
			if len(rows) >= _MAX_ROWS:
				frappe.throw(_("The CSV exceeds the 5,000 transaction limit."))
			values = {key: cells[index].strip() for key, index in positions.items()}
			try:
				if not re.fullmatch(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,2})?", values["amount"]):
					raise frappe.ValidationError
				row_currency = currency
				if not currency:
					code = values["currency"].upper()
					if code not in currencies:
						currencies[code] = _currency(code)
					row_currency = currencies[code]
				bank_id = _text(values.get("bank_transaction_id"), _("bank transaction ID"), 140)
				row = {
					"name": _key("BNK-TXN-", account_key, "bank", bank_id)
					if bank_id else _key("BNK-TXN-", account_key, "file", file_hash, position),
					"bank_transaction_id": bank_id,
					"posting_date": _date(values["posting_date"], date_format),
					"amount": _amount(values["amount"].replace(",", "")),
					"currency": row_currency,
					"payer": _text(values.get("payer"), _("payer"), 140),
					"memo": _text(values.get("memo"), _("memo"), 2000, multiline=True),
					"source_row": position,
				}
			except frappe.ValidationError:
				frappe.throw(_("Invalid date, amount, currency or text in CSV record {0}.").format(position))
			key = row["name"]
			if key in seen and _identity(row) != _identity(seen[key]):
				frappe.throw(_("Conflicting values for the same bank transaction ID in record {0}.").format(position))
			seen[key] = row
			rows.append(row)
	except csv.Error:
		frappe.throw(_("Malformed CSV near line {0}.").format(reader.line_num))
	if not rows:
		frappe.throw(_("The CSV contains no transactions."))
	return source, rows


def _identity(row):
	return str(row.get("posting_date")), Decimal(str(row.get("amount"))), row.get("currency")


def _assert_same_source(existing, source):
	if any((existing.get(field) or "") != source[field] for field in ("column_mapping", "date_format", "default_currency")):
		frappe.throw(_("This file was already imported under a different column mapping or format."))


def _assert_same_transaction(existing, row):
	if _identity(existing) != _identity(row):
		frappe.throw(_("The bank transaction ID already exists with a different date, amount or currency."))


def _new_record(doctype, values):
	doc = frappe.get_doc({"doctype": doctype, **values})
	doc.flags.ledger_token = _WRITE_TOKEN
	# Transactions and their import header are inserted in one database transaction.
	return doc.insert(ignore_permissions=True, ignore_links=doctype == BANK_TRANSACTION, set_name=values["name"])


def _classify_rows(source, rows, *, current=False):
	keys = list(dict.fromkeys(row["name"] for row in rows))
	existing = {
		row.name: row for row in frappe.db.get_values(
			BANK_TRANSACTION, {"name": ["in", keys]}, ["name", "posting_date", "amount", "currency"],
			as_dict=True, for_update=current,
		)
	}
	first_date = min(row["posting_date"] for row in rows)
	last_date = max(row["posting_date"] for row in rows)
	tx = frappe.qb.DocType(BANK_TRANSACTION)
	missing_id = tx.bank_transaction_id.isnull() | (tx.bank_transaction_id == "")
	not_excluded = tx.duplicate_review_status.isnull() | (tx.duplicate_review_status != "Duplicate")
	sparse = Case().when(missing_id & not_excluded, 1).else_(0).as_("unresolved_bank_id")
	query = frappe.qb.from_(tx).select(tx.posting_date, tx.amount, tx.currency, sparse).distinct().where(
		(tx.bank_account_key == source["bank_account_key"]) & tx.posting_date.between(first_date, last_date)
		& tx.amount.isin(sorted({row["amount"] for row in rows}))
	)
	# Imports use a current read after the import gate; previews need no locks.
	if current:
		query = query.for_update()
	overlaps = query.run(as_dict=True)
	duplicates = {_identity(row) for row in overlaps}
	sparse_history = {_identity(row) for row in overlaps if row.unresolved_bank_id}
	counts = Counter(_identity(row) for row in {row["name"]: row for row in rows}.values())
	seen = set()
	for row in rows:
		key, identity = row["name"], _identity(row)
		if key in existing:
			_assert_same_transaction(existing[key], row)
		row["already_imported"] = key in existing or key in seen
		# A stable ID cannot disambiguate an already imported row that lacked an ID.
		row["possible_duplicate"] = not row["already_imported"] and (
			identity in sparse_history if row["bank_transaction_id"]
			else counts[identity] > 1 or identity in duplicates
		)
		seen.add(key)


@frappe.whitelist()
def preview_bank_csv(bank_account_key, csv_text, column_mapping, currency=None, date_format="ISO"):
	"""Validate text and mapping without creating any records."""
	_require_staff()
	return _preview_statement(*_parse_csv(bank_account_key, csv_text, column_mapping, currency, date_format))


def _assert_statement_account(source, *, current=False):
	if frappe.db.get_value(BANK_IMPORT, {
		"file_sha256": source["file_sha256"], "bank_account_key": ["!=", source["bank_account_key"]],
	}, "name", for_update=current):
		frappe.throw(_("This statement has already been imported under a different bank account alias."))


def _preview_statement(source, rows):
	_assert_statement_account(source)
	if existing := frappe.db.get_value(
		BANK_IMPORT, source["name"], ["column_mapping", "date_format", "default_currency"], as_dict=True,
	):
		_assert_same_source(existing, source)
	_classify_rows(source, rows)
	return {
		"file_sha256": source["file_sha256"],
		"rows": [{**row, "amount": str(row["amount"]), "posting_date": str(row["posting_date"])} for row in rows],
	}


def _import_result(doc, *, replayed=False):
	return {
		"name": doc.name, "row_count": doc.row_count, "inserted_count": doc.inserted_count,
		"skipped_count": doc.skipped_count, "possible_duplicate_count": doc.possible_duplicate_count,
		"replayed": replayed,
	}


@frappe.whitelist(methods=["POST"])
def import_bank_csv(bank_account_key, csv_text, column_mapping, currency=None, date_format="ISO", expected_sha256=None):
	"""Import a validated statement, without allocating any payments."""
	_require_staff()
	source, rows = _parse_csv(bank_account_key, csv_text, column_mapping, currency, date_format)
	if expected_sha256 is not None and expected_sha256 != source["file_sha256"]:
		frappe.throw(_("The CSV changed after preview. Preview it again before importing."))
	return _import_statement(source, rows)


def _import_statement(source, rows):
	savepoint = "bank_import_" + uuid4().hex
	frappe.db.savepoint(savepoint)
	try:
		# Serialize imports independently of allocation writes so overlapping no-ID rows are flagged.
		frappe.db.get_value("DocType", BANK_IMPORT, "name", for_update=True)
		_assert_statement_account(source, current=True)
		if frappe.db.get_value(BANK_IMPORT, source["name"], "name", for_update=True):
			doc = frappe.get_doc(BANK_IMPORT, source["name"], for_update=True)
			_assert_same_source(doc, source)
			return _import_result(doc, replayed=True)
		_classify_rows(source, rows, current=True)
		inserted, possible_duplicates = 0, 0
		for row in sorted(rows, key=lambda row: row["name"]):
			if row["already_imported"]:
				continue
			duplicate = row["possible_duplicate"]
			values = {key: value for key, value in row.items() if key not in ("already_imported", "possible_duplicate")}
			_new_record(BANK_TRANSACTION, {
				**values, "bank_import": source["name"], "bank_account_key": source["bank_account_key"],
				"possible_duplicate": int(duplicate),
				"duplicate_review_status": "Pending Review" if duplicate else "Not Flagged",
			})
			inserted += 1
			possible_duplicates += int(duplicate)
		doc = _new_record(BANK_IMPORT, {
			**source, "imported_by": frappe.session.user, "row_count": len(rows), "inserted_count": inserted,
			"skipped_count": len(rows) - inserted, "possible_duplicate_count": possible_duplicates,
		})
	except frappe.QueryDeadlockError:
		# InnoDB already aborted the entire transaction and discarded its savepoints.
		raise
	except Exception:
		frappe.db.rollback(save_point=savepoint)
		raise
	return _import_result(doc)


def _checked_doc(doctype, name, permission="read", *, lock=False):
	name = _text(name, _("record name"), 140, required=True)
	doc = frappe.get_doc(doctype, name, for_update=lock)
	doc.check_permission(permission)
	return doc


def _scope_matches(bank, invoice):
	if bank.scope_invoice and bank.scope_invoice != invoice.name:
		return False
	if bank.scope_po and bank.scope_po != invoice.po_number:
		return False
	if bank.scope_project and frappe.db.get_value("NGS Project", bank.scope_project, "intake_order") != invoice.order:
		return False
	return True


def _cash_eligible(payment):
	return not payment.possible_duplicate or payment.duplicate_review_status == "Confirmed Distinct"


@frappe.whitelist(methods=["POST"])
def resolve_bank_duplicate(name, reason, duplicate_of=None):
	"""Resolve a suspected duplicate exactly once; absent duplicate_of confirms a distinct row."""
	_require_staff()
	payment = _checked_doc(BANK_TRANSACTION, name, lock=True)
	reason = _text(reason, _("duplicate review reason"), 2000, required=True, multiline=True)
	duplicate_of = _text(duplicate_of, _("original bank transaction"), 140)
	status = "Duplicate" if duplicate_of else "Confirmed Distinct"
	result = {"name": payment.name, "duplicate_review_status": status}
	if payment.duplicate_review_status != "Pending Review":
		if (
			payment.duplicate_review_status == status and (payment.duplicate_of or "") == duplicate_of
			and payment.duplicate_review_reason == reason
		):
			return {**result, "replayed": True}
		frappe.throw(_("Only a pending duplicate can be resolved."))
	if duplicate_of:
		original = _checked_doc(BANK_TRANSACTION, duplicate_of)
		if (
			original.name == payment.name or original.bank_account_key != payment.bank_account_key
			or _identity(original) != _identity(payment) or not _cash_eligible(original)
			or (original.bank_transaction_id and payment.bank_transaction_id
				and original.bank_transaction_id != payment.bank_transaction_id)
		):
			frappe.throw(_("Select an accepted original with the same account, date, amount and currency, without conflicting bank IDs."))
	payment.update({
		"duplicate_review_status": status, "duplicate_of": duplicate_of,
		"duplicate_review_reason": reason, "duplicate_reviewed_by": frappe.session.user,
		"duplicate_reviewed_at": now_datetime(),
	})
	payment.flags.ledger_token = _DEDUP_TOKEN
	payment.save(ignore_permissions=True)
	return {**result, "replayed": False}


@frappe.whitelist(methods=["POST"])
def verify_bank_transaction(name, customer, reason, is_prepayment, scope_po=None, scope_project=None, scope_invoice=None):
	"""Record one explicit staff decision. A payer named in the CSV is not verified."""
	_require_staff()
	if str(is_prepayment) not in ("0", "1", "True", "False"):
		frappe.throw(_("Explicitly select whether this receipt is a prepayment."))
	payment = _checked_doc(BANK_TRANSACTION, name, lock=True)
	customer = _checked_doc("NGS Customer", customer)
	values = {
		"verified_customer": customer.name,
		"is_prepayment": int(str(is_prepayment) in ("1", "True")),
		"scope_po": _text(scope_po, _("PO number"), 140),
		"scope_project": _text(scope_project, _("project"), 140),
		"scope_invoice": _text(scope_invoice, _("invoice"), 140),
		"verification_reason": _text(reason, _("verification reason"), 2000, required=True, multiline=True),
	}
	if payment.verified_customer:
		if any((payment.get(key) or "") != (value or "") for key, value in values.items()):
			frappe.throw(_("This bank transaction already has an immutable verification decision."))
		return {"name": payment.name, "verified_customer": payment.verified_customer, "replayed": True}
	if Decimal(str(payment.amount)) <= 0:
		frappe.throw(_("Only incoming funds can be verified as customer payments."))
	if not _cash_eligible(payment):
		frappe.throw(_("Resolve the possible duplicate before verifying the payment."))
	if values["scope_project"]:
		project = _checked_doc("NGS Project", values["scope_project"])
		if project.customer != customer.name or not project.intake_order:
			frappe.throw(_("The project must belong to this customer and have an order."))
		if values["scope_po"] and frappe.db.get_value("NGS Order", project.intake_order, "po_number") != values["scope_po"]:
			frappe.throw(_("The project does not belong to the specified PO."))
	if values["scope_invoice"]:
		invoice = _checked_doc(INVOICE, values["scope_invoice"], lock=True)
		if (
			invoice.customer != customer.name or invoice.currency != payment.currency or invoice.status != "Issued"
			or not _scope_matches(frappe._dict(values), invoice)
		):
			frappe.throw(_("The invoice must be issued and match the verified customer, currency and scope."))
	payment.update({**values, "verified_by": frappe.session.user, "verified_at": now_datetime()})
	payment.flags.ledger_token = _VERIFY_TOKEN
	payment.save(ignore_permissions=True)
	if values["is_prepayment"]:
		from ngs_hub.api.prepayments import queue_customer_prepayment

		queue_customer_prepayment(customer.name, payment.currency)
	return {"name": payment.name, "verified_customer": payment.verified_customer, "replayed": False}


def _posting_filter(cutoff):
	return {} if cutoff is None else {"posting_date": ["<=", _date(cutoff)]}


def _net_allocation(filters, *, lock=False):
	if not lock:
		move = frappe.qb.DocType(PAYMENT_ALLOCATION)
		query = frappe.qb.from_(move).select(Sum(move.amount))
		for field, value in filters.items():
			query = query.where(move[field] <= value[1] if field == "posting_date" else move[field] == value)
		return Decimal(str(query.run()[0][0] or 0)).quantize(_CENT)
	# A current read is deliberate: a snapshot may predate the lock on the parent row.
	rows = frappe.db.get_values(PAYMENT_ALLOCATION, filters, "amount", for_update=True)
	return sum((Decimal(str(row[0])) for row in rows), Decimal(0)).quantize(_CENT)


def invoice_allocated(invoice_name, cutoff=None, *, for_update=False):
	"""Net applied amount as of an inclusive ISO date. Lock invoice before using for_update."""
	return _net_allocation({"invoice": invoice_name, **_posting_filter(cutoff)}, lock=for_update)


def _refunded_amount(name, cutoff=None, *, lock=False):
	try:
		from ngs_hub.api.bank_refunds import refunded_amount
	except ModuleNotFoundError as exc:
		# The refund ledger is an optional module until its schema ships.
		if exc.name != "ngs_hub.api.bank_refunds" or frappe.db.table_exists("NGS Bank Refund"):
			raise
		return Decimal("0.00")
	return refunded_amount(name, cutoff=cutoff, for_update=lock)


def payment_unallocated(name, cutoff=None, *, for_update=False):
	"""Incoming amount not allocated as of the given day; outgoing rows never supply funds."""
	payment = frappe.db.get_value(
		BANK_TRANSACTION, name, ["posting_date", "amount", "possible_duplicate", "duplicate_review_status"], as_dict=True,
		for_update=for_update,
	)
	if not payment:
		frappe.throw(_("Bank transaction not found."), frappe.DoesNotExistError)
	if not _cash_eligible(payment) or (cutoff is not None and _date(payment.posting_date) > _date(cutoff)):
		return Decimal("0.00")
	if Decimal(str(payment.amount)) <= 0:
		return Decimal("0.00")
	available = Decimal(str(payment.amount)) - _net_allocation(
		{"bank_transaction": name, **_posting_filter(cutoff)}, lock=for_update,
	) - _refunded_amount(name, cutoff, lock=for_update)
	return max(Decimal("0.00"), available).quantize(_CENT)


def _memo_has_reference(memo, reference):
	return bool(reference and re.search(
		r"(?<![a-z0-9_-])" + re.escape(reference.casefold()) + r"(?![a-z0-9_-])", memo.casefold(),
	))


@frappe.whitelist()
def suggest_payment_invoice(name):
	"""Return at most one candidate. Reference or amount never assigns the payer or posts payment."""
	return payment_invoice_candidates(name)["suggestion"]


@frappe.whitelist(methods=["POST"])
def payment_invoice_candidates(name):
	"""Show unresolved matches for staff review without assigning or moving any funds."""
	_require_staff()
	payment = _checked_doc(BANK_TRANSACTION, name)
	empty = {"suggestion": None, "candidates": [], "truncated": False}
	if not payment.verified_customer:
		return empty
	_checked_doc("NGS Customer", payment.verified_customer)
	available = payment_unallocated(payment.name)
	if available <= 0 or _date(payment.posting_date) > _date(today()):
		return empty
	invoices = [row for row in frappe.get_list(
		INVOICE, filters={"customer": payment.verified_customer, "currency": payment.currency, "status": "Issued"},
		fields=["name", "customer", "order", "currency", "po_number", "total_amount"],
		limit_page_length=0, order_by="issue_date asc, name asc",
	) if _scope_matches(payment, row)]
	referenced = [
		row for row in invoices if any(_memo_has_reference(payment.memo or "", ref) for ref in (row.name, row.po_number))
	]
	candidates = referenced or invoices
	if not candidates:
		return empty
	move = frappe.qb.DocType(PAYMENT_ALLOCATION)
	allocations = dict(frappe.qb.from_(move).select(move.invoice, Sum(move.amount))
		.where(move.invoice.isin([row.name for row in candidates])).groupby(move.invoice).run())
	matches, open_balances = [], []
	for row in candidates:
		outstanding = _amount(row.total_amount) - Decimal(str(allocations.get(row.name, 0)))
		if outstanding <= 0:
			continue
		entry = {"invoice": row.name, "outstanding": str(outstanding.quantize(_CENT))}
		if referenced or outstanding == available:
			matches.append({**entry, "basis": "memo" if referenced else "amount"})
		else:
			open_balances.append({**entry, "basis": "open_balance"})
	choices = matches or open_balances
	return {
		"suggestion": matches[0] if len(matches) == 1 and len(referenced) <= 1 else None,
		"candidates": choices[:20], "truncated": len(choices) > 20,
	}


def _movement_response(doc, *, replayed=False):
	return {
		"name": doc.name, "bank_transaction": doc.bank_transaction, "invoice": doc.invoice,
		"movement_type": doc.movement_type, "amount": str(_amount(doc.amount)),
		"reverses": doc.reverses or None, "posting_date": str(doc.posting_date), "replayed": replayed,
	}


def lock_payment_ledger():
	"""Acquire before any receipt/invoice row lock in ledger writers, including refund linking."""
	# InnoDB can lock adjacent empty index ranges during current balance reads.
	# Serializing ledger writes avoids insert deadlocks even for unrelated payments.
	frappe.db.get_value("DocType", PAYMENT_ALLOCATION, "name", for_update=True)


def _write_movement(name, invoice, amount, request_key, reason, *, reverses=None, automatic=False):
	lock_payment_ledger()
	# After the ledger gate, take Bank Transaction -> Invoice before looking at balances.
	payment = _checked_doc(BANK_TRANSACTION, name, lock=True)
	target = _checked_doc(INVOICE, invoice, "write", lock=True)
	_checked_doc("NGS Customer", target.customer)
	if automatic and frappe.db.get_value(PAYMENT_ALLOCATION, {
		"bank_transaction": payment.name, "invoice": target.name, "movement_type": "Reverse",
	}, "name", for_update=True):
		frappe.throw(_("A reversed payment cannot be reapplied automatically."))
	request_key = _text(request_key, _("request key"), 140, required=True)
	reason = _text(reason, _("reason"), 2000, required=True, multiline=True)
	move_name = _key("PAY-MOV-", payment.name, request_key)
	existing = frappe.db.get_value(
		PAYMENT_ALLOCATION, move_name, ["name", "invoice", "amount", "reverses", "reason"], as_dict=True, for_update=True,
	)
	if existing:
		if (
			existing.invoice != target.name or _amount(existing.amount) != amount
			or (existing.reverses or None) != reverses or existing.reason != reason
		):
			frappe.throw(_("This request key was already used for a different movement."))
		return _movement_response(frappe.get_doc(PAYMENT_ALLOCATION, move_name, for_update=True), replayed=True)

	if target.status != "Issued":
		frappe.throw(_("Only issued invoices can receive payment movements."))
	if (
		not _cash_eligible(payment) or not payment.verified_customer or payment.verified_customer != target.customer
		or payment.currency != target.currency or not _scope_matches(payment, target)
	):
		frappe.throw(_("Verify the payer; customer, currency and payment scope must match the invoice."))
	if _date(payment.posting_date) > _date(today()):
		frappe.throw(_("The bank transaction has a future posting date."))
	if reverses:
		if frappe.db.get_value(PAYMENT_ALLOCATION, {"reverses": reverses}, "name", for_update=True):
			frappe.throw(_("This payment allocation has already been reversed."))
	else:
		if amount > payment_unallocated(payment.name, for_update=True):
			frappe.throw(_("The amount exceeds the remaining funds on this bank transaction."))
		if amount > _amount(target.total_amount) - invoice_allocated(target.name, for_update=True):
			frappe.throw(_("The amount exceeds the invoice outstanding balance."))
	doc = _new_record(PAYMENT_ALLOCATION, {
		"name": move_name, "movement_type": "Reverse" if reverses else "Apply",
		"bank_transaction": payment.name, "invoice": target.name, "customer": target.customer,
		"amount": amount, "currency": payment.currency, "posting_date": today(),
		"request_key": request_key, "reason": reason, "recorded_by": frappe.session.user, "reverses": reverses,
	})
	return _movement_response(doc)


@frappe.whitelist(methods=["POST"])
def apply_payment(name, invoice, amount, request_key, reason):
	"""Apply part or all of a verified receipt; callers own the transaction boundary."""
	_require_staff()
	return _write_movement(name, invoice, _amount(amount, positive=True), request_key, reason)


@frappe.whitelist(methods=["POST"])
def reverse_payment(allocation, request_key, reason):
	"""Append a full reversing movement for one allocation; this is not a bank refund."""
	_require_staff()
	original = _checked_doc(PAYMENT_ALLOCATION, allocation)
	if original.movement_type != "Apply":
		frappe.throw(_("Only an original payment allocation can be reversed."))
	return _write_movement(
		original.bank_transaction, original.invoice, -_amount(original.amount, positive=True),
		request_key, reason, reverses=original.name,
	)
