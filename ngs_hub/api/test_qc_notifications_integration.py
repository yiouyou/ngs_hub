"""Exercise the real Email Queue with no transport and a rolled-back local fixture."""

from email import message_from_string, policy
from unittest.mock import patch

import frappe
from frappe.email.doctype.email_account.email_account import EmailAccount
from frappe.email.doctype.email_queue.email_queue import EmailQueue

from ngs_hub.api import portal, project_qc, qc_notifications
from ngs_hub.api.test_phase2_intake_integration import _qc, _receive, _rejected, _require_local, _setup


def _notice(library):
	return frappe.db.get_value(qc_notifications.NOTICE, {"library_name": library},
		["name", "status", "email_queue", "last_error"], as_dict=True)


def _queue_count(library):
	notice = _notice(library)
	return frappe.db.count("Email Queue", {"reference_doctype": qc_notifications.NOTICE,
		"reference_name": notice.name}) if notice else 0


def run_local_simulation():
	_require_local()
	actor = frappe.session.user
	frappe.set_user("Administrator")
	frappe.db.savepoint("qc_notification_smoke")
	try:
		context, order, key = _setup(queue_mail=True)
		first = _receive(order, f"Batch A & {key}", [1, 2])
		second = _receive(order, f"Batch B {key}", [3, 4, 5])
		project = first["project"]
		historical = _qc(context, first, first["samples"][0], key)
		project_qc.publish_library_qc("dna", historical)
		assert not _notice(historical)
		new = {code: _qc(context, receipt, sample, key, library_type=code, report=code == "dna")
			for (code, receipt, sample) in (
				("dna", first, first["samples"][0]), ("rna", first, first["samples"][1]),
				("singlecell", second, second["samples"][0]), ("meta", second, second["samples"][1]),
			)}
		failed = _qc(context, second, second["samples"][1], key, state="FAIL")
		draft = _qc(context, first, first["samples"][1], key, submitted=False)
		stale = _qc(context, second, second["samples"][2], key)
		original_sendmail = frappe.sendmail
		account = frappe.get_doc({"doctype": "Email Account", "name": "NGS QC mock account",
			"email_id": "qc-mock@example.invalid", "enable_outgoing": 1})
		attempts = []

		def queue_without_sending(**mail):
			assert mail["recipients"] == [context["email"]]
			assert mail["delayed"] and mail["now"] is False and not mail.get("attachments")
			assert mail["reference_doctype"] == qc_notifications.NOTICE
			reference = frappe.db.get_value(qc_notifications.NOTICE, mail["reference_name"], "library_name")
			queue = original_sendmail(**mail)
			assert queue
			attempts.append(reference)
			if reference == new["meta"] and attempts.count(reference) == 1:
				raise RuntimeError("Synthetic failure after inserting the queue record")
			return queue

		with (patch.object(frappe, "are_emails_muted", return_value=False),
			patch.object(EmailAccount, "find_outgoing", return_value=account),
			patch.object(EmailQueue, "send", side_effect=AssertionError("No transport allowed")) as transport,
			patch.object(frappe, "sendmail", side_effect=queue_without_sending)):
			for code, library in new.items():
				assert not _notice(library)
				release = project_qc.publish_library_qc(code, library)
				assert project_qc.publish_library_qc(code, library) == release
				assert frappe.db.count(qc_notifications.NOTICE, {"library_name": library}) == 1
				assert _notice(library).status == "Pending"
				assert _queue_count(library) == 0
			_rejected(frappe.ValidationError, project_qc.publish_library_qc, "dna", draft)
			project_qc.publish_library_qc("dna", failed)
			project_qc.publish_library_qc("dna", stale)
			assert not _notice(failed) and not _notice(draft)
			frappe.db.set_value("NGS Sample Info", second["samples"][2], "customer", "Changed customer")

			with patch.object(frappe, "are_emails_muted", return_value=True):
				assert qc_notifications.queue_pending_notices() == 0
				assert not attempts

			assert qc_notifications.queue_pending_notices() == 3
			assert _notice(stale).status == "Skipped" and _queue_count(stale) == 0
			assert _notice(new["meta"]).status == "Pending" and _queue_count(new["meta"]) == 0
			assert "will retry" in _notice(new["meta"]).last_error
			frappe.set_user(context["email"])
			view = next(row for row in portal.get_portal_context(project)["projects"] if row["name"] == project)
			assert view["published_libraries"] == 6
			assert all(library in str(view) for library in [historical, failed, *new.values()])
			assert stale not in str(view) and draft not in str(view)
			frappe.set_user("Administrator")
			assert qc_notifications.queue_pending_notices() == 1
			assert qc_notifications.queue_pending_notices() == 0
			transport.assert_not_called()

		for code, library in new.items():
			row = _notice(library)
			assert row.status == "Queued" and not row.last_error and _queue_count(library) == 1
			queue = frappe.get_doc("Email Queue", row.email_queue)
			assert (queue.reference_doctype, queue.reference_name) == (qc_notifications.NOTICE, row.name)
			assert [item.recipient for item in queue.recipients] == [context["email"]]
			msg = message_from_string(queue.message, policy=policy.default)
			body = msg.get_body(preferencelist=("html",)).get_content()
			batch = f"Batch A &amp; {key}" if code in ("dna", "rna") else f"Batch B {key}"
			sample = f"S-{list(new).index(code) + 1}"
			assert all(item in body for item in (library, sample, batch, project, "tab=projects&amp;project="))
			assert all(other not in body for other in [historical, failed, *[v for v in new.values() if v != library]])
			assert "/private/files/" not in body and project_qc.download_library_qc.__name__ not in body
			assert not list(msg.iter_attachments())
		assert attempts.count(new["meta"]) == 2 and len(attempts) == 5

		safe_queue = frappe.get_doc("Email Queue", _notice(new["rna"]).email_queue)
		stale_queue_name = _notice(new["dna"]).email_queue
		with (patch.object(frappe, "are_emails_muted", return_value=False),
			patch.object(EmailQueue, "send", autospec=True) as native_send):
			safe_queue.send()
			native_send.assert_called_once_with(safe_queue)
			native_send.reset_mock()
			frappe.db.set_value("NGS Customer", context["customer"], "email", f"new-after-queue-{key}@example.invalid")
			frappe.get_doc("Email Queue", stale_queue_name).send()
			assert _notice(new["dna"]).status == "Skipped"
			assert frappe.db.get_value("Email Queue", stale_queue_name, "status") == "Error"
			frappe.db.set_value("NGS Customer", context["customer"], "email", context["email"])
			frappe.get_doc("Email Queue", stale_queue_name).send(force_send=True)
			native_send.assert_not_called()

		frappe.db.set_value("NGS Project", project, "modified", "2000-01-01", update_modified=False)
		for i in range(20):
			frappe.get_doc({"doctype": "NGS Project", "name": f"QC-RECENT-{key}-{i}",
				"customer": context["customer"], "class_type": "DNAseq"}).db_insert()
		other, other_order, _ = _setup(queue_mail=True)
		other_receipt = _receive(other_order, f"Cross-customer {key}", [1])
		other_project = other_receipt["project"]
		address_changed = _qc(other, other_receipt, other_receipt["samples"][0], key)
		with (patch.object(frappe, "are_emails_muted", return_value=False),
			patch.object(frappe, "sendmail", side_effect=AssertionError("No unverified recipient allowed")) as send):
			project_qc.publish_library_qc("dna", address_changed)
			assert _notice(address_changed).status == "Pending"
			frappe.db.set_value("NGS Customer", other["customer"], "email", f"changed-{key}@example.invalid")
			assert qc_notifications.queue_pending_notices() == 0
			assert _notice(address_changed).status == "Skipped"
			frappe.db.set_value("NGS Customer", other["customer"], "email", context["email"])
			ambiguous = _qc(other, other_receipt, other_receipt["samples"][0], key)
			project_qc.publish_library_qc("dna", ambiguous)
			assert _notice(ambiguous).status == "Skipped"
			assert qc_notifications.queue_pending_notices() == 0
			send.assert_not_called()
		frappe.db.set_value("NGS Customer", other["customer"], "email", other["email"])
		frappe.set_user(context["email"])
		assert project not in {row["name"] for row in portal.get_portal_context()["projects"]}
		assert project in {row["name"] for row in portal.get_portal_context(project)["projects"]}
		assert other_project not in {row["name"] for row in portal.get_portal_context(other_project)["projects"]}
		assert not frappe.has_permission(qc_notifications.NOTICE, "read")
		return {"library_types": len(new), "queued_once": True, "failure_did_not_hide_web_qc": True,
			"retry_rolled_back_partial_queue": True, "mute_guard": True, "changed_ownership_blocked": True,
			"changed_or_ambiguous_recipient_blocked": True, "post_queue_change_and_forced_retry_blocked": True,
			"historical_and_fail_web_only": True, "older_project_link": True,
			"cross_customer_project_blocked": True, "real_transports": 0}
	finally:
		frappe.set_user(actor)
		frappe.db.rollback(save_point="qc_notification_smoke")
