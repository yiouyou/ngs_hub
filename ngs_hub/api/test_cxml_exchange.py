import unittest
from pathlib import Path
from string import Template

from lxml import etree

from ngs_hub.api import cxml_exchange as cxml

FIXTURES = Path(__file__).with_name("cxml_fixtures")


def fixture(name, **values):
	return Template((FIXTURES / name).read_text(encoding="utf-8")).substitute(values).encode()


def ack(code):
	return f'<cXML><Response><Status code="{code}" text="Offline"/></Response></cXML>'.encode()


class TestCXMLExchange(unittest.TestCase):
	def setUp(self):
		self.original = fixture("purchase_order.xml", key="QA", quote="QTE-QA", start="2026-01-01", end="2026-01-31")
		self.po = cxml.read_purchase_order(self.original)

	def test_service_invoice_references_and_discount(self):
		data = cxml.build_invoice(self.po, "INV-00001", "2026-01-10", "invoice.qa@example.invalid",
			[("WGS_30X", "Research <institution> & service", "1", "399", "399")], "349.00", "50.00")
		root = etree.fromstring(data)
		body = root.find("Request/InvoiceDetailRequest")
		reference = body.find("InvoiceDetailOrder/InvoiceDetailOrderInfo/OrderReference")
		self.assertEqual((reference.get("orderID"), reference.find("DocumentReference").get("payloadID")),
			("PO-QA", "po.QA@buyer.example.invalid"))
		line = body.find("InvoiceDetailOrder/InvoiceDetailServiceItem")
		self.assertEqual((line.get("invoiceLineNumber"), line.find("InvoiceDetailServiceItemReference").get("lineNumber")),
			("1", "10"))
		self.assertIn(b"Research &lt;institution&gt; &amp; service", data)
		summary = body.find("InvoiceDetailSummary")
		self.assertEqual([summary.findtext(f"{tag}/Money") for tag in
			("SubtotalAmount", "InvoiceDetailDiscount", "NetAmount", "DueAmount")], ["399.00", "50.00", "349.00", "349.00"])

	def test_invalid_purchase_orders_do_not_parse(self):
		for invalid in (
			self.original.replace(b'deploymentMode="test"', b'deploymentMode="production"'),
			self.original.replace(b'type="new"', b'type="update"'),
			self.original.replace(b'currency="USD"', b'currency="EUR"', 1),
			self.original.replace(b"399.00", b"499.00", 1),
			self.original.replace(b'lineNumber="10"', b''),
			self.original.replace(b"12:00:00Z", b"12:00:00"),
			b"not XML", b" " * (cxml.MAX_DOCUMENT + 1),
		):
			with self.subTest(size=len(invalid)), self.assertRaises(cxml.CXMLValidationError):
				cxml.read_purchase_order(invalid)

	def test_ignores_external_dtd_but_rejects_entity_content(self):
		decl, xml = self.original.split(b"\n", 1)
		doctype = b'<!DOCTYPE cXML SYSTEM "https://example.invalid/cXML.dtd">\n'
		self.assertEqual(cxml.read_purchase_order(decl + doctype + xml), self.po)
		internal = b'<!DOCTYPE cXML [<!ENTITY value "WGS_30X">]>\n'
		with self.assertRaises(cxml.CXMLValidationError):
			cxml.read_purchase_order(decl + internal + xml.replace(b"WGS_30X", b"&value;"))

	def test_invoice_mismatch_and_overcharge_fail_closed(self):
		for part, quantity, rate, amount, total, discount in (
			("OTHER", "1", "399", "399", "399", "0"),
			("WGS_30X", "2", "200", "400", "399", "1"),
			("WGS_30X", "1", "401", "401", "399", "2"),
			("WGS_30X", "1", "399", "399", "399", "1"),
			("WGS_30X", "1", "399", "398.999", "398.999", "0"),
			("WGS_30X", "NaN", "1", "1", "1", "0"),
		):
			with self.subTest(part=part, quantity=quantity, rate=rate), self.assertRaises(cxml.CXMLValidationError):
				cxml.build_invoice(self.po, "INV-01", "2026-01-10", "payload@example.invalid",
					[(part, "Offline test", quantity, rate, amount)], total, discount)

	def test_subcent_difference_is_not_rounded_away(self):
		altered = self.original.replace(b'quantity="1"', b'quantity="1000000.000000001"')
		altered = altered.replace(b"399.00", b"1000000000000.00", 1).replace(b"399.00", b"999999.999999999", 1)
		with self.assertRaises(cxml.CXMLValidationError):
			cxml.read_purchase_order(altered)

	def test_protocol_ack_and_business_status_are_separate(self):
		self.assertEqual(cxml.read_ack(ack(200)), 200)
		self.assertEqual(cxml.read_ack(ack(460)), 460)
		with self.assertRaises(cxml.CXMLValidationError):
			cxml.read_ack(ack(999))
		data = fixture("status_update.xml", day="2026-01-10", receipt="reply@example.invalid",
			payload="sent-1@example.invalid", state="reconciled", invoice="INV-01")
		params = {"po": self.po, "submission": "sent-1@example.invalid", "invoice_id": "INV-01"}
		self.assertEqual(cxml.read_invoice_status(data, **params), ("reply@example.invalid", "reconciled"))
		for altered in (data.replace(b"sent-1", b"sent-2"), data.replace(b"INV-01", b"INV-02"),
				data.replace(b"buyer@example.invalid", b"unknown@example.invalid"),
				data.replace(b"reconciled", b"unknown"), data.replace(b'code="200"', b'code="460"')):
			with self.assertRaises(cxml.CXMLValidationError):
				cxml.read_invoice_status(altered, **params)
		with self.assertRaises(cxml.CXMLValidationError):
			cxml.read_ack(data)


def run_unit_tests():
	results = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(TestCXMLExchange))
	if not results.wasSuccessful():
		raise AssertionError("Offline cXML unit tests failed")
	return {"cxml_unit_tests": results.testsRun}
