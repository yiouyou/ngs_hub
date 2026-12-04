"""Exercise local raw MIME receipt and the trusted ingress callback without SMTP."""

from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.email.receive import InboundMail
from frappe.utils import add_days, today

from ngs_hub.api import procurement_mail as mail
from ngs_hub.api.purchase_authorization import AUTH, stage_purchase_email
from ngs_hub.ngs_hub.doctype.ngs_order import ngs_order


def run_local_simulation():
	if frappe.local.site != "v16.localhost" or not frappe.conf.get("mute_emails"):
		raise RuntimeError("Requires the muted local v16 site")
	key = uuid4().hex[:10]
	buyer = f"procurement-{key}@example.invalid"
	gateway = f"gateway-{key}@example.invalid"
	customer = f"PO-MIME-LAB-{key}"
	quote = f"QTE-MIME-{key}"
	number = f"000-{key}"
	user = frappe.session.user
	frappe.db.savepoint("ngs_po_mime")
	try:
		return _simulate(buyer, gateway, customer, quote, number, key)
	finally:
		frappe.set_user(user)
		frappe.db.rollback(save_point="ngs_po_mime")


def _simulate(buyer, gateway, customer, quote, number, key):
	inbox = "order@athenomics.com"
	account_name = frappe.db.get_value("Email Account", {"email_id": inbox}, "name")
	if account_name:
		account = frappe.get_doc("Email Account", account_name)
	else:
		account = frappe.get_doc({
			"doctype": "Email Account", "name": f"SIM-INBOX-{key}", "email_account_name": f"SIM-INBOX-{key}",
			"email_id": inbox, "enable_incoming": 0, "enable_outgoing": 0,
		})
		account.db_insert()

	for doctype, fields in (
		("User", {"name": gateway, "email": gateway, "enabled": 1, "first_name": "Synthetic gateway"}),
		("NGS Customer", {"name": customer, "full_name": "Synthetic MIME lab"}),
		("NGS Quote", {"name": quote, "customer": customer, "status": "Draft"}),
		("NGS Quote Item", {"name": f"ROW-MIME-{key}", "parent": quote, "parenttype": "NGS Quote",
			"parentfield": "items", "service": "WGS_30X", "project_type": "WGS", "sample_type": "DNA",
			"unit_price": 399, "amount": 399, "quantity": 1, "idx": 1}),
	):
		frappe.get_doc({"doctype": doctype, **fields}).db_insert()

	original = f"""<cXML><Request><OrderRequest>
	<OrderRequestHeader orderID="{number}" type="new"><Total><Money currency="USD">1000.00</Money></Total>
	<Extrinsic name="POType">Blanket</Extrinsic><Extrinsic name="ValidFrom">{today()}</Extrinsic>
	<Extrinsic name="ValidUntil">{add_days(today(), 30)}</Extrinsic></OrderRequestHeader>
	<ItemOut><ItemID><SupplierPartID>WGS_30X</SupplierPartID></ItemID></ItemOut>
	</OrderRequest></Request></cXML>""".encode()

	def receive(subject, body, label, attachment):
		message = EmailMessage()
		message["From"] = f"Simulated Procurement <{buyer}>"
		message["To"] = inbox
		message["Subject"] = subject
		message["Date"] = formatdate(usegmt=True)
		message["Message-ID"] = f"<{label}-{key}@example.invalid>"
		message.set_content(body)
		filename, subtype, payload = attachment
		message.add_attachment(payload, maintype="application", subtype=subtype, filename=filename)
		result = InboundMail(message.as_bytes(policy=SMTP), account, append_to="Communication").process()
		assert result.email_account == account.name
		assert result.sender == buyer
		return result

	profile = {"customer": customer, "issuer": f"SIM-BUYER-{key}", "max_amount": "2000", "services": ["WGS_30X"]}
	with (patch.dict(frappe.conf, {"ngs_procurement_gateway_user": gateway,
			"ngs_verified_purchase_senders": {buyer: profile}}),
		patch.object(frappe, "enqueue") as enqueue,
		patch.object(frappe, "sendmail") as sendmail,
		patch.object(ngs_order, "sync_ngs_order_to_sales_order"),
		patch.object(ngs_order, "sync_ngs_order_to_frappe_crm_deal")):
		registration = receive("New blanket purchase order", "For framework registration only.",
			"register", ("framework.xml", "xml", original))
		jobs = [call.kwargs for call in enqueue.call_args_list if call.args and call.args[0] == stage_purchase_email]
		assert len(jobs) == 1 and jobs[0]["enqueue_after_commit"]
		# Execute the captured after-commit intake job inline to keep test data rollbackable.
		authorization = stage_purchase_email(jobs[0]["file_name"])
		assert frappe.db.get_value(AUTH, authorization, "status") == "Pending"
		try:
			mail.receive_verified_purchase_email(registration.name, buyer)
		except frappe.PermissionError:
			pass
		else:
			raise AssertionError("An ordinary session was accepted as the trusted gateway")

		frappe.set_user(gateway)
		try:
			mail.receive_verified_purchase_email(registration.name, "not-the-buyer@example.invalid")
		except frappe.PermissionError:
			pass
		else:
			raise AssertionError("A sender mismatch was accepted")
		result = mail.receive_verified_purchase_email(registration.name, buyer)
		assert result == {"status": "Registered", "authorization": authorization}
		assert not frappe.db.get_value(AUTH, authorization, "used_amount")
		assert not frappe.db.get_value("NGS Quote", quote, "order")

		frappe.set_user("Administrator")
		instruction = receive(f"Placement - Quote Number: {quote}", f"PLACE ORDER | PO: {number}",
			"release", ("sample_registration.csv", "octet-stream", b"sample\nsynthetic-1\n"))
		frappe.set_user(gateway)
		order = mail.receive_verified_purchase_email(instruction.name, buyer)
		assert "name" in order, (order, frappe.get_all("File", filters={
			"attached_to_doctype": "Communication", "attached_to_name": instruction.name,
		}, pluck="file_name"))
		assert frappe.db.get_value("NGS Order", order["name"], "po_number") == number
		assert mail.receive_verified_purchase_email(instruction.name, buyer) == order
		assert frappe.db.get_value(AUTH, authorization, "used_amount") == 399
		sendmail.assert_not_called()
	return {"mime_receipt": True, "unverified_pending": True, "unauthorized_gateway_rejected": True,
		"sender_mismatch_rejected": True, "registered_without_commitment": True, "order_committed": "399.00",
		"replay_charged_once": True, "sent_mail": 0}
