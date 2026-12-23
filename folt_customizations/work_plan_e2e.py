"""End-to-end check of the annual work plan and budget (ADR-010, work_plan.py).

Six claims. Quarters follow the fiscal year and roll up into halves and the year. A draft is its
planner's alone, a submitted plan is seen by the heads, an approved one by the programme team. A
draft may run over its funding with a warning; a submitted plan may not, and must be complete. The
two heads approve in turn, never the same person, and a return needs a reason. An approved plan is
changed only by a revision, which supersedes it once approved. And a submitted plan is not deleted.

Its programme, funding source and allocations are made once ("E2E WP") and kept between runs: the
cancelled plans of earlier runs still point at them. Run with

    bench --site <site> execute folt_customizations.work_plan_e2e.run
"""

import frappe
from frappe.model.workflow import apply_workflow
from frappe.utils import add_days, getdate, nowdate

from folt_customizations import work_plan as wp
from folt_customizations import programs_workspace as ws
from folt_customizations.activity_planning_e2e import DUAL_HEAD, ensure_dual_head, planning_documents
from folt_customizations.e2e_cleanup import discard
from folt_customizations.workflow_access import hold_rejection_reason

MARK = "E2E WP"
PROGRAM = f"{MARK} Fisheries Planning Programme"
OTHER_PROGRAM = f"{MARK} Other Programme"
DONOR = f"{MARK} Planning Donor"
GRANT = f"{MARK} Planning Grant"
BUDGET_GROUP = f"{MARK} Programme costs"
BUDGET_LEAF = f"{MARK} Community meetings"

PLANNER = "progofficer.test@folt.test"  # Program Officer
TEAM = "progmanager.test@folt.test"  # Program Manager
HOP = "hop.test@folt.test"
HOF = "hof.test@folt.test"
OUTSIDER = "requester.test@folt.test"  # Employee only

PASS, FAIL = [], []


# --- harness -------------------------------------------------------------------------------------


def check(label, condition, detail=""):
	(PASS if condition else FAIL).append(label)
	print(f"  {'PASS' if condition else 'FAIL'}  {label}{'  — ' + str(detail) if detail else ''}")


def expect_throw(label, fn, exc=frappe.ValidationError, contains=None):
	try:
		fn()
	except exc as e:
		message = str(e).replace("\n", " ")
		ok = contains is None or all(part in message for part in contains)
		check(label, ok, message[:160])
		return
	except Exception as e:  # noqa: BLE001
		check(label, False, f"wrong error type: {type(e).__name__}: {e}")
		return
	check(label, False, "no error raised")


def as_user(user, fn):
	previous = frappe.session.user
	frappe.set_user(user)
	try:
		return fn()
	finally:
		frappe.set_user(previous)


def act(user, name, action, reason=None):
	def go():
		if reason:
			hold_rejection_reason(wp.DOCTYPE, name, reason)
		return apply_workflow(frappe.get_doc(wp.DOCTYPE, name), action)

	return as_user(user, go)


def row(name):
	return frappe.db.get_value(wp.DOCTYPE, name, ["workflow_state", "docstatus", "folt_rejection_reason", "programs_approved_by", "finance_approved_by"], as_dict=True)


def can_read(user, name):
	return as_user(user, lambda: bool(frappe.has_permission(wp.DOCTYPE, "read", doc=frappe.get_doc(wp.DOCTYPE, name), user=user)))


def listed(user, name):
	return as_user(user, lambda: name in frappe.get_list(wp.DOCTYPE, filters={"plan_title": ["like", f"{MARK}%"]}, pluck="name"))


# --- the programme it plans ----------------------------------------------------------------------


def fiscal_year():
	return wp.fiscal_year_of(nowdate())


def ensure_master(doctype, title_field, title, **values):
	name = frappe.db.get_value(doctype, {title_field: title})
	if name:
		return name
	doc = frappe.get_doc({"doctype": doctype, title_field: title, **values})
	doc.insert(ignore_permissions=True)  # FoLT's own code makes reference data: it starts Active
	return doc.name


def ensure_programme():
	fy = fiscal_year()
	program = ensure_master("FoLT Program", "program_name", PROGRAM)
	other = ensure_master("FoLT Program", "program_name", OTHER_PROGRAM)
	donor = ensure_master("FoLT Donor", "donor_name", DONOR)
	grant = ensure_master("FoLT Grant Project", "grant_name", GRANT, donor=donor, total_amount=5_000_000)
	group = ensure_master("FoLT Budget Line", "budget_line_name", BUDGET_GROUP, classification="Budget line", is_group=1)
	leaf = ensure_master("FoLT Budget Line", "budget_line_name", BUDGET_LEAF, classification="Budget line", parent_folt_budget_line=group)
	meetings = ensure_master("FoLT Funding Allocation", "allocation_title", f"{MARK} meetings", program=program, funding_source=grant, fiscal_year=fy, amount=1_000_000)
	transport = ensure_master("FoLT Funding Allocation", "allocation_title", f"{MARK} transport", program=program, funding_source=grant, fiscal_year=fy, amount=400_000)
	elsewhere = ensure_master("FoLT Funding Allocation", "allocation_title", f"{MARK} other programme", program=other, funding_source=grant, fiscal_year=fy, amount=100_000)
	frappe.db.commit()
	return frappe._dict(fy=fy, program=program, group=group, leaf=leaf, meetings=meetings, transport=transport, elsewhere=elsewhere)


def teardown():
	frappe.flags.in_test_teardown = True
	try:
		for name in frappe.get_all("Activity Requisition", filters={"activity_program": ["like", f"{MARK}%"]}, pluck="name"):
			discard("Activity Requisition", name)
		names = frappe.get_all(wp.DOCTYPE, filters={"plan_title": ["like", f"{MARK}%"], "docstatus": ["<", 2]}, pluck="name", order_by="creation desc")
		for name in names:
			discard(wp.DOCTYPE, name)
	finally:
		frappe.flags.in_test_teardown = False
	frappe.db.commit()


def line(m, title, allocation, quarters, **extra):
	q1, q2, q3, q4 = quarters
	return {"activity_title": title, "budget_line": m.leaf, "funding_allocation": allocation, "q1": q1, "q2": q2, "q3": q3, "q4": q4, **extra}


def draft(m, title, lines, user=PLANNER):
	doc = {"doctype": wp.DOCTYPE, "plan_title": f"{MARK} {title}", "program": m.program, "fiscal_year": m.fy, "lines": lines}
	return as_user(user, lambda: frappe.get_doc(doc).insert()).name


def edit(user, name, fn):
	def go():
		doc = frappe.get_doc(wp.DOCTYPE, name)
		fn(doc)
		doc.save()

	as_user(user, go)


# --- the walk ------------------------------------------------------------------------------------


def run():
	frappe.set_user("Administrator")
	frappe.flags.mute_emails = True
	teardown()
	ensure_dual_head(True)
	frappe.db.commit()
	try:
		walk(ensure_programme())
	finally:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		teardown()
		ensure_dual_head(False)
		frappe.db.commit()

	print(f"\n{'=' * 60}\nRESULT: {len(PASS)} passed, {len(FAIL)} failed")
	if FAIL:
		for label in FAIL:
			print(f"  FAILED: {label}")
		raise SystemExit(1)


def requisition(m, amount, date, line=None, submit=False, **extra):
	"""An activity requisition by the requester, against a plan line or none; optionally submitted.
	Returns its name and what the save said (the orange warnings)."""
	values = {
		"doctype": "Activity Requisition",
		"requested_by": frappe.db.get_value("Employee", {"user_id": OUTSIDER, "status": "Active"}),
		"activity_date": date,
		"company": frappe.defaults.get_defaults().get("company") or frappe.get_all("Company", pluck="name")[0],
		"budget_amount": amount,
		"budget_line": "E2E plan line",
		"float_required": 0,
		"work_plan_line": line,
		**planning_documents(),
		**extra,
	}

	def go():
		frappe.clear_messages()
		doc = frappe.get_doc(values).insert()
		messages = " ".join(str(x) for x in frappe.message_log)
		if submit:
			apply_workflow(doc, "Submit for Review")
		return doc.name, messages

	return as_user(OUTSIDER, go)


def walk(m):
	print("\n--- quarters are the fiscal year's ---")
	windows = wp.quarter_windows(m.fy)
	start, end = frappe.db.get_value("Fiscal Year", m.fy, ["year_start_date", "year_end_date"])
	check("Q1 starts with the fiscal year and Q4 ends with it", windows[0][0] == getdate(start) and windows[3][1] == getdate(end), windows)
	check("the quarters run on without gaps", all(add_days(windows[i][1], 1) == windows[i + 1][0] for i in range(3)))
	check("a date in the fifth month is in Q2", wp.quarter_of(m.fy, add_days(windows[1][0], 40)) == 2)
	check("a date outside the year is in no quarter", wp.quarter_of(m.fy, add_days(end, 1)) is None)

	print("\n--- a planner drafts, and the money rolls up ---")
	name = draft(m, "Annual plan", [
		line(m, f"{MARK} Beach management unit meetings", m.meetings, (100_000, 200_000, 150_000, 50_000)),
		line(m, f"{MARK} Field transport", m.transport, (40_000, 60_000, 60_000, 40_000)),
	])
	doc = frappe.get_doc(wp.DOCTYPE, name)
	check("it starts in Draft, its planner recorded", doc.workflow_state == "Draft" and doc.planner == PLANNER, f"{doc.workflow_state} {doc.planner}")
	check("each line's year is its quarters added", [l.annual for l in doc.lines] == [500_000, 200_000], [l.annual for l in doc.lines])
	check("quarter totals", [doc.total_q1, doc.total_q2, doc.total_q3, doc.total_q4] == [140_000, 260_000, 210_000, 90_000])
	check("halves and the year are sums of quarters", (doc.total_h1, doc.total_h2, doc.total_annual) == (400_000, 300_000, 700_000))
	check("the envelope is the programme's allocations for the year", doc.envelope == 1_400_000 and doc.unallocated == 700_000, f"{doc.envelope} {doc.unallocated}")

	print("\n--- a draft is private to its planner ---")
	check("the planner reads it", can_read(PLANNER, name))
	for who, label in ((TEAM, "the programme manager"), (HOP, "the Head of Programs"), (HOF, "the Head of Finance"), (OUTSIDER, "an employee")):
		check(f"{label} cannot open it", not can_read(who, name))
	check("nor does it appear in the Head of Programs' list", not listed(HOP, name))
	check("the planner's list has it", listed(PLANNER, name))

	print("\n--- a draft may run over; a submitted plan may not ---")
	edit(PLANNER, name, lambda d: d.lines[1].update({"q4": 300_000}))
	check("a draft over its allocation saves (with a warning)", frappe.db.get_value(wp.DOCTYPE, name, "total_annual") == 960_000)
	expect_throw("submitting it over the allocation is refused", lambda: act(PLANNER, name, "Submit for Review"), contains=["against allocation", "transport"])
	edit(PLANNER, name, lambda d: d.lines[1].update({"q4": 40_000}))
	edit(PLANNER, name, lambda d: d.append("lines", {"activity_title": "Unfunded idea"}))
	expect_throw("a line without budget line, allocation or money stops the submission", lambda: act(PLANNER, name, "Submit for Review"), contains=["no budget line", "no funding allocation", "no money"])
	edit(PLANNER, name, lambda d: d.remove(d.lines[2]))

	print("\n--- mistakes refused even in a draft ---")
	expect_throw("an allocation of another programme", lambda: edit(PLANNER, name, lambda d: d.lines[0].update({"funding_allocation": m.elsewhere})), contains=["not an active allocation"])
	expect_throw("a date outside the fiscal year", lambda: edit(PLANNER, name, lambda d: d.lines[0].update({"planned_start": add_days(end, 3)})), contains=["outside fiscal year"])
	expect_throw("a budget heading instead of a budget line", lambda: edit(PLANNER, name, lambda d: d.lines[0].update({"budget_line": m.group})), contains=["heading"])
	expect_throw("a negative quarter", lambda: edit(PLANNER, name, lambda d: d.lines[0].update({"q2": -5})), contains=["negative"])

	print("\n--- submitted: the heads see it, the team does not yet ---")
	act(PLANNER, name, "Submit for Review")
	check("it waits on the Head of Programs", row(name).workflow_state == "Pending Head of Programs")
	check("the Head of Programs opens it", can_read(HOP, name))
	check("the Head of Finance opens it", can_read(HOF, name))
	check("the programme manager still cannot", not can_read(TEAM, name))
	frappe.flags.in_test_teardown = False
	expect_throw("a submitted plan cannot be deleted", lambda: frappe.delete_doc(wp.DOCTYPE, name, ignore_permissions=True), contains=["stays on record"])

	print("\n--- returned for revision, with a reason ---")
	expect_throw("a return without a reason is refused", lambda: act(HOP, name, "Return for Revision"))
	act(HOP, name, "Return for Revision", reason="Phase transport into the dry season, Q3.")
	r = row(name)
	check("back in Draft with the reason on it", r.workflow_state == "Draft" and "dry season" in (r.folt_rejection_reason or ""), r)
	check("and private again", not can_read(HOP, name))

	print("\n--- two heads, two people ---")
	act(PLANNER, name, "Submit for Review")
	act(DUAL_HEAD, name, "Approve")
	check("Programs' approval stamped", row(name).programs_approved_by == DUAL_HEAD)
	expect_throw("the same person cannot approve for Finance too", lambda: act(DUAL_HEAD, name, "Approve"), contains=["somebody else"])
	act(HOF, name, "Approve")
	r = row(name)
	check("approved and submitted, Finance stamped", r.workflow_state == "Approved" and r.docstatus == 1 and r.finance_approved_by == HOF, r)
	check("it is the programme's operative plan for the year", wp.operative_plan(m.program, m.fy) == name)

	print("\n--- approved: the team reads it ---")
	check("the programme manager opens it", can_read(TEAM, name))
	check("and lists it", listed(TEAM, name))
	check("an employee outside Programs still cannot", not can_read(OUTSIDER, name))

	print("\n--- a requisition carries out a plan activity ---")
	q2 = add_days(windows[1][0], 40)
	original_line = frappe.get_doc(wp.DOCTYPE, name).lines[0]
	offered = as_user(OUTSIDER, lambda: ws.plan_lines(m.program, q2))
	check("a requester is offered the approved plan's activities, with what is left this quarter", [r["left"] for r in offered] == [200_000, 60_000], [(r["activity_title"], r["left"]) for r in offered])
	expect_throw("a requester still cannot open the plan itself", lambda: as_user(OUTSIDER, lambda: frappe.get_doc(wp.DOCTYPE, name).check_permission("read")), exc=frappe.PermissionError)
	req_a, _said = requisition(m, 150_000, q2, original_line.name, submit=True)
	ra = frappe.get_doc("Activity Requisition", req_a)
	check("picking it fills the requisition in from the plan", (ra.work_plan, ra.program, ra.activity_program, ra.budget_classification) == (name, m.program, original_line.activity_title, m.leaf), (ra.work_plan, ra.program, ra.activity_program, ra.budget_classification))
	check("including the funding source and its donor", bool(ra.grant_project and ra.donor) and frappe.db.get_value("FoLT Grant Project", ra.grant_project, "donor") == ra.donor)
	_name, said = requisition(m, 30_000, q2, original_line.name)
	check("within what is left there is no warning", "left for this activity" not in said, said[:120])
	_name, said = requisition(m, 80_000, q2, original_line.name)
	check("over what is left it is warned, not refused", "50,000" in said and "left for this activity in Q2" in said, said[:200])
	_name, said = requisition(m, 10_000, q2, None, program=m.program, activity_program=f"{MARK} Unplanned outreach")
	check("an activity of a planned programme that names no plan activity is warned", "is not on" in said and "approved work plan" in said, said[:160])
	other = frappe.db.get_value("FoLT Program", {"program_name": OTHER_PROGRAM})
	expect_throw("a requisition cannot take another programme's activity", lambda: requisition(m, 1, q2, original_line.name, program=other), contains=["this requisition is for"])

	print("\n--- changed only by revision ---")
	expect_throw("an approved plan cannot be edited in place", lambda: edit(HOF, name, lambda d: d.lines[0].update({"q1": 1})), exc=Exception)
	revision = as_user(TEAM, lambda: wp.make_revision(name, "Add a second round of meetings")).name
	rev = frappe.get_doc(wp.DOCTYPE, revision)
	check("a revision is a new draft of the next number, owned by whoever revised", rev.workflow_state == "Draft" and rev.revision_no == 2 and rev.revision_of == name and rev.planner == TEAM, f"{rev.workflow_state} {rev.revision_no} {rev.planner}")
	check("with the same lines", [l.annual for l in rev.lines] == [500_000, 200_000])
	check("its approvals are not copied", not rev.programs_approved_by and not rev.finance_approved_by)
	check("the original planner cannot see the revision draft", not can_read(PLANNER, revision))
	check("the original is still the operative plan", wp.operative_plan(m.program, m.fy) == name)
	expect_throw("a draft cannot be revised", lambda: as_user(TEAM, lambda: wp.make_revision(revision)), contains=["Only the approved plan"])

	edit(TEAM, revision, lambda d: d.lines[0].update({"q3": 350_000}))
	act(TEAM, revision, "Submit for Review")
	act(HOP, revision, "Approve")
	act(HOF, revision, "Approve")
	check("approving the revision supersedes the original", row(name).workflow_state == "Superseded" and row(name).docstatus == 1, row(name))
	check("and makes the revision operative", wp.operative_plan(m.program, m.fy) == revision)
	check("a superseded plan is still read by the team", can_read(TEAM, name))

	print("\n--- requisitions follow the activity into the revision ---")
	expect_throw("a superseded plan's activity can no longer be picked", lambda: requisition(m, 1_000, q2, original_line.name), contains=["not the approved work plan"])
	requisition(m, 20_000, q2, None, submit=True, program=m.program, activity_program=f"{MARK} Unplanned clean-up")
	revised = frappe.get_doc(wp.DOCTYPE, revision)
	bva = wp.budget_vs_actual(revised, "quarterly")
	first = bva["lines"][0]
	check("the earlier requisition counts against the revised activity (same line key)", first["line_key"] == original_line.line_key and first["periods"]["q2"]["committed"] == 150_000, first["periods"]["q2"])
	check("drafts commit nothing; the unplanned one does", bva["totals"]["q2"]["committed"] == 170_000, bva["totals"]["q2"])
	check("remaining is planned less committed", first["periods"]["q2"]["remaining"] == 50_000)
	check("an unplanned requisition is shown as such", bva["unplanned"]["count"] == 1 and bva["unplanned"]["periods"]["q2"]["committed"] == 20_000, bva["unplanned"])
	half = wp.budget_vs_actual(revised, "semiannual")
	check("the semi-annual view folds Q1 and Q2 into H1", [p["key"] for p in half["periods"]] == ["h1", "h2"] and half["lines"][0]["periods"]["h1"]["planned"] == 300_000 and half["lines"][0]["periods"]["h1"]["committed"] == 150_000)
	year = wp.budget_vs_actual(revised, "annual")
	check("the annual view is the whole year", year["lines"][0]["periods"]["year"]["planned"] == 700_000 and year["periods"][0]["start"] == str(windows[0][0]))
	expect_throw("an unknown view is refused", lambda: wp.budget_vs_actual(revised, "weekly"), contains=["quarterly"])

	print("\n--- by month ---")
	month = wp.budget_vs_actual(revised, "monthly")
	months = wp.month_windows(m.fy)
	q2_month = next(f"m{n}" for n, (a, b) in enumerate(months, start=1) if a <= getdate(q2) <= b)
	check("the monthly view has the fiscal year's twelve months, named by calendar month",
	      [p["key"] for p in month["periods"]] == [f"m{n}" for n in range(1, 13)] and month["periods"][0]["label"] == months[0][0].strftime("%b %Y"), [p["label"] for p in month["periods"]][:3])
	cellm = month["lines"][0]["periods"][q2_month]
	check("a line planned by quarter has no planned figure for a month, but its commitments show in their month",
	      cellm["planned"] is None and cellm["remaining"] is None and cellm["committed"] == 150_000, cellm)
	check("the monthly view counts the lines planned by quarter, and leaves the total's remaining open",
	      month["unphased"] == 2 and month["totals"][q2_month]["remaining"] is None, (month["unphased"], month["totals"][q2_month]))

	monthly = draft(m, "Monthly phasing", [line(m, "Phased by month", m.meetings, (0, 0, 0, 0), phasing="Monthly", m1=10_000, m2=20_000, m3=30_000, m5=5_000)])
	doc = frappe.get_doc(wp.DOCTYPE, monthly)
	l0 = doc.lines[0]
	check("a monthly line's quarters are its months added up", (l0.q1, l0.q2, l0.q3, l0.q4, l0.annual) == (60_000, 5_000, 0, 0, 65_000), (l0.q1, l0.q2, l0.annual))
	check("and the plan's totals follow", doc.total_q1 == 60_000 and doc.total_h1 == 65_000 and doc.total_annual == 65_000)
	expect_throw("a negative month is refused", lambda: edit(PLANNER, monthly, lambda d: d.lines[0].update({"m4": -1})), contains=["month 4"])
	edit(PLANNER, monthly, lambda d: d.lines[0].update({"q1": 99_999}))
	check("a quarter typed over a monthly line is put back to its months", frappe.get_doc(wp.DOCTYPE, monthly).lines[0].q1 == 60_000)
	bym = wp.budget_vs_actual(frappe.get_doc(wp.DOCTYPE, monthly), "monthly")
	check("a monthly line has its own figure in each month", bym["lines"][0]["periods"]["m2"]["planned"] == 20_000 and bym["lines"][0]["periods"]["m4"]["planned"] == 0 and bym["unphased"] == 0)
	check("and adds up by quarter as before", wp.budget_vs_actual(frappe.get_doc(wp.DOCTYPE, monthly), "quarterly")["lines"][0]["periods"]["q1"]["planned"] == 60_000)
	printed = frappe.get_print(wp.DOCTYPE, monthly, "FoLT Work Plan")
	check("a monthly line prints its months under it", "By month" in printed and "20,000" in printed, len(printed))
	edit(PLANNER, monthly, lambda d: d.lines[0].update({"phasing": "Quarterly"}))
	back = frappe.get_doc(wp.DOCTYPE, monthly).lines[0]
	check("switched back to quarters, a line keeps its quarters and drops its months", back.q1 == 60_000 and not any(back.get(f"m{n}") for n in range(1, 13)), (back.q1, back.m1))

	print("\n--- my workspace ---")
	soon = add_days(nowdate(), 10)
	if wp.quarter_of(m.fy, soon):
		frappe.db.set_value(wp.LINE, revised.lines[1].name, "planned_start", soon)
	mine = as_user(TEAM, ws.workspace)
	check("the reviser sees the plan among their approved plans", revision in [p["name"] for p in mine["approved"]], [p["name"] for p in mine["approved"]])
	ours = next((p for p in mine["approved"] if p["name"] == revision), {})
	check("with this quarter's planned, committed and spent, and the year's", ours.get("now") is not None and ours["year"]["planned"] == 900_000, ours)
	if wp.quarter_of(m.fy, soon):
		check("an activity starting within 30 days with no requisition is coming up", any(r["activity_title"].endswith("Field transport") for r in mine["coming_up"]), [r["activity_title"] for r in mine["coming_up"]])
	check("an activity already requested is not", not any(r["activity_title"].endswith("Beach management unit meetings") for r in mine["coming_up"]))
	check("a planner's drafts are their own", all(p["planner"] == PLANNER for p in as_user(PLANNER, ws.workspace)["drafts"]))
	waiting = draft(m, "Waiting plan", [line(m, f"{MARK} Small grant review", m.meetings, (0, 0, 10_000, 0))])
	act(PLANNER, waiting, "Submit for Review")
	hop_view = as_user(HOP, ws.workspace)
	check("a plan waiting on the Head of Programs is in their queue, with the actions open to them", any(w["name"] == waiting and "Approve" in w["actions"] for w in hop_view["waiting"]), [w["name"] for w in hop_view["waiting"]])
	check("it is not in the Head of Finance's yet", waiting not in [w["name"] for w in as_user(HOF, ws.workspace)["waiting"]])
	view = as_user(HOP, lambda: ws.record(wp.DOCTYPE, waiting))
	check("the plan screen carries quarters, allocation headroom and its moves",
	      len(view["quarters"]) == 4 and any(a["name"] == m.meetings and a["planned"] == 10_000 for a in view["allocations"]) and {t["action"] for t in view["workflow"]["transitions"]} == {"Approve", "Return for Revision"},
	      view["workflow"]["transitions"])
	versions = as_user(TEAM, lambda: ws.record(wp.DOCTYPE, revision))["versions"]
	check("and the versions it belongs to", [v["name"] for v in versions] == [name, revision], versions)
	expect_throw("the edge moves a plan only by its steps", lambda: as_user(PLANNER, lambda: ws.act(wp.DOCTYPE, waiting, "submit")), exc=frappe.PermissionError)
	saved = as_user(PLANNER, lambda: ws.save(wp.DOCTYPE, {"plan_title": f"{MARK} Saved through the edge", "program": m.program, "fiscal_year": m.fy, "planner": HOP, "total_annual": 9,
	                                          "lines": [line(m, f"{MARK} Edge line", m.transport, (1_000, 0, 0, 0))]}))["name"]
	sv = frappe.get_doc(wp.DOCTYPE, saved)
	check("a save through the edge cannot name another planner or set a total", sv.planner == PLANNER and sv.total_annual == 1_000, (sv.planner, sv.total_annual))
	expect_throw("an employee outside Programs is kept out of the workspace", lambda: as_user(OUTSIDER, ws.workspace), exc=frappe.PermissionError)

	print("\n--- concept notes ---")
	written, filed = revised.lines[0], revised.lines[1]
	frappe.db.set_value(wp.LINE, written.name, {"cn_background": "Fishers report falling catches near the river mouth.", "cn_objectives": "Agree closed seasons with each beach unit.",
	                                            "cn_participants": "Beach management unit officials", "cn_participant_count": 40})
	source = frappe.get_doc({"doctype": "File", "file_name": "e2e-concept-note.txt", "content": b"E2E concept note kept as a file", "is_private": 1,
	                         "attached_to_doctype": wp.DOCTYPE, "attached_to_name": revision}).insert(ignore_permissions=True)
	frappe.db.set_value(wp.LINE, filed.name, "concept_note", source.file_url)
	offered = {r["name"]: r for r in as_user(OUTSIDER, lambda: ws.plan_lines(m.program, q2))}
	check("the requisition picker says which activities have a concept note", offered[written.name]["concept_note"] and offered[filed.name]["concept_note"], {k: v["concept_note"] for k, v in offered.items()})
	req_w, _said = requisition(m, 1_000, q2, written.name, concept_note=None)
	note = frappe.db.get_value("Activity Requisition", req_w, "concept_note")
	attached = frappe.get_all("File", filters={"file_url": note, "attached_to_doctype": "Activity Requisition", "attached_to_name": req_w}, fields=["name", "is_private", "file_name"])
	check("a requisition raised from the activity carries its written concept note as a private PDF", bool(attached) and attached[0].is_private and attached[0].file_name.endswith(".pdf"), (note, attached))
	check("and the PDF is a real one", frappe.get_doc("File", attached[0].name).get_content()[:4] == b"%PDF" if attached else False)
	req_f, _said = requisition(m, 1_000, q2, filed.name, concept_note=None)
	copied = frappe.db.get_value("Activity Requisition", req_f, "concept_note")
	copy = frappe.get_all("File", filters={"file_url": copied, "attached_to_name": req_f}, pluck="name")
	check("an activity with only a file passes a copy of the file, held by the requisition", bool(copy) and frappe.get_doc("File", copy[0]).get_content() in (b"E2E concept note kept as a file", "E2E concept note kept as a file"), copied)
	req_own, _said = requisition(m, 1_000, q2, written.name)
	own = frappe.db.get_value("Activity Requisition", req_own, "concept_note")
	check("a concept note the requester attached stays", own == planning_documents()["concept_note"], own)
	annexed = frappe.get_print(wp.DOCTYPE, revision, "FoLT Work Plan")
	check("the printed plan carries written concept notes as annexes", "Concept Note" in annexed and "falling catches" in annexed and "folt-annex" in annexed, len(annexed))
	cn_draft = as_user(PLANNER, lambda: ws.save(wp.DOCTYPE, {"plan_title": f"{MARK} Concept note draft", "program": m.program, "fiscal_year": m.fy,
	                                             "lines": [line(m, f"{MARK} Noted line", m.transport, (1_000, 0, 0, 0), cn_objectives="Train 20 scouts", cn_participant_count=20)]}))["name"]
	cl = frappe.get_doc(wp.DOCTYPE, cn_draft).lines[0]
	check("a planner writes a concept note through the edge", (cl.cn_objectives, cl.cn_participant_count) == ("Train 20 scouts", 20), (cl.cn_objectives, cl.cn_participant_count))

	print("\n--- printed for signing ---")
	html = frappe.get_print(wp.DOCTYPE, revision, "FoLT Work Plan")
	check("the plan prints on its own format with its activities, quarters and signatures", all(t in html for t in ("Annual Work Plan and Budget", "Beach management unit meetings", "Q4", "Approved for Finance", "Revision")), len(html))
