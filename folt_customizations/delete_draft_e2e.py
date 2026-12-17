"""End-to-end check of deleting a draft from /folt (spa.delete, spa.DELETABLE_DRAFTS).

Covers both doctypes on the list -- the attendance register and the activity requisition.

What this proves:

  - the person who raised a register can delete it while it is still a Draft, and the screen
    says so (Doc.deletable) -- although the Employee role holds no delete permission
  - its attachment (the signed sheet) goes with it, and a Deleted Document copy is kept
  - somebody else -- here the Head of Programs, who can read and edit registers -- cannot, and is
    told who can (PermissionError, so the BFF answers 403)
  - a register sent on to Pending Verification is still docstatus 0 but can NOT be deleted
  - a stale `modified` is refused like any other write
  - the same for an activity requisition: its author deletes the Draft, the Head of Programs
    cannot, one sent on to Pending Head of Programs cannot be, and one RETURNED for revision
    (back at Draft) can be
  - a requisition something already points at (a register) is refused by frappe's link check,
    and is still there
  - a doctype outside DELETABLE_DRAFTS is refused even for the Administrator

Run with:

    bench --site <site> execute folt_customizations.delete_draft_e2e.run
"""

import frappe
from frappe.utils import add_days, nowdate

from folt_customizations import spa
from folt_customizations.e2e_cleanup import discard

REQUESTER = "requester.test@folt.test"
HEAD_OF_PROGRAMS = "hop.test@folt.test"
VENUE = "E2E delete-draft check"
DESCRIPTION = "E2E delete-draft check requisition"

PASS, FAIL = [], []


def check(label, condition, detail=""):
	(PASS if condition else FAIL).append(label)
	print(f"  {'PASS' if condition else 'FAIL'}  {label}{'  — ' + detail if detail else ''}")


def refusal(fn):
	"""(exception class name, message) of what fn raised, or None."""
	try:
		fn()
	except Exception as e:  # noqa: BLE001
		return type(e).__name__, str(e).replace("\n", " ")[:160]
	return None


def as_user(user, fn):
	previous = frappe.session.user
	frappe.set_user(user)
	frappe.local.message_log = []
	try:
		return fn()
	finally:
		frappe.set_user(previous)


def teardown():
	frappe.set_user("Administrator")
	for name in frappe.get_all("Activity Participant List", filters={"venue": VENUE}, pluck="name"):
		print("  teardown:", discard("Activity Participant List", name))
	for name in frappe.get_all("Activity Requisition", filters={"description": DESCRIPTION}, pluck="name"):
		print("  teardown:", discard("Activity Requisition", name))
	frappe.db.commit()


def register(state=None):
	activity = frappe.db.get_value("Project", {}, "name")
	doc = as_user(
		REQUESTER,
		lambda: frappe.get_doc(
			{"doctype": "Activity Participant List", "activity": activity, "session_date": nowdate(), "venue": VENUE}
		).insert(),
	)
	if state:
		doc.db_set("workflow_state", state, update_modified=False)
	return doc


def requisition(state=None):
	activity = frappe.db.get_value("Project", {}, "name")
	doc = as_user(
		REQUESTER,
		lambda: frappe.get_doc(
			{
				"doctype": "Activity Requisition",
				"activity_program": activity,
				"activity_date": nowdate(),
				"activity_end_date": add_days(nowdate(), 1),
				"venue": VENUE,
				"description": DESCRIPTION,
				"budget_amount": 1000,
				"budget_line": frappe.db.get_value("Activity Requisition", {"budget_line": ["is", "set"]}, "budget_line") or "4.1.2",
			}
		).insert(),
	)
	if state:
		doc.db_set("workflow_state", state, update_modified=False)
	return doc


def run():
	frappe.set_user("Administrator")
	teardown()
	try:
		_run()
	finally:
		frappe.db.rollback()
		teardown()
	print(f"\n{'=' * 60}\nRESULT: {len(PASS)} passed, {len(FAIL)} failed")
	if FAIL:
		raise SystemExit(1)


def _run():
	print("\n--- a draft, its author and somebody else")
	draft = register()
	check("the new register is at Draft", draft.workflow_state == "Draft", draft.workflow_state)
	sheet = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": "e2e-sheet.txt",
			"content": "signed sheet",
			"attached_to_doctype": "Activity Participant List",
			"attached_to_name": draft.name,
			"attached_to_field": "attendance_sheet",
			"is_private": 1,
		}
	).insert(ignore_permissions=True)

	check(
		"the Employee role still has no delete permission on registers (the rule lives in spa.delete)",
		not as_user(REQUESTER, lambda: frappe.has_permission("Activity Participant List", "delete", doc=draft.name)),
	)
	check("its author is offered Delete", as_user(REQUESTER, lambda: spa.document(draft.doctype, draft.name))["deletable"] is True)
	check(
		"the Head of Programs is not",
		as_user(HEAD_OF_PROGRAMS, lambda: spa.document(draft.doctype, draft.name))["deletable"] is False,
	)
	why = refusal(lambda: as_user(HEAD_OF_PROGRAMS, lambda: spa.delete(draft.doctype, draft.name)))
	check(
		"…and is refused with a PermissionError naming who can",
		bool(why) and why[0] == "PermissionError" and "raised" in why[1],
		str(why),
	)
	why = refusal(lambda: as_user(REQUESTER, lambda: spa.delete(draft.doctype, draft.name, "2000-01-01 00:00:00")))
	check("a stale `modified` is refused", bool(why) and why[0] == "TimestampMismatchError", str(why))
	check("…and nothing was deleted", frappe.db.exists("Activity Participant List", draft.name) is not None)

	answer = as_user(REQUESTER, lambda: spa.delete(draft.doctype, draft.name, str(draft.modified)))
	check("the author deletes it", answer == {"doctype": draft.doctype, "name": draft.name, "deleted": True}, str(answer))
	check("the register is gone", not frappe.db.exists("Activity Participant List", draft.name))
	check("its signed sheet went with it", not frappe.db.exists("File", sheet.name))
	check(
		"a Deleted Document copy is kept for restoring",
		bool(frappe.db.exists("Deleted Document", {"deleted_doctype": draft.doctype, "deleted_name": draft.name})),
	)

	print("\n--- past the first step")
	sent = register("Pending Verification")
	check("a register at Pending Verification is still docstatus 0", sent.docstatus == 0)
	check("…but is not offered Delete", as_user(REQUESTER, lambda: spa.document(sent.doctype, sent.name))["deletable"] is False)
	why = refusal(lambda: as_user(REQUESTER, lambda: spa.delete(sent.doctype, sent.name)))
	check(
		"…and its author is refused with a ValidationError naming the state",
		bool(why) and why[0] == "ValidationError" and "Pending Verification" in why[1],
		str(why),
	)
	check("…and it is still there", frappe.db.exists("Activity Participant List", sent.name) is not None)

	print("\n--- an activity requisition")
	req = requisition()
	check("the new requisition is at Draft", req.workflow_state == "Draft", req.workflow_state)
	check("its author is offered Delete", as_user(REQUESTER, lambda: spa.document(req.doctype, req.name))["deletable"] is True)
	check("the Head of Programs is not", as_user(HEAD_OF_PROGRAMS, lambda: spa.document(req.doctype, req.name))["deletable"] is False)
	why = refusal(lambda: as_user(HEAD_OF_PROGRAMS, lambda: spa.delete(req.doctype, req.name)))
	check("…and is refused with a PermissionError", bool(why) and why[0] == "PermissionError", str(why))
	answer = as_user(REQUESTER, lambda: spa.delete(req.doctype, req.name, str(req.modified)))
	check("the author deletes it", answer.get("deleted") is True, str(answer))
	check("the requisition is gone", not frappe.db.exists("Activity Requisition", req.name))

	sent_req = requisition("Pending Head of Programs")
	check("a requisition at Pending Head of Programs is not offered Delete", as_user(REQUESTER, lambda: spa.document(sent_req.doctype, sent_req.name))["deletable"] is False)
	why = refusal(lambda: as_user(REQUESTER, lambda: spa.delete(sent_req.doctype, sent_req.name)))
	check(
		"…and its author is refused naming the state",
		bool(why) and why[0] == "ValidationError" and "Pending Head of Programs" in why[1],
		str(why),
	)

	# Returned for revision: it went to the Head of Programs and came back, so it has a history,
	# and it is at Draft -- its author's again.
	returned = requisition("Pending Head of Programs")
	returned.db_set("workflow_state", "Draft", update_modified=False)
	check("a requisition returned for revision is offered Delete again", as_user(REQUESTER, lambda: spa.document(returned.doctype, returned.name))["deletable"] is True)

	linked = requisition()
	reg = register()
	reg.db_set("activity_requisition", linked.name, update_modified=False)
	why = refusal(lambda: as_user(REQUESTER, lambda: spa.delete(linked.doctype, linked.name)))
	check("a requisition a register points at is refused by the link check", bool(why) and "LinkExists" in why[0], str(why))
	check("…and it is still there", frappe.db.exists("Activity Requisition", linked.name) is not None)

	print("\n--- outside DELETABLE_DRAFTS")
	# Asked of an unsaved, in-memory draft: the doctype rule is checked first, and a test must
	# never aim spa.delete at a real document of a doctype it is only meant to refuse.
	for dt in ("Employee Advance", "Expense Claim", "Participant Reimbursement List"):
		probe = frappe.get_doc({"doctype": dt, "docstatus": 0, "owner": "Administrator"})
		refused_with = spa._why_not_deletable(probe)
		check(
			f"a {dt} draft is refused even for the Administrator",
			bool(refused_with) and refused_with[1] is frappe.ValidationError and "cannot be deleted here" in refused_with[0],
			str(refused_with),
		)
