"""Purchase authorization, independent of quotes and payment allocation."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from hashlib import sha256

import frappe
from frappe import _
from frappe.utils import getdate, today

from ngs_hub.api.order_pricing import customer_discount, order_total

AUTH = "NGS Purchase Authorization"
SUBMISSION = "NGS PO Submission"
ORDER = "NGS Order"
CENT = Decimal("0.01")
PO_EXTENSIONS = (".pdf", ".xml", ".cxml")
REGISTRATION_EXTENSIONS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".txt")


def money(value):
	try:
		amount = Decimal(str(value or 0))
		if not amount.is_finite() or amount < 0:
			raise ValueError
		return amount.quantize(CENT, rounding=ROUND_HALF_UP)
	except (InvalidOperation, ValueError):
		frappe.throw(_("PO amounts must be finite and nonnegative."))


def identity_key(issuer, number):
	return fingerprint(issuer.strip().casefold(), number.strip().casefold())


def fingerprint(*values):
	return sha256("\0".join(values).encode()).hexdigest()


def service_codes(text):
	return {code.strip() for code in (text or "").splitlines() if code.strip()}


def check_use(auth, customer, quote, items, requested, previous=0, on_date=None, order_name=None):
	if auth.customer != customer:
		frappe.throw(_("This PO is not authorized for the customer."), frappe.PermissionError)
	date = getdate(on_date or today())
	if (auth.status != "Active" or auth.currency != "USD" or not auth.valid_from
			or not auth.valid_until or not getdate(auth.valid_from) <= date <= getdate(auth.valid_until)):
		frappe.throw(_("The purchase authorization is not active for this date and currency."))
	if any(item.get("shipment_charge_ref") for item in items):
		from ngs_hub.api.shipments import verify_charge_rows

		items = verify_charge_rows(order_name, customer, items)
	if auth.kind == "Standard":
		if auth.quote != quote:
			frappe.throw(_("This PO is authorized for a different quote."))
		if auth.authorized_services and any(item.get("service") not in service_codes(auth.authorized_services)
				for item in items):
			frappe.throw(_("At least one service is outside the standard PO scope."))
	elif auth.kind == "Blanket":
		allowed = service_codes(auth.authorized_services)
		if not items or any(item.get("service") not in allowed for item in items):
			frappe.throw(_("At least one service is outside the blanket PO scope."))
	else:
		frappe.throw(_("Invalid purchase authorization type."))
	amount, used, ceiling = money(requested), money(auth.used_amount), money(auth.ceiling)
	previous = money(previous)
	if previous > used:
		frappe.throw(_("PO commitments are inconsistent; contact an administrator."))
	limit = money(auth.per_order_limit)
	if amount <= 0 or (limit and amount > limit) or used - previous + amount > ceiling:
		frappe.throw(_("The order exceeds the available PO authorization or per-order limit."))
	return used - previous + amount


def checked_private_file(url, file_id=None):
	filters = {
		"file_url": url, "owner": frappe.session.user, "is_private": 1,
		"attached_to_doctype": ("is", "not set"),
	}
	if file_id is not None:
		if not isinstance(file_id, str) or not file_id:
			frappe.throw(_("Invalid upload reference."), frappe.PermissionError)
		filters["name"] = file_id
	name = frappe.db.get_value("File", filters, "name") if isinstance(url, str) and url.startswith("/private/files/") else None
	if not name:
		frappe.throw(_("Upload a new private file from this account."), frappe.PermissionError)
	return name


def queue_purchase_attachment(doc, method=None):
	if (doc.is_private and doc.attached_to_doctype == "Communication" and doc.attached_to_name
			and (doc.file_name or "").lower().endswith((".pdf", ".xml", ".cxml"))):
		frappe.enqueue(stage_purchase_email, file_name=doc.name, enqueue_after_commit=True)


def stage_purchase_email(file_name):
	from ngs_hub.api.procurement_mail import is_purchase_mail, stage_candidate

	file = frappe.get_doc("File", file_name)
	if not file.is_private or file.attached_to_doctype != "Communication":
		return
	email = frappe.get_doc("Communication", file.attached_to_name)
	if not is_purchase_mail(email):
		return
	return stage_candidate(email, file)


def stage_uploaded_po(customer, quote, url, kind="Standard", file_id=None):
	if kind not in ("Standard", "Blanket"):
		frappe.throw(_("Unsupported purchase order type."))
	file = checked_private_file(url, file_id)
	if frappe.db.exists(SUBMISSION, {"registration": file}):
		frappe.throw(_("A saved registration cannot be used as a PO original."))
	if not frappe.db.get_value("File", file, "file_name").lower().endswith(PO_EXTENSIONS):
		frappe.throw(_("Upload a PDF or XML purchase order."))
	content_hash = frappe.db.get_value("File", file, "content_hash") or file
	key = _portal_source_key(kind, customer, quote, content_hash)
	return stage_intake(kind, file, key, customer=customer, quote=quote if kind == "Standard" else None)


def stage_intake(kind, file, key, **values):
	existing = frappe.db.get_value(AUTH, {"source_key": key}, "name")
	if existing:
		return existing
	frappe.db.savepoint("ngs_po_intake")
	try:
		doc = frappe.get_doc({
			"doctype": AUTH, "kind": kind, "status": "Pending",
			"source_file": file, "source_key": key, **values,
		})
		doc.flags.from_po_intake = True
		return doc.insert(ignore_permissions=True).name
	except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
		frappe.db.rollback(save_point="ngs_po_intake")
		return frappe.db.get_value(AUTH, {"source_key": key}, "name", for_update=True)


def _portal_source_key(kind, customer, quote, content_hash):
	return fingerprint("upload", kind, customer, (quote or "") if kind == "Standard" else "", content_hash)


def _is_portal_original(auth, file):
	# A writable File link alone does not authorize reading its contents.
	return (
		auth.customer and auth.source_key and not auth.source_email and not file.attached_to_doctype
		and file.content_hash and file.owner == frappe.db.get_value("NGS Customer", auth.customer, "email")
		and auth.source_key == _portal_source_key(auth.kind, auth.customer, auth.quote, file.content_hash)
	)


@frappe.whitelist(methods=["GET"])
def download_po_original(authorization: str):
	from frappe.core.doctype.file.file import get_content_hash
	from ngs_hub.api.procurement_mail import is_mail_original

	if not {"NGS Internal Staff", "System Manager"}.intersection(frappe.get_roles()):
		frappe.throw(_("PO original unavailable."), frappe.PermissionError)
	auth = frappe.get_doc(AUTH, authorization)
	auth.check_permission("read")
	if not auth.source_file:
		frappe.throw(_("PO original unavailable."), frappe.PermissionError)
	file = frappe.get_doc("File", auth.source_file)
	if not (file.is_private and (file.file_url or "").startswith("/private/files/")
		and (file.file_name or "").lower().endswith(PO_EXTENSIONS)):
		frappe.throw(_("PO original unavailable."), frappe.PermissionError)
	if not (_is_portal_original(auth, file) or is_mail_original(auth, file)):
		file.check_permission("read")
	content = file.get_content(encodings=[])
	if file.content_hash and get_content_hash(content) != file.content_hash:
		frappe.throw(_("PO original unavailable."), frappe.PermissionError)
	frappe.local.response.filename = file.file_name
	frappe.local.response.filecontent = content
	frappe.local.response.type = "download"


def registration_file(url=None, *, saved_id=None, file_id=None):
	name = saved_id or checked_private_file(url, file_id)
	file = frappe.db.get_value("File", {"name": name, "is_private": 1, "owner": frappe.session.user,
		"attached_to_doctype": ("is", "not set")}, ["name", "file_name", "file_url", "file_size"], as_dict=True,
		for_update=True)
	if not file or not (file.file_url or "").startswith("/private/files/") or (url and file.file_url != url):
		frappe.throw(_("Upload a new private registration form from this account."), frappe.PermissionError)
	if frappe.db.exists(AUTH, {"source_file": name}):
		frappe.throw(_("A PO original cannot be used as a registration form."))
	if not file.file_size or not file.file_name.lower().endswith(REGISTRATION_EXTENSIONS):
		frappe.throw(_("Upload a nonempty registration form in a supported format."))
	return file


def check_registration_scope(file_id, quote, authorization):
	link = frappe.db.get_value(SUBMISSION, {"registration": file_id}, ["quote", "authorization"], as_dict=True)
	if link and (link.quote != quote or link.authorization != authorization):
		frappe.throw(_("Upload a separate registration for this quote and PO."), frappe.PermissionError)


def submission_filters(customer, quote, authorization):
	return {"customer": customer, "quote": quote, "authorization": authorization, "owner": frappe.session.user}


def submit_portal_po(customer, quote, payload):
	# create_order holds the quote lock. Do not replace a saved form on a replay.
	url = payload.get("sample_registration_form")
	form = registration_file(url, file_id=payload.get("registration_id")) if url else None
	if form and url == payload["po_file"]:
		frappe.throw(_("Select separate files for the PO and the registration form."))
	kind = payload.get("purchase_document_kind") or "Standard"
	name = stage_uploaded_po(customer, quote, payload["po_file"], kind, payload.get("po_file_id"))
	if form:
		check_registration_scope(form.name, quote, name)
	auth = frappe.db.get_value(AUTH, name, ["status", "customer", "kind", "quote"], as_dict=True, for_update=True)
	if not auth or auth.customer != customer or auth.kind != kind or (kind == "Standard" and auth.quote != quote):
		frappe.throw(_("This PO cannot be used for this quote."), frappe.PermissionError)
	if auth.status != "Pending":
		frappe.throw(_("This PO was already reviewed. Refresh and select an approved PO or contact support."))
	filters = submission_filters(customer, quote, name)
	saved = frappe.db.get_value(SUBMISSION, filters, ["name", "registration"], as_dict=True, for_update=True)
	if not saved:
		frappe.get_doc({
			"doctype": SUBMISSION, **filters, "registration": form.name if form else None,
			"notes": payload.get("notes"),
		}).insert(ignore_permissions=True)
	elif form and not saved.registration:
		frappe.db.set_value(SUBMISSION, saved.name, "registration", form.name)
	stored = saved.registration if saved and saved.registration else (form.name if form else None)
	return {
		"status": "PO pending verification", "authorization": name,
		"existing": bool(saved), "registration": frappe.db.get_value("File", {
			"name": stored, "owner": frappe.session.user, "is_private": 1,
			"attached_to_doctype": ("is", "not set"),
		}, "file_name") if stored else None,
	}


def saved_registration(customer, quote, authorization):
	file = frappe.db.get_value(SUBMISSION, submission_filters(customer, quote, authorization), "registration")
	if not file:
		frappe.throw(_("Upload the sample registration form before placing an order."))
	return registration_file(saved_id=file)


def portal_reviews(customer, quotes):
	# Include pending standard uploads that predate submission tracking. Never return original files or staff notes.
	if not quotes:
		return []
	names = [q.name for q in quotes]
	drafts = frappe.get_all(SUBMISSION, filters={"customer": customer, "owner": frappe.session.user,
		"quote": ("in", names)}, fields=["quote", "authorization", "registration", "notes"])
	auths = frappe.get_all(AUTH, filters={"customer": customer}, or_filters={
		"quote": ("in", names), "name": ("in", [d.authorization for d in drafts] or [""])},
		fields=["name", "kind", "quote", "status", "owner"], order_by="creation desc")
	files = {row.name: row.file_name for row in frappe.get_all("File", filters={
		"name": ("in", [d.registration for d in drafts if d.registration] or [""]),
		"owner": frappe.session.user, "is_private": 1, "attached_to_doctype": ("is", "not set"),
	}, fields=["name", "file_name"])}
	result = []
	for auth in auths:
		related = [d for d in drafts if d.authorization == auth.name and
			(auth.kind == "Blanket" or d.quote == auth.quote)]
		if not related and auth.kind == "Standard" and auth.owner == frappe.session.user and auth.quote in names:
			related = [frappe._dict(quote=auth.quote)]
		for draft in related:
			result.append({"authorization": auth.name, "quote": draft.quote, "kind": auth.kind,
				"status": auth.status, "registration": files.get(draft.registration), "notes": draft.notes})
	return result


def available_authorizations(customer):
	records = frappe.get_all(AUTH, filters={
		"customer": customer, "status": "Active", "valid_from": ("<=", today()),
		"valid_until": (">=", today()), "currency": "USD",
	}, fields=["name", "kind", "po_number", "quote", "valid_until", "ceiling", "used_amount", "authorized_services", "per_order_limit"])
	return [{
		"name": row.name, "kind": row.kind, "po_number": row.po_number, "quote": row.quote,
		"available": str(money(row.ceiling) - money(row.used_amount)), "valid_until": row.valid_until,
		"services": sorted(service_codes(row.authorized_services)),
		"per_order_limit": row.per_order_limit,
	} for row in records if money(row.ceiling) > money(row.used_amount)]


def reserve(order, previous):
	if previous and not previous.get("purchase_authorization"):
		if order.purchase_authorization:
			frappe.throw(_("Use the purchase authorization workflow for new orders."))
		return  # Do not retroactively migrate or charge legacy orders.
	if previous and any(order.get(field) != previous.get(field) for field in
		("purchase_authorization", "quote", "customer", "po_number", "po_file", "no_po_available")):
		frappe.throw(_("An order's purchase authorization cannot be reassigned."))
	if not order.purchase_authorization or not order.quote:
		frappe.throw(_("An approved PO and a quote are required to create an order."))
	if not previous:
		quote = frappe.db.get_value("NGS Quote", order.quote, ["status", "order"], as_dict=True, for_update=True)
		if not quote or quote.order or quote.status not in ("Draft", "Confirmed"):
			frappe.throw(_("This quote has already been used or cannot be converted."))
		if order.status == "Cancelled":
			frappe.throw(_("A new order cannot start in Cancelled status."))

	old_amount = money(previous.get("po_commitment") if previous else 0)
	items = order.get("items")
	total = money(order_total(order))
	if order.status == "Cancelled":
		release(order, previous)
		return
	if previous and previous.status == "Cancelled":
		frappe.throw(_("A cancelled order cannot be reopened."))
	if previous and total == old_amount and customer_discount(order) == customer_discount(previous) and (
		[(item.get("service"), item.get("quantity")) for item in items]
		== [(item.get("service"), item.get("quantity")) for item in previous.get("items")]
	):
		order.po_commitment = old_amount
		return

	auth = frappe.db.get_value(AUTH, order.purchase_authorization, "*", as_dict=True, for_update=True)
	if not auth:
		frappe.throw(_("Purchase authorization was not found."))
	balance = check_use(auth, order.customer, order.quote, items, total, previous=old_amount, order_name=order.name)
	order.po_number = auth.po_number
	order.po_file = None
	order.no_po_available = 0
	order.po_commitment = total
	frappe.db.set_value(AUTH, auth.name, "used_amount", balance, update_modified=False)


def release(order, previous):
	if not previous or not previous.get("purchase_authorization"):
		return
	if frappe.db.exists("NGS Invoice", {"active_order": order.name}):
		frappe.throw(_("Void the active invoice before releasing this PO commitment."))
	amount = money(previous.get("po_commitment"))
	if amount:
		auth = frappe.db.get_value(AUTH, order.purchase_authorization, ["name", "used_amount"],
			as_dict=True, for_update=True)
		if not auth or money(auth.used_amount) < amount:
			frappe.throw(_("PO commitments are inconsistent; contact an administrator."))
		frappe.db.set_value(AUTH, auth.name, "used_amount", money(auth.used_amount) - amount, update_modified=False)
	order.po_commitment = 0
