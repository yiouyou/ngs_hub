"""Synthetic local integration coverage for the unlinked arrival queue."""

from unittest.mock import patch

import frappe
from frappe.utils import get_datetime

from ngs_hub.api import sample_intake as intake
from ngs_hub.api.test_phase2_intake_integration import _rejected, _require_local, _setup
from ngs_hub.ngs_hub.doctype.ngs_intake_arrival.ngs_intake_arrival import NGSIntakeArrival


def run_local_unlinked_intake():
	_require_local()
	actor = frappe.session.user
	frappe.db.savepoint("ngs_unlinked_intake_test")
	try:
		context, order, key = _setup(second_line=True)
		other, other_order, _ = _setup()
		line, sibling = (row.name for row in order.items)
		reference = f"CUSTODY-{key}"
		samples = [{"id": "R-1", "name": "Tube one", "return_requested": "Yes"}, {"id": "R-2"}]
		baseline = _counts(order.customer)
		staff = frappe.get_doc({"doctype": "User", "email": f"intake-staff-{key}@example.invalid",
			"first_name": "Intake QA", "user_type": "System User", "send_welcome_email": 0,
			"roles": [{"role": "NGS Internal Staff"}]}).insert(ignore_permissions=True).name

		frappe.set_user(staff)
		kwargs = {"mode": "Pickup", "customer": order.customer, "tracking_number": "TRACK-QA", "carrier": "Carrier QA"}
		arrival = intake.record_arrival(reference, samples, **kwargs)["name"]
		assert intake.record_arrival(reference, list(reversed(samples)), **kwargs) == {"name": arrival}
		_rejected(frappe.ValidationError, intake.record_arrival, reference, samples[1:], **kwargs)
		pending = frappe.get_doc(intake.ARRIVAL, arrival)
		assert pending.owner == staff and pending.status == "Unlinked"
		assert pending.has_permission("read") and not pending.has_permission("write")
		assert not pending.has_permission("delete") and not frappe.has_permission(intake.ARRIVAL, "create")
		pending.status = "Claimed"
		_rejected(frappe.PermissionError, pending.save)
		_rejected(frappe.PermissionError, intake.claim_arrival, arrival, other_order.name, other_order.items[0].name)
		_rejected(frappe.ValidationError, intake.claim_arrival, arrival, order.name, other_order.items[0].name)
		_rejected(frappe.DoesNotExistError, intake.claim_arrival, arrival, "MISSING-" + key, line)
		assert _counts(order.customer) == baseline and _counts(other["customer"]) == (0, 0, 0)

		frappe.set_user(context["email"])
		assert not frappe.has_permission(intake.ARRIVAL, "read")
		_rejected(frappe.PermissionError, frappe.get_doc(intake.ARRIVAL, arrival).check_permission, "read")
		_rejected(frappe.PermissionError, intake.record_arrival, reference, samples)
		_rejected(frappe.PermissionError, intake.claim_arrival, arrival, order.name, line)

		frappe.set_user(actor)
		frappe.get_doc({"doctype": "User Permission", "user": staff, "allow": "NGS Customer",
			"for_value": other["customer"], "apply_to_all_doctypes": 0,
			"applicable_for": "NGS Order"}).insert(ignore_permissions=True)
		frappe.set_user(staff)
		assert frappe.get_doc(intake.ARRIVAL, arrival).has_permission("read")
		_rejected(frappe.PermissionError, intake.claim_arrival, arrival, order.name, line)

		frappe.set_user(actor)
		frappe.db.set_value(intake.AUTH, order.purchase_authorization, "status", "Revoked")
		_rejected(frappe.ValidationError, intake.claim_arrival, arrival, order.name, line)
		_rejected(frappe.ValidationError, intake.confirm_receipt, order.name, line, reference, samples)
		assert _counts(order.customer) == baseline
		assert frappe.db.get_value(intake.ARRIVAL, arrival, "status") == "Unlinked"
		frappe.db.set_value(intake.AUTH, order.purchase_authorization, "status", "Active")
		_rejected(frappe.ValidationError, intake.confirm_receipt, order.name, sibling, reference, samples)
		assert _counts(order.customer) == baseline

		real_db_set = NGSIntakeArrival.db_set

		def fail_after_link(doc, *args, **kwargs):
			real_db_set(doc, *args, **kwargs)
			assert frappe.db.get_value(intake.ARRIVAL, doc.name, "status") == "Claimed"
			assert _counts(order.customer) == (1, 1, 2)
			frappe.throw("Synthetic failure after writing the claim")

		plan = ["R-1", "R-2", "R-3"]
		with patch.object(NGSIntakeArrival, "db_set", fail_after_link):
			_rejected(frappe.ValidationError, intake.claim_arrival, arrival, order.name, line, expected_samples=plan)
		assert _counts(order.customer) == baseline
		assert frappe.db.get_value(intake.ARRIVAL, arrival, ["status", "claimed_transfer"]) == ("Unlinked", None)

		# Claim as the same non-admin employee after removing the test Order restriction.
		permission = frappe.db.get_value("User Permission", {"user": staff, "applicable_for": "NGS Order"})
		frappe.delete_doc("User Permission", permission)
		frappe.set_user(staff)
		result = intake.claim_arrival(arrival, order.name, line, expected_samples=plan)
		claimed = frappe.get_doc(intake.ARRIVAL, arrival)
		transfer = frappe.get_doc(intake.TRANSFER, result["transfer"])
		assert not result["reused"] and _counts(order.customer) == (1, 1, 2)
		assert (claimed.status, claimed.claimed_by, claimed.claimed_order, claimed.claimed_order_item,
			claimed.claimed_transfer) == ("Claimed", staff, order.name, line, transfer.name)
		assert get_datetime(transfer.arrival_time) == get_datetime(claimed.received_at)
		assert (transfer.intake_batch_ref, transfer.mode, transfer.tracking_number, transfer.transportation_company) == (
			reference, "Pickup", "TRACK-QA", "Carrier QA")
		assert frappe.db.get_value(intake.SAMPLE, {"sample_transfer": transfer.name, "intake_sample_id": "R-1"},
			["sample_name", "intake_return_requested"]) == ("Tube one", "Yes")
		replay = intake.claim_arrival(arrival, order.name, line, expected_samples=list(reversed(plan)), class_type="DNAseq")
		assert replay == {**result, "reused": True}
		assert intake.record_arrival(reference, samples, **kwargs) == {"name": arrival}
		_rejected(frappe.ValidationError, intake.claim_arrival, arrival, order.name, sibling, expected_samples=plan)
		_rejected(frappe.ValidationError, intake.claim_arrival, arrival, order.name, line, expected_samples=plan[:2])

		_rejected(frappe.ValidationError, intake.confirm_receipt, order.name, sibling, reference, samples)
		assert _counts(order.customer) == (1, 1, 2)
		# Direct receipts must not leave a second, unclaimable entry in the queue.
		conflict = reference + "-DIRECT"
		intake.confirm_receipt(order.name, sibling, conflict, [{"id": "DIRECT-1"}])
		_rejected(frappe.ValidationError, intake.record_arrival, conflict, [{"id": "DIRECT-1"}])
		assert not frappe.db.exists(intake.ARRIVAL, {"shipment_reference": conflict})
		assert _counts(order.customer) == (2, 2, 3)
		return {"invalid_po_held": True, "access_restricted": True, "receipt_data_preserved": True,
			"claim_rollback": True, "claim_replay": True, "direct_receipt_conflict": True}
	finally:
		frappe.set_user(actor)
		frappe.db.rollback(save_point="ngs_unlinked_intake_test")


def _counts(customer):
	return tuple(frappe.db.count(doctype, {"customer": customer})
		for doctype in (intake.PROJECT, intake.TRANSFER, intake.SAMPLE))
