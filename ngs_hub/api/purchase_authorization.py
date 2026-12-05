"""Purchase authorization, independent of quotes and payment allocation."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from hashlib import sha256

import frappe
from frappe import _
from frappe.utils import getdate, today

from ngs_hub.api.order_pricing import customer_discount, order_total

AUTH = "NGS Purchase Authorization"
ORDER = "NGS Order"
CENT = Decimal("0.01")
PO_EXTENSIONS = (".pdf", ".xml", ".cxml")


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


def checked_private_file(url):
	name = frappe.db.get_value("File", {
		"file_url": url, "owner": frappe.session.user, "is_private": 1,
		"attached_to_doctype": ("is", "not set"),
	}, "name") if url and isinstance(url, str) and url.startswith("/private/files/") else None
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


def stage_uploaded_po(customer, quote, url, kind="Standard"):
	if kind not in ("Standard", "Blanket"):
		frappe.throw(_("Unsupported purchase order type."))
	file = checked_private_file(url)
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
	if not _is_portal_original(auth, file):
		file.check_permission("read")
	content = file.get_content()
	frappe.local.response.filename = file.file_name
	frappe.local.response.filecontent = content.encode("utf-8") if isinstance(content, str) else content
	frappe.local.response.type = "download"


def available_authorizations(customer):
	records = frappe.get_all(AUTH, filters={
		"customer": customer, "status": "Active", "valid_from": ("<=", today()),
		"valid_until": (">=", today()), "currency": "USD",
	}, fields=["name", "kind", "po_number", "quote", "valid_until", "ceiling", "used_amount", "authorized_services"])
	return [{
		"name": row.name, "kind": row.kind, "po_number": row.po_number, "quote": row.quote,
		"available": str(money(row.ceiling) - money(row.used_amount)), "valid_until": row.valid_until,
		"services": sorted(service_codes(row.authorized_services)),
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
