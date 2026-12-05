"""Pure cXML serialization for the offline USD, standard-PO buyer profile."""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Context, Decimal, localcontext

from lxml import etree

MAX_DOCUMENT = 4 * 1024 * 1024
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
IDENTIFIER = re.compile(r"[\w.@:/+\-]{1,140}", re.ASCII)
NUMBER = re.compile(r"[0-9]{1,14}(?:\.[0-9]{1,9})?")
CENT = Decimal("0.01")


class CXMLValidationError(ValueError):
	pass


@dataclass(frozen=True)
class PurchaseLine:
	number: str
	part: str
	quantity: Decimal
	rate: Decimal
	uom: str


@dataclass(frozen=True)
class PurchaseOrder:
	payload: str
	number: str
	date: str
	buyer: str
	supplier: str
	total: Decimal
	lines: tuple[PurchaseLine, ...]


def _identifier(value):
	if not isinstance(value, str) or IDENTIFIER.fullmatch(value) is None:
		raise CXMLValidationError("Invalid cXML identifier")
	return value


def _decimal(value, *, scale=None, positive=False):
	if not NUMBER.fullmatch(str(value)):
		raise CXMLValidationError("Invalid cXML amount or quantity")
	number = Decimal(str(value))
	if (scale is not None and number != number.quantize(scale)) or (positive and not number):
		raise CXMLValidationError("Invalid cXML amount precision or quantity")
	return number


def _xml(content):
	if not isinstance(content, bytes) or not 0 < len(content) <= MAX_DOCUMENT:
		raise CXMLValidationError("Invalid cXML document size")
	try:
		root = etree.fromstring(content, etree.XMLParser(
			resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False,
		))
	except etree.XMLSyntaxError as error:
		raise CXMLValidationError("Malformed cXML document") from error
	if root.tag != "cXML" or next(root.iter(etree.Entity), None) is not None:
		raise CXMLValidationError("Expected cXML without custom entities")
	return root


def _one(node, path):
	matches = node.findall(path)
	if len(matches) != 1:
		raise CXMLValidationError(f"Expected one cXML {path}")
	return matches[0]


def _test_request(root, element):
	request = _one(root, "Request")
	if request.get("deploymentMode") != "test" or len(request) != 1:
		raise CXMLValidationError("Expected one cXML test request")
	return _one(request, element)


def _usd(node, path, *, scale=CENT):
	money = _one(node, path)
	if money.get("currency") != "USD":
		raise CXMLValidationError("Only USD is supported by the offline buyer profile")
	return _decimal(money.text, scale=scale)


def read_purchase_order(content):
	root = _xml(content)
	order = _test_request(root, "OrderRequest")
	header = _one(order, "OrderRequestHeader")
	if header.get("type") != "new":
		raise CXMLValidationError("Only new purchase orders are supported")
	try:
		order_date = datetime.fromisoformat(header.get("orderDate") or "")
	except ValueError as error:
		raise CXMLValidationError("Invalid cXML order date") from error
	if order_date.utcoffset() is None:
		raise CXMLValidationError("The cXML order date needs a time zone")
	lines = tuple(PurchaseLine(
		_identifier(row.get("lineNumber")), _identifier(_one(row, "ItemID/SupplierPartID").text),
		_decimal(row.get("quantity"), positive=True), _usd(row, "ItemDetail/UnitPrice/Money", scale=None),
		_identifier(_one(row, "ItemDetail/UnitOfMeasure").text),
	) for row in order.findall("ItemOut"))
	if not lines or len({line.number for line in lines}) != len(lines):
		raise CXMLValidationError("Purchase order line numbers must be present and unique")
	total = _usd(header, "Total/Money")
	with localcontext(Context(prec=64)):
		line_total = sum(line.quantity * line.rate for line in lines)
	if not total or line_total != total:
		raise CXMLValidationError("Purchase order lines do not reconcile to the total")
	return PurchaseOrder(_identifier(root.get("payloadID")), _identifier(header.get("orderID")),
		header.get("orderDate"), _identifier(_one(root, "Header/From/Credential/Identity").text),
		_identifier(_one(root, "Header/To/Credential/Identity").text), total, lines)


def _node(parent, name, text=None, **attributes):
	node = etree.SubElement(parent, name, attrib=attributes)
	node.text = text
	return node


def _money(parent, name, amount, *, exact=False):
	value = format(amount, "f" if exact else ".2f")
	_node(_node(parent, name), "Money", value, currency="USD")


def build_invoice(po, invoice_id, issue_date, payload, items, total, discount):
	"""Use the issued snapshot and require one unambiguous, matching PO line per item."""
	stamp = datetime.combine(date.fromisoformat(str(issue_date)), time.min, timezone.utc).isoformat()
	root = etree.Element("cXML", payloadID=_identifier(payload), timestamp=stamp)
	header = _node(root, "Header")
	for role, identity in (("From", po.supplier), ("To", po.buyer), ("Sender", po.supplier)):
		party = _node(header, role)
		_node(_node(party, "Credential", domain="NetworkID"), "Identity", identity)
		if role == "Sender":
			_node(party, "UserAgent", "NGS Hub Offline QA")
	request = _node(_node(root, "Request", deploymentMode="test"), "InvoiceDetailRequest")
	info = _node(request, "InvoiceDetailRequestHeader", invoiceID=_identifier(invoice_id), invoiceDate=stamp,
		operation="new", purpose="standard", invoiceOrigin="supplier")
	_node(info, "InvoiceDetailHeaderIndicator")
	_node(info, "InvoiceDetailLineIndicator")
	details = _node(request, "InvoiceDetailOrder")
	reference = _node(_node(details, "InvoiceDetailOrderInfo"), "OrderReference", orderID=po.number, orderDate=po.date)
	_node(reference, "DocumentReference", payloadID=po.payload)
	used = set()
	subtotal = Decimal(0)
	for idx, item in enumerate(items, 1):
		part, description, quantity, rate, amount = item
		matches = [line for line in po.lines if line.part == part]
		if len(matches) != 1 or matches[0].number in used:
			raise CXMLValidationError("Invoice item has no unique matching PO line")
		line = matches[0]
		used.add(line.number)
		quantity, rate, amount = _decimal(quantity, positive=True), _decimal(rate), _decimal(amount, scale=CENT)
		with localcontext(Context(prec=64)):
			extended = quantity * rate
		if quantity > line.quantity or rate > line.rate or extended != amount:
			raise CXMLValidationError("Invoice item does not fit the authorized PO line")
		row = _node(details, "InvoiceDetailServiceItem", invoiceLineNumber=str(idx), quantity=format(quantity, "f"))
		ref = _node(row, "InvoiceDetailServiceItemReference", lineNumber=line.number)
		_node(ref, "Description", description, **{XML_LANG: "en"})
		_money(row, "SubtotalAmount", amount)
		_node(row, "UnitOfMeasure", line.uom)
		_money(row, "UnitPrice", rate, exact=True)
		subtotal += amount
	total, discount = _decimal(total, scale=CENT, positive=True), _decimal(discount, scale=CENT)
	if not used or subtotal - discount != total or total > po.total:
		raise CXMLValidationError("Invoice total does not reconcile to the PO and discount")
	summary = _node(request, "InvoiceDetailSummary")
	_money(summary, "SubtotalAmount", subtotal)
	_money(summary, "Tax", Decimal(0))
	_node(summary.find("Tax"), "Description", "No tax", **{XML_LANG: "en"})
	_money(summary, "GrossAmount", subtotal)
	if discount:
		_money(summary, "InvoiceDetailDiscount", discount)
	_money(summary, "NetAmount", total)
	_money(summary, "DueAmount", total)
	return etree.tostring(root, encoding="UTF-8", xml_declaration=True)


def _status_code(node):
	code = _one(node, "Status").get("code") or ""
	if not re.fullmatch(r"[1-5][0-9]{2}", code):
		raise CXMLValidationError("Invalid cXML status code")
	return int(code)


def read_ack(content):
	return _status_code(_one(_xml(content), "Response"))


def read_invoice_status(content, *, po, submission, invoice_id):
	root = _xml(content)
	update = _test_request(root, "StatusUpdateRequest")
	for role, identity in (("From", po.buyer), ("Sender", po.buyer), ("To", po.supplier)):
		if _one(root, f"Header/{role}/Credential/Identity").text != identity:
			raise CXMLValidationError("Invoice update party does not match the simulated buyer")
	if _one(update, "DocumentReference").get("payloadID") != submission:
		raise CXMLValidationError("Invoice update does not match the submission payload")
	status = _one(update, "InvoiceStatus")
	if _one(status, "InvoiceIDInfo").get("invoiceID") != invoice_id:
		raise CXMLValidationError("Invoice update does not match the invoice number")
	code = _status_code(update)
	state = status.get("type")
	if state not in {"processing", "reconciled", "rejected", "canceled", "paying", "paid"}:
		raise CXMLValidationError("Unknown invoice status")
	if state != "rejected" and not 200 <= code < 300:
		raise CXMLValidationError("Invoice status and response code conflict")
	return _identifier(root.get("payloadID")), state
