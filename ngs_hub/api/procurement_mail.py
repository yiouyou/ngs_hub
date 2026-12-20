"""Parse procurement attachments and apply a verified gateway's instruction.

The mailbox's From header is evidence for review, not authentication. Only a
configured, authenticated gateway may attest the original sender.
"""

import re
from datetime import date
from io import BytesIO

import frappe
from frappe import _
from frappe.utils import strip_html
from lxml import etree
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from ngs_hub.api.purchase_authorization import AUTH, fingerprint, identity_key, money, stage_intake

TOKEN = r"[A-Za-z0-9][A-Za-z0-9._/-]{0,79}"
QUOTE_LABEL = re.compile(rf"(?im)\bQuote\s*(?:Number\b|No\.?\b|#|:)\s*[:#]?\s*({TOKEN})")
PO_LABEL = re.compile(rf"(?im)^\s*(?:Blanket\s+)?(?:Purchase Order|PO)\s*(?:Number|No\.?|#)\s*[:#]?\s*({TOKEN})")
PO_SUBJECT = re.compile(r"\b(?:purchase\s+order|blanket\s+po)\b", re.I)
COMMAND = re.compile(rf"PLACE ORDER\s*\|\s*PO:\s*({TOKEN})(?:\s*\|\s*QUOTE:\s*({TOKEN}))?", re.I)
REGISTER_BLANKET = re.compile(rf"REGISTER BLANKET\s*\|\s*PO:\s*({TOKEN})", re.I)
MAX_ATTACHMENT = 4 * 1024 * 1024
ATTACHMENT_SUFFIXES = (".pdf", ".xml", ".cxml")
# Frappe appends a six-character hash on filename collisions; a second collision uses a random hash.
SAMPLE_REGISTRATION = re.compile(r"sample[-_ ]registration(?:[-_ ]form)?(?:[0-9a-f]{6})?\.(csv|xlsx|pdf)", re.I)


def is_purchase_mail(email):
	account = email.get("email_account")
	return (email.get("sent_or_received") == "Received" and email.get("communication_medium") == "Email"
		and account and (frappe.db.get_value("Email Account", account, "email_id") or "").strip().lower()
		== "order@athenomics.com")


def _one(values):
	distinct = {value.strip() for value in values if value and value.strip()}
	if len(distinct) > 1:
		raise ValueError("Conflicting references")
	return next(iter(distinct), None)


def _xml_terms(content):
	node = etree.fromstring(content, parser=etree.XMLParser(
		resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False,
	))
	requests = node.xpath("./*[local-name()='Request']/*[local-name()='OrderRequest']")
	if node.tag.split("}")[-1] != "cXML" or len(requests) != 1:
		return {}
	request = requests[0]
	headers = request.xpath("./*[local-name()='OrderRequestHeader']")
	if len(headers) != 1:
		raise ValueError("Expected one purchase order header")
	header = headers[0]
	ext = {}
	for entry in header.xpath("./*[local-name()='Extrinsic']"):
		key = entry.get("name", "")
		ext[key] = _one((ext.get(key), "".join(entry.itertext())))
	numbers = header.xpath("./*[local-name()='Total']/*[local-name()='Money']")
	amount = numbers[0] if len(numbers) == 1 else None
	services = request.xpath("./*[local-name()='ItemOut']/*[local-name()='ItemID']/*[local-name()='SupplierPartID']/text()")
	return {
		"po": header.get("orderID"), "quotes": [ext.get("QuoteNumber")], "is_po": True,
		"kind": {"blanket": "Blanket", "standard": "Standard", "": "Standard"}.get(
			(ext.get("POType") or "").casefold()),
		"operation": header.get("type"), "start": ext.get("ValidFrom"), "end": ext.get("ValidUntil"),
		"amount": amount.text if amount is not None else None,
		"currency": amount.get("currency") if amount is not None else None,
		"services": services,
	}


def parse_attachment(filename, content):
	if not isinstance(content, bytes):
		content = content.encode()
	if len(content) > MAX_ATTACHMENT:
		raise ValueError("Attachment exceeds processing limit")
	if filename.lower().endswith((".cxml", ".xml")):
		try:
			return _xml_terms(content)
		except etree.XMLSyntaxError as exc:
			raise ValueError("Invalid cXML attachment") from exc
	if filename.lower().endswith(".pdf"):
		try:
			reader = PdfReader(BytesIO(content), strict=True)
			if reader.is_encrypted or len(reader.pages) > 12:
				raise ValueError("Encrypted or long PDF requires review")
			text = "\n".join((page.extract_text() or "") for page in reader.pages)
		except (PdfReadError, ValueError) as exc:
			raise ValueError("Unreadable purchase PDF") from exc
		if not text.strip():
			return {}
		return {
			"po": _one(PO_LABEL.findall(text)), "quotes": QUOTE_LABEL.findall(text),
			"is_po": bool(PO_LABEL.search(text)),
			"kind": "Blanket" if re.search(r"\bblanket\s+(?:purchase order|PO)\b", text, re.I) else "Standard",
		}
	return {}


def read_terms(file):
	if (file.file_size or 0) > MAX_ATTACHMENT:
		raise ValueError("Attachment exceeds processing limit")
	return parse_attachment(file.file_name, file.get_content(encodings=()))


def _attachments(email):
	return frappe.get_all("File", filters={
		"attached_to_doctype": "Communication", "attached_to_name": email.name, "is_private": 1,
	}, pluck="name", order_by="creation asc", limit_page_length=21)


def collect(email):
	names = _attachments(email)
	if len(names) > 20:
		raise ValueError("Too many attachments")
	parsed, samples, unreadable = [], [], []
	for name in names:
		file = frappe.get_doc("File", name)
		if SAMPLE_REGISTRATION.fullmatch(file.file_name or ""):
			samples.append(file)
		elif (file.file_name or "").lower().endswith(ATTACHMENT_SUFFIXES):
			try:
				data = read_terms(file)
				if data:
					parsed.append((file, data))
				else:
					unreadable.append(file)
			except ValueError:
				unreadable.append(file)
	return parsed, samples, unreadable


def _quote_hints(quotes):
	valid = sorted({q for q in quotes if q and re.fullmatch(TOKEN, q)})
	hints = ", ".join(valid[:10]) or "none"
	return f"{hints} (+{len(valid) - 10} more)" if len(valid) > 10 else hints


def _mail_key(email, file):
	return fingerprint("mail", (email.sender or "").strip().lower(), file.content_hash or file.name)


def _review_key(email, file):
	return fingerprint("mail-review", email.name, file.name)


def is_mail_original(auth, file):
	"""Only the immutable intake evidence can extend review access beyond File permissions."""
	if (not auth.source_email or not auth.source_key or not file.content_hash
			or file.attached_to_doctype != "Communication" or file.attached_to_name != auth.source_email):
		return False
	email = frappe.get_doc("Communication", auth.source_email)
	return (is_purchase_mail(email) and email.owner == file.owner
		and auth.source_key in (_mail_key(email, file), _review_key(email, file)))


def _stage(email, file, data, *, reason=None, quotes=()):
	key = _mail_key(email, file)
	kind = data.get("kind") or "Standard"
	number = (data.get("po") or "").strip()
	values = {"source_email": email.name, "po_number": number if re.fullmatch(TOKEN, number) else None}
	initial = f"Unverified procurement attachment. Quote references: {_quote_hints(data.get('quotes', ()))}"
	notes = f"Needs review: {reason}. Quote references: {_quote_hints(quotes)}" if reason else initial
	name = stage_intake(kind, file.name, key, review_notes=notes, **values)
	if not reason:
		return name
	row = frappe.db.get_value(AUTH, name, ["status", "source_email", "source_file", "review_notes"],
		as_dict=True, for_update=True)
	if row.status == "Pending" and row.source_email == email.name and row.source_file == file.name:
		if row.review_notes == initial:
			frappe.db.set_value(AUTH, name, "review_notes", notes)
		return name
	# Keep this message's evidence without changing an earlier intake or an approved PO.
	return stage_intake(kind, file.name, _review_key(email, file),
		review_notes=notes, **values)


def stage_candidate(email, file):
	try:
		data = read_terms(file)
	except ValueError:
		data = {}
	if data.get("quotes") and not data.get("is_po"):
		return None
	if not data.get("is_po") and not PO_SUBJECT.search(email.subject or ""):
		return None
	if not data.get("kind") and "blanket" in (email.subject or "").lower():
		data["kind"] = "Blanket"
	return _stage(email, file, data)


def _verified_profile(email, authenticated_sender):
	sender = (email.sender or "").strip().lower()
	if not is_purchase_mail(email) or sender != (authenticated_sender or "").strip().lower():
		frappe.throw(_("The verified sender does not match the received procurement email."), frappe.PermissionError)
	profile = (frappe.conf.get("ngs_verified_purchase_senders") or {}).get(sender)
	if not profile or not profile.get("customer") or not profile.get("issuer"):
		frappe.throw(_("The sender is not authorized to purchase for this customer."), frappe.PermissionError)
	return profile


def apply_verified_purchase(email, authenticated_sender):
	"""Run only after trusted ingress has authenticated the original message."""
	from ngs_hub.api.portal import place_authorized_order
	from ngs_hub.api.purchase_authorization import service_codes

	profile = _verified_profile(email, authenticated_sender)
	body = (email.get("text_content") or strip_html(email.content or "")).strip()
	first_line = body.splitlines()[0].strip() if body else ""
	command = COMMAND.fullmatch(first_line)
	registration = REGISTER_BLANKET.fullmatch(first_line)
	instruction = command or registration
	try:
		parsed, samples, unreadable = collect(email)
	except ValueError as exc:
		return {"status": "Needs review", "reason": str(exc)}
	po_docs = [(file, term) for file, term in parsed if term.get("is_po")]
	quotes = QUOTE_LABEL.findall(email.subject or "") + QUOTE_LABEL.findall(body)
	quotes += [quote for _, term in parsed for quote in term.get("quotes", ())]
	if command and command[2]:
		quotes.append(command[2])

	def review(reason):
		for file, terms in po_docs:
			_stage(email, file, terms, reason=reason, quotes=quotes)
		if not po_docs and PO_SUBJECT.search(email.subject or ""):
			kind = "Blanket" if "blanket" in (email.subject or "").lower() else "Standard"
			for file in unreadable:
				_stage(email, file, {"kind": kind}, reason=reason, quotes=quotes)
		return {"status": "Needs review", "reason": reason}

	# More than one PO attachment may authorize different releases. Do not guess.
	if len(po_docs) > 1 or unreadable:
		return review("Ambiguous or unreadable procurement attachments")

	try:
		po_number = _one([term.get("po") for _, term in po_docs] + ([instruction[1]] if instruction else []))
		quote = _one(quotes) if command else None
	except ValueError:
		return review("Conflicting PO or quote references")
	if not po_number or not re.fullmatch(TOKEN, po_number) or (po_docs and not (po_docs[0][1].get("po") or "").strip()):
		return review("Missing or unsupported purchase order number")
	if not instruction:
		return review("No explicit blanket registration or order instruction")

	auth = frappe.db.get_value(AUTH, {"identity_key": identity_key(profile["issuer"], po_number)},
		["name", "kind", "status", "customer", "source_file"], as_dict=True)
	if auth and auth.customer != profile["customer"]:
		return review("PO is not authorized for this customer")
	if not po_docs and not (command and auth and auth.kind == "Blanket"):
		return review("The original purchase order must accompany this email")
	file, terms = po_docs[0] if po_docs else (None, {})
	if registration and (terms.get("kind") != "Blanket" or (auth and auth.kind != "Blanket")):
		return review("Blanket registration must identify a blanket purchase order")
	if command and not auth and terms.get("kind") == "Blanket":
		return review("Blanket purchase order is not registered for use")

	if command:
		if not quote or frappe.db.get_value("NGS Quote", quote, "customer") != profile["customer"]:
			return review("No unique quote for authorized customer")
		if len(samples) != 1:
			return {"status": "Needs samples", "reason": "One sample registration attachment is required"}

	if not auth:
		auth_name = _activate_structured_po(email, file, terms, profile, quote)
		if not auth_name:
			return review("New PO does not contain verified structured terms")
	else:
		auth_name = auth.name
		if file and auth.source_file != file.name and (not file.content_hash or file.content_hash
				!= frappe.db.get_value("File", auth.source_file, "content_hash")):
			return review("PO attachment differs from approved version")

	if registration:
		if auth and auth.status != "Active":
			return review("Blanket purchase order is not active")
		return {"status": "Registered", "authorization": auth_name}
	if auth and auth.kind == "Blanket":
		allowed = service_codes("\n".join(profile.get("services") or []))
		actual = set(frappe.get_all("NGS Quote Item", filters={"parent": quote, "parenttype": "NGS Quote"},
			pluck="service"))
		if not actual or not actual <= allowed:
			return review("Order services are outside the buyer's configured scope")
	return place_authorized_order(quote, profile["customer"], auth_name, samples[0].file_url,
		samples[0].name, notes=f"Verified purchase instruction: {email.name}",
		verified_email=(email, authenticated_sender))


def copy_registration(email, authenticated_sender, customer, file_id, url):
	"""Import only the registration from this verified message, never an arbitrary private URL."""
	from frappe.core.doctype.file.file import get_content_hash

	profile = _verified_profile(email, authenticated_sender)
	source = frappe.get_doc("File", file_id, for_update=True)
	if (
		profile["customer"] != customer or source.attached_to_doctype != "Communication"
		or source.attached_to_name != email.name or source.owner != email.owner
		or not source.is_private or source.file_url != url or not (url or "").startswith("/private/files/")
		or not SAMPLE_REGISTRATION.fullmatch(source.file_name or "")
		or not 0 < (source.file_size or 0) <= MAX_ATTACHMENT
	):
		frappe.throw(_("Invalid procurement registration attachment."), frappe.PermissionError)
	content = source.get_content(encodings=[])
	if len(content) != source.file_size or get_content_hash(content) != source.content_hash:
		frappe.throw(_("Registration attachment content has changed."))
	return frappe.get_doc({
		"doctype": "File", "file_name": source.file_name, "content": content, "is_private": 1,
	}).insert(ignore_permissions=True)


def _activate_structured_po(email, file, terms, profile, quote):
	services = set(terms.get("services") or [])
	if (not terms.get("kind") or terms.get("operation") != "new" or terms.get("currency") != "USD" or not terms.get("amount")
			or not terms.get("start") or not terms.get("end") or not services
			or not services <= set(profile.get("services") or [])
			or (terms["kind"] == "Standard" and not quote)):
		return None
	if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", terms[k]) for k in ("start", "end")):
		return None
	try:
		if date.fromisoformat(terms["start"]) > date.fromisoformat(terms["end"]):
			return None
	except ValueError:
		return None
	try:
		limit = money(profile.get("max_amount"))
		amount = money(terms["amount"])
	except frappe.ValidationError:
		frappe.clear_last_message()
		return None
	if not amount or amount > limit:
		return None
	staged = _stage(email, file, terms)
	doc = frappe.get_doc(AUTH, staged, for_update=True)
	if (doc.status == "Active" and doc.identity_key == identity_key(profile["issuer"], terms["po"])
			and doc.customer == profile["customer"] and doc.kind == terms["kind"] and (doc.quote or None) == quote):
		if doc.source_file == file.name or (file.content_hash
				and file.content_hash == frappe.db.get_value("File", doc.source_file, "content_hash")):
			return doc.name  # Another callback activated the same evidence after our first read.
	if doc.status != "Pending":
		return None  # An older callback cannot un-revoke authorization or replace a revision.
	doc.update({
		"status": "Active", "issuer": profile["issuer"], "customer": profile["customer"],
		"quote": quote if terms["kind"] == "Standard" else None, "currency": "USD",
		"ceiling": amount, "valid_from": terms["start"], "valid_until": terms["end"],
		"authorized_services": "\n".join(sorted(services)),
		"review_notes": f"Verified procurement gateway: {email.name}",
	})
	doc.save(ignore_permissions=True)
	return doc.name


@frappe.whitelist(methods=["POST"])
def receive_verified_purchase_email(communication, authenticated_sender):
	user = frappe.conf.get("ngs_procurement_gateway_user")
	if not user or frappe.session.user != user or user in ("Administrator", "Guest"):
		frappe.throw(_("Only the configured procurement gateway may attest a sender."), frappe.PermissionError)
	return apply_verified_purchase(frappe.get_doc("Communication", communication), authenticated_sender)
