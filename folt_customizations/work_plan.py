"""Annual work plan and budget (ADR-010): a programme's activities, costed and phased by quarter.

A plan is drawn up privately by one planner (work_plan_access.py), approved by the Head of Programs
and then the Head of Finance (workflow "FoLT Work Plan Approval"), and from then on it is the
programme's operative plan for that fiscal year: requisitions are measured against it and warned
when they go over (check_requisition). It is changed by revision, never by editing: an approved
plan is copied into a new draft (make_revision), and approving that draft supersedes the original.

Money is entered by quarter, or -- line by line, where the planner wants it -- by month: a monthly
line's quarters are its three months added up (refresh_totals), so every other figure still rests on
quarters. Halves and the year are sums, computed here on every save, so the views the workspace
offers -- monthly, quarterly, semi-annual, annual -- can never disagree. Quarters and months are the
fiscal year's, not the calendar's: FoLT's year starts in July, so Q1 is July to September and month
1 is July.
"""

import frappe
from frappe import _
from frappe.utils import add_days, add_months, flt, fmt_money, getdate, now_datetime

DOCTYPE = "FoLT Work Plan"
WORKFLOW = "FoLT Work Plan Approval"

DRAFT = "Draft"
PROGRAMS_REVIEW = "Pending Head of Programs"
FINANCE_REVIEW = "Pending Head of Finance"
APPROVED = "Approved"
SUPERSEDED = "Superseded"
# An approved plan and the plans it replaced: both were agreed, and both are read by the team.
AGREED = (APPROVED, SUPERSEDED)

QUARTERS = ("q1", "q2", "q3", "q4")
HALVES = {"h1": ("q1", "q2"), "h2": ("q3", "q4")}
MONTHS = tuple(f"m{n}" for n in range(1, 13))
# The months of each quarter: month 1 is the fiscal year's first.
QUARTER_MONTHS = {q: MONTHS[3 * i : 3 * i + 3] for i, q in enumerate(QUARTERS)}
QUARTERLY, MONTHLY = "Quarterly", "Monthly"

STAMPS = ("programs_approved_by", "programs_approved_on", "finance_approved_by", "finance_approved_on")

# An activity's concept note, written on its plan line: the parts a concept note always has.
CONCEPT_NOTE = (
	("cn_background", "Background"),
	("cn_objectives", "Objectives"),
	("cn_approach", "How it will be done"),
	("cn_participants", "Who takes part"),
	("cn_results", "Expected results"),
)
CONCEPT_FIELDS = (*(f for f, _label in CONCEPT_NOTE), "cn_participant_count", "concept_note")


# --- the fiscal year's quarters -----------------------------------------------------------------


def quarter_windows(fiscal_year: str) -> list[tuple]:
	"""[(start, end)] for Q1..Q4 of a fiscal year. The last quarter ends with the year."""
	start, end = frappe.get_cached_value("Fiscal Year", fiscal_year, ["year_start_date", "year_end_date"]) or (None, None)
	if not start:
		frappe.throw(_("No fiscal year {0}.").format(frappe.bold(fiscal_year)))
	start, end = getdate(start), getdate(end)
	windows = []
	for n in range(4):
		q_start = add_months(start, 3 * n)
		q_end = end if n == 3 else min(add_days(add_months(start, 3 * (n + 1)), -1), end)
		windows.append((getdate(q_start), getdate(q_end)))
	return windows


def month_windows(fiscal_year: str) -> list[tuple]:
	"""[(start, end)] for months 1..12 of a fiscal year. The last month ends with the year."""
	start, end = quarter_windows(fiscal_year)[0][0], quarter_windows(fiscal_year)[-1][1]
	windows = []
	for n in range(12):
		m_end = end if n == 11 else min(add_days(add_months(start, n + 1), -1), end)
		windows.append((getdate(add_months(start, n)), getdate(m_end)))
	return windows


def quarter_of(fiscal_year: str, date) -> int | None:
	"""1..4 for a date inside the fiscal year, else None."""
	if not date:
		return None
	day = getdate(date)
	for n, (start, end) in enumerate(quarter_windows(fiscal_year), start=1):
		if start <= day <= end:
			return n
	return None


def fiscal_year_of(date) -> str | None:
	"""The fiscal year a date falls in, or None. Not erpnext's get_fiscal_year: that one throws."""
	if not date:
		return None
	return frappe.db.get_value(
		"Fiscal Year",
		{"year_start_date": ["<=", getdate(date)], "year_end_date": [">=", getdate(date)], "disabled": 0},
		"name",
	)


# --- the funding envelope -----------------------------------------------------------------------


def allocations(program: str, fiscal_year: str) -> list[dict]:
	"""The programme's active funding allocations for the year: what a plan may spend."""
	if not (program and fiscal_year):
		return []
	return frappe.get_all(
		"FoLT Funding Allocation",
		filters={"program": program, "fiscal_year": fiscal_year, "workflow_state": "Active"},
		fields=["name", "allocation_title", "amount", "funding_source", "donor", "budget_line", "currency"],
		order_by="allocation_title asc",
	)


# --- validation ---------------------------------------------------------------------------------


def validate(doc):
	"""Called from FoLTWorkPlan.validate."""
	set_defaults(doc)
	refresh_totals(doc)
	strict = (doc.get("workflow_state") or DRAFT) != DRAFT
	check_lines(doc, strict)
	track_approvals(doc)


def set_defaults(doc):
	if doc.is_new() and not (doc.flags.ignore_permissions and doc.planner):
		doc.planner = frappe.session.user
	if not doc.company:
		doc.company = frappe.defaults.get_user_default("Company") or frappe.db.get_default("company")
	if not doc.currency and doc.company:
		doc.currency = frappe.get_cached_value("Company", doc.company, "default_currency")
	if not doc.revision_no:
		doc.revision_no = 1


def refresh_totals(doc):
	totals = dict.fromkeys(QUARTERS, 0.0)
	for line in doc.lines:
		# A revision copies the key with the line, so the activity's requisitions follow it.
		if not line.line_key:
			line.line_key = frappe.generate_hash(length=12)
		phase(line)
		for q in QUARTERS:
			if flt(line.get(q)) < 0:
				frappe.throw(_("Row {0}: {1} cannot be negative.").format(line.idx, q.upper()), title=_("Negative amount"))
			totals[q] += flt(line.get(q))
		line.annual = sum(flt(line.get(q)) for q in QUARTERS)
	for q in QUARTERS:
		doc.set(f"total_{q}", totals[q])
	for half, quarters in HALVES.items():
		doc.set(f"total_{half}", sum(totals[q] for q in quarters))
	doc.total_annual = sum(totals.values())
	doc.envelope = sum(flt(a.amount) for a in allocations(doc.program, doc.fiscal_year))
	doc.unallocated = flt(doc.envelope) - flt(doc.total_annual)


def phase(line):
	"""A monthly line's quarters are its months; a quarterly line keeps no months, so a line switched
	back to quarters never carries months nobody sees."""
	if line.get("phasing") != MONTHLY:
		line.phasing = QUARTERLY
		for m in MONTHS:
			line.set(m, 0)
		return
	for n, m in enumerate(MONTHS, start=1):
		if flt(line.get(m)) < 0:
			frappe.throw(_("Row {0}: month {1} cannot be negative.").format(line.idx, n), title=_("Negative amount"))
	for q, months in QUARTER_MONTHS.items():
		line.set(q, sum(flt(line.get(m)) for m in months))


def check_lines(doc, strict: bool):
	"""What a plan must satisfy. Structural mistakes are refused at once; gaps only once it leaves Draft.

	A draft is a sketch: a line can sit without a budget line, and the plan can run over its funding
	while the planner works out what to cut -- they are told, not stopped. Submitting it is the
	claim that it is complete and affordable, so from then on both are required.
	"""
	start, end = (quarter_windows(doc.fiscal_year)[0][0], quarter_windows(doc.fiscal_year)[-1][1]) if doc.fiscal_year else (None, None)
	offered = {a.name: a for a in allocations(doc.program, doc.fiscal_year)}
	problems = []

	for line in doc.lines:
		row = _("Row {0} ({1})").format(line.idx, line.activity_title or _("untitled"))
		if line.planned_start and line.planned_end and getdate(line.planned_end) < getdate(line.planned_start):
			frappe.throw(_("{0}: it cannot end before it starts.").format(row), title=_("Dates the wrong way round"))
		for field in ("planned_start", "planned_end"):
			if start and line.get(field) and not (start <= getdate(line.get(field)) <= end):
				frappe.throw(
					_("{0}: {1} is outside fiscal year {2}.").format(row, frappe.format_value(line.get(field), {"fieldtype": "Date"}), doc.fiscal_year),
					title=_("Outside the fiscal year"),
				)
		if line.budget_line and frappe.get_cached_value("FoLT Budget Line", line.budget_line, "is_group"):
			frappe.throw(_("{0}: {1} is a heading; choose one of the budget lines under it.").format(row, frappe.bold(line.budget_line)), title=_("Choose a budget line"))
		if line.funding_allocation and line.funding_allocation not in offered:
			frappe.throw(
				_("{0}: allocation {1} is not an active allocation of {2} for {3}.").format(row, frappe.bold(line.funding_allocation), doc.program, doc.fiscal_year),
				title=_("Allocation from elsewhere"),
			)
		if strict:
			if not line.budget_line:
				problems.append(_("{0} has no budget line.").format(row))
			if not line.funding_allocation:
				problems.append(_("{0} has no funding allocation.").format(row))
			if not flt(line.annual):
				problems.append(_("{0} has no money in any quarter or month.").format(row))

	if strict and not doc.lines:
		problems.append(_("The plan has no activities."))

	for name, spent in _planned_by_allocation(doc).items():
		cap = flt(offered[name].amount) if name in offered else 0
		if spent > cap:
			message = _("{0} plans {1} against allocation {2}, which holds {3}.").format(
				frappe.bold(doc.plan_title), _money(spent, doc), frappe.bold(offered[name].allocation_title), _money(cap, doc)
			)
			if strict:
				problems.append(message)
			else:
				frappe.msgprint(message, title=_("Over the allocation"), indicator="orange")

	if problems:
		frappe.throw("<br>".join(problems), title=_("The plan is not ready"))


def _planned_by_allocation(doc) -> dict:
	out = {}
	for line in doc.lines:
		if line.funding_allocation:
			out[line.funding_allocation] = out.get(line.funding_allocation, 0) + flt(line.annual)
	return out


def _money(amount, doc):
	return fmt_money(amount, currency=doc.get("currency"))


def track_approvals(doc):
	"""The two heads' sign-offs, as on the Activity Requisition: stamped, and never the same person."""
	before = doc.get_doc_before_save()
	from_state = before.get("workflow_state") if before else None
	to_state = doc.get("workflow_state")
	if not to_state or from_state == to_state:
		return
	user = frappe.session.user
	if from_state == PROGRAMS_REVIEW and to_state == FINANCE_REVIEW:
		doc.programs_approved_by = user
		doc.programs_approved_on = now_datetime()
	elif from_state == FINANCE_REVIEW and to_state == APPROVED:
		if user != "Administrator" and doc.programs_approved_by == user:
			frappe.throw(
				_("You approved {0} for Programs. The Head of Finance's approval has to come from somebody else.").format(frappe.bold(doc.plan_title)),
				title=_("A second approver is needed"),
			)
		doc.finance_approved_by = user
		doc.finance_approved_on = now_datetime()
	elif to_state == DRAFT:
		for field in STAMPS:
			doc.set(field, None)


def supersede_previous(doc):
	"""Called on submit (the Head of Finance's approval): the programme's year has one operative plan."""
	older = frappe.get_all(
		DOCTYPE,
		filters={"program": doc.program, "fiscal_year": doc.fiscal_year, "workflow_state": APPROVED, "docstatus": 1, "name": ["!=", doc.name]},
		pluck="name",
	)
	for name in older:
		frappe.db.set_value(DOCTYPE, name, "workflow_state", SUPERSEDED, update_modified=False)
		frappe.get_doc(DOCTYPE, name).add_comment("Info", _("Superseded by {0}, approved on {1}.").format(doc.name, frappe.format_value(now_datetime(), {"fieldtype": "Datetime"})))


def operative_plan(program: str, fiscal_year: str) -> str | None:
	"""The approved plan for a programme's year, if there is one."""
	if not (program and fiscal_year):
		return None
	return frappe.db.get_value(DOCTYPE, {"program": program, "fiscal_year": fiscal_year, "workflow_state": APPROVED, "docstatus": 1}, "name")


def make_revision(name: str, note: str | None = None):
	"""A new draft copy of an approved plan, owned by the caller. The original stays operative until
	the copy is approved (supersede_previous)."""
	source = frappe.get_doc(DOCTYPE, name)
	source.check_permission("read")
	if source.workflow_state != APPROVED:
		frappe.throw(_("Only the approved plan can be revised; {0} is {1}.").format(frappe.bold(source.plan_title), _(source.workflow_state)), title=_("Not the approved plan"))
	if not frappe.has_permission(DOCTYPE, "create"):
		frappe.throw(_("You may not draw up work plans."), frappe.PermissionError)
	copy = frappe.copy_doc(source)
	copy.update({"revision_of": source.name, "revision_no": (source.revision_no or 1) + 1, "revision_note": note, "workflow_state": DRAFT, "planner": frappe.session.user})
	copy.insert()
	return copy


def refuse_delete(doc):
	"""A plan that has been submitted is part of the record: return it, don't delete it."""
	if (doc.get("workflow_state") or DRAFT) != DRAFT and not frappe.flags.in_test_teardown:
		frappe.throw(_("{0} has been submitted for approval, so it stays on record.").format(frappe.bold(doc.plan_title)), title=_("Keep it on record"))


# --- requisitions against the plan --------------------------------------------------------------

LINE = "FoLT Work Plan Line"
REQUISITION = "Activity Requisition"
# A requisition commits money once it is submitted for approval; a draft is still an idea, and a
# rejected or cancelled one has let the money go.
NOT_COMMITTED = ("", DRAFT, "Rejected")
# What picking a plan line copies onto an empty requisition field: requisition field <- line field.
_CARRIED = {
	"activity_program": "activity_title",
	"activity_template": "activity_template",
	"location": "location",
	"budget_classification": "budget_line",
	"grant_project": "grant_project",
}


def _line(line_name: str):
	return frappe.db.get_value(
		LINE,
		{"name": line_name, "parenttype": DOCTYPE},
		["name", "parent", "line_key", "activity_title", "activity_template", "location", "budget_line", "funding_allocation", "grant_project", *QUARTERS, *CONCEPT_FIELDS],
		as_dict=True,
	)


def link_requisition(doc, method=None):
	"""Activity Requisition validate: a picked plan line fills the requisition in and names its plan.

	Only an approved plan's lines may be picked. A requisition already linked keeps its line when the
	plan is later superseded: it was raised against what was agreed at the time, and budget vs actual
	follows the line into the revision by its line_key.
	"""
	line_name = (doc.get("work_plan_line") or "").strip()
	if not line_name:
		doc.work_plan = None
		return
	line = _line(line_name)
	if not line:
		frappe.throw(_("{0} is not an activity on any work plan.").format(frappe.bold(line_name)), title=_("Unknown plan activity"))
	plan = frappe.db.get_value(DOCTYPE, line.parent, ["name", "program", "fiscal_year", "workflow_state", "plan_title"], as_dict=True)
	before = doc.get_doc_before_save()
	newly_picked = not before or before.get("work_plan_line") != line_name
	if newly_picked and plan.workflow_state != APPROVED:
		frappe.throw(
			_("{0} is not the approved work plan of its programme ({1}). Pick the activity from the approved plan.").format(frappe.bold(plan.plan_title), _(plan.workflow_state)),
			title=_("Not the approved plan"),
		)
	if doc.get("program") and doc.program != plan.program:
		frappe.throw(_("The activity is on {0}'s plan, but this requisition is for {1}.").format(frappe.bold(plan.program), frappe.bold(doc.program)), title=_("Another programme's plan"))
	doc.work_plan = plan.name
	doc.program = plan.program
	if newly_picked:
		for field, source in _CARRIED.items():
			if not doc.get(field) and line.get(source):
				doc.set(field, line.get(source))
		if not doc.get("donor") and doc.get("grant_project"):
			doc.donor = frappe.db.get_value("FoLT Grant Project", doc.grant_project, "donor")
		# The activity's concept note comes too, as a file, once the requisition is saved and has a
		# name to attach it to (carry_concept_note). One the requester attached already stays.
		if not doc.get("concept_note") and has_concept_note(line):
			doc.flags.folt_concept_note_from = line.name


def _committed(line_keys, exclude=None) -> list[dict]:
	"""Requisitions past Draft and not turned down, on any version of these plan lines."""
	if not line_keys:
		return []
	rows = frappe.db.sql(
		f"""
		select r.name, r.budget_amount, r.activity_date, r.workflow_state, l.line_key
		from `tab{REQUISITION}` r join `tab{LINE}` l on l.name = r.work_plan_line and l.parenttype = %(doctype)s
		where r.docstatus < 2 and ifnull(r.workflow_state, '') not in %(not_committed)s
		  and l.line_key in %(keys)s and r.name != %(exclude)s
		""",
		{"doctype": DOCTYPE, "not_committed": NOT_COMMITTED, "keys": tuple(line_keys), "exclude": exclude or ""},
		as_dict=True,
	)
	return rows


def check_requisition(doc, method=None):
	"""Activity Requisition validate: say so when the activity goes over its plan, or is not on it.

	A warning, never a refusal (the user's choice, 2026-12-22): the heads see it as they approve, and
	the plan is revised if the overrun is real. Figures only, read with no permission check, so the
	requester learns what is left without being able to open a plan that is not theirs.
	"""
	if doc.docstatus == 2 or not flt(doc.get("budget_amount")):
		return
	amount = flt(doc.budget_amount)
	if doc.get("work_plan_line"):
		line = _line(doc.work_plan_line)
		fy = frappe.db.get_value(DOCTYPE, line.parent, "fiscal_year")
		quarter = quarter_of(fy, doc.activity_date)
		if not quarter:
			frappe.msgprint(
				_("{0} is planned for fiscal year {1}, but the activity date falls outside it.").format(frappe.bold(line.activity_title), fy),
				title=_("Outside the plan's year"), indicator="orange",
			)
			return
		windows = quarter_windows(fy)
		start, end = windows[quarter - 1]
		others = sum(flt(r.budget_amount) for r in _committed([line.line_key], exclude=doc.name) if r.activity_date and start <= getdate(r.activity_date) <= end)
		planned = flt(line.get(f"q{quarter}"))
		left = planned - others
		if amount > left:
			frappe.msgprint(
				_("{0} asks for {1}. The work plan has {2} left for this activity in Q{3} ({4} planned, {5} already requested).").format(
					frappe.bold(line.activity_title), _money(amount, doc), _money(max(left, 0), doc), quarter, _money(planned, doc), _money(others, doc)
				),
				title=_("Over the work plan"), indicator="orange",
			)
		return
	if doc.get("program"):
		fy = fiscal_year_of(doc.activity_date)
		plan = operative_plan(doc.program, fy)
		if plan:
			frappe.msgprint(
				_("This activity is not on {0}'s approved work plan for {1}. Pick the plan activity it carries out, or have the plan revised.").format(frappe.bold(doc.program), fy),
				title=_("Not in the work plan"), indicator="orange",
			)


# --- budget vs actual ---------------------------------------------------------------------------

# Each view's periods, as the months they cover. A quarterly line's money is known by quarter only,
# so it has a planned figure in a period only when the period is made of whole quarters.
VIEWS = {
	"monthly": [(m, (m,)) for m in MONTHS],
	"quarterly": [(q, QUARTER_MONTHS[q]) for q in QUARTERS],
	"semiannual": [(h, QUARTER_MONTHS[a] + QUARTER_MONTHS[b]) for h, (a, b) in HALVES.items()],
	"annual": [("year", MONTHS)],
}


def _spent(requisitions) -> dict:
	"""Retired spending per requisition: the sanctioned amount of its submitted expense claims."""
	if not requisitions:
		return {}
	rows = frappe.db.sql(
		"""select folt_activity_requisition, sum(total_sanctioned_amount) from `tabExpense Claim`
		   where docstatus = 1 and folt_activity_requisition in %s group by folt_activity_requisition""",
		(tuple(requisitions),),
	)
	return {name: flt(total) for name, total in rows}


def budget_vs_actual(plan, view: str = "quarterly") -> dict:
	"""Planned, committed, spent and remaining, per plan line and per period of the view.

	Committed is what approved-or-pending requisitions ask for; spent is what their floats have
	retired. Both fall in the month of the activity's date. A requisition for the programme's year
	that names no plan activity is shown as unplanned, beneath the lines: money that went out of the
	plan is exactly what a budget-vs-actual has to show.

	In the monthly view a line planned by quarter has no planned figure for a month (None, and so no
	remaining or burn): its money was never split. `unphased` counts those lines, so the screen can
	say where their money shows.
	"""
	if view not in VIEWS:
		frappe.throw(_("Choose monthly, quarterly, semiannual or annual."))
	windows = month_windows(plan.fiscal_year)

	def month_key(date):
		if not date:
			return None
		day = getdate(date)
		for n, (start, end) in enumerate(windows):
			if start <= day <= end:
				return MONTHS[n]
		return None

	keys = [l.line_key for l in plan.lines if l.line_key]
	committed = _committed(keys)
	unplanned = frappe.db.sql(
		f"""select r.name, r.budget_amount, r.activity_date, r.activity_program from `tab{REQUISITION}` r
		    where r.program = %(program)s and r.docstatus < 2 and ifnull(r.workflow_state, '') not in %(not_committed)s
		      and ifnull(r.work_plan_line, '') = '' and r.activity_date between %(start)s and %(end)s""",
		{"program": plan.program, "not_committed": NOT_COMMITTED, "start": windows[0][0], "end": windows[-1][1]},
		as_dict=True,
	)
	spent = _spent([r.name for r in committed] + [r.name for r in unplanned])

	def empty():
		return {m: {"committed": 0.0, "spent": 0.0} for m in MONTHS}

	def add(cells, r):
		m = month_key(r.activity_date)
		if m:
			cells[m]["committed"] += flt(r.budget_amount)
			cells[m]["spent"] += spent.get(r.name, 0)

	by_key = {key: empty() for key in keys}
	for r in committed:
		if r.line_key in by_key:
			add(by_key[r.line_key], r)
	off_plan = empty()
	for r in unplanned:
		add(off_plan, r)

	def planned_in(line, months):
		"""What a line plans for these months, or None when it is phased more coarsely than that."""
		if line is None:
			return None
		if line.get("phasing") == MONTHLY:
			return sum(flt(line.get(m)) for m in months)
		total = 0.0
		for q, q_months in QUARTER_MONTHS.items():
			inside = set(q_months) & set(months)
			if inside and inside != set(q_months):
				return None
			if inside:
				total += flt(line.get(q))
		return total

	def cell(planned, cells, months):
		c = {"planned": planned, "committed": sum(cells[m]["committed"] for m in months), "spent": sum(cells[m]["spent"] for m in months)}
		c["remaining"] = None if planned is None else planned - c["committed"]
		c["burn"] = round(100 * c["spent"] / planned, 1) if planned else None
		return c

	periods = VIEWS[view]
	lines, totals_planned, unphased = [], {p: 0.0 for p, _m in periods}, 0
	all_cells = empty()
	for line in plan.lines:
		cells = by_key.get(line.line_key) or empty()
		for m in MONTHS:
			for k in ("committed", "spent"):
				all_cells[m][k] += cells[m][k]
		row_periods = {}
		for period, months in periods:
			planned = planned_in(line, months)
			row_periods[period] = cell(planned, cells, months)
			if planned is not None:
				totals_planned[period] += planned
		if view == "monthly" and line.get("phasing") != MONTHLY and flt(line.annual):
			unphased += 1
		lines.append({
			"line": line.name, "line_key": line.line_key, "activity_title": line.activity_title, "phasing": line.get("phasing") or QUARTERLY,
			"budget_line": line.budget_line, "funding_allocation": line.funding_allocation, "periods": row_periods,
		})
	for m in MONTHS:
		for k in ("committed", "spent"):
			all_cells[m][k] += off_plan[m][k]
	totals = {}
	for period, months in periods:
		t = cell(totals_planned[period], all_cells, months)
		if unphased:
			# Part of the period's money is planned by quarter and not in this figure: no remaining.
			t["remaining"], t["burn"] = None, None
		totals[period] = t
	return {
		"view": view,
		"periods": [{"key": period, "label": _period_label(period, windows, months),
		             "start": str(windows[MONTHS.index(months[0])][0]), "end": str(windows[MONTHS.index(months[-1])][1])}
		            for period, months in periods],
		"lines": lines,
		"unplanned": {"count": len(unplanned), "periods": {p: cell(None, off_plan, months) for p, months in periods}},
		"totals": totals,
		"unphased": unphased,
	}


def _period_label(period, windows, months):
	if period == "year":
		return _("Year")
	if period.startswith("m"):
		return windows[MONTHS.index(months[0])][0].strftime("%b %Y")
	return period.upper()


def plan_lines(program: str, date=None) -> list[dict]:
	"""The approved plan's activities for a programme, for a requisition to pick from. With a date,
	each says what is left for it in that date's quarter."""
	fy = fiscal_year_of(date or frappe.utils.nowdate())
	plan_name = operative_plan(program, fy)
	if not plan_name:
		return []
	plan = frappe.get_doc(DOCTYPE, plan_name)
	quarter = quarter_of(fy, date) if date else None
	committed = _committed([l.line_key for l in plan.lines])
	out = []
	for line in plan.lines:
		row = {"name": line.name, "activity_title": line.activity_title, "budget_line": line.budget_line, "location": line.location,
		       "planned_start": str(line.planned_start) if line.planned_start else None, "annual": flt(line.annual), "plan": plan.name,
		       "plan_title": plan.plan_title, "quarter": quarter, "left": None, "concept_note": has_concept_note(line)}
		if quarter:
			start, end = quarter_windows(fy)[quarter - 1]
			used = sum(flt(r.budget_amount) for r in committed if r.line_key == line.line_key and r.activity_date and start <= getdate(r.activity_date) <= end)
			row["left"] = flt(line.get(f"q{quarter}")) - used
		out.append(row)
	return out


# --- concept notes ------------------------------------------------------------------------------


def has_concept_note(line) -> bool:
	"""A line has a concept note when any part of one is written, or a file is attached."""
	return any((line.get(f) or "").strip() for f, _label in CONCEPT_NOTE) or bool(line.get("concept_note"))


def has_written_note(line) -> bool:
	return any((line.get(f) or "").strip() for f, _label in CONCEPT_NOTE)


def concept_note_pdf(plan, line) -> bytes:
	"""The written concept note of one plan line, as the PDF a requisition carries."""
	from frappe.utils.pdf import get_pdf

	from folt_customizations.print_formats import _read

	html = frappe.render_template(
		"folt_customizations/print_format_templates/folt_concept_note.html",
		{"plan": plan, "row": line, "css": _read("folt_form.css")},
	)
	return get_pdf(html, {"page-size": "A4"})


def carry_concept_note(doc, method=None):
	"""Activity Requisition on_update: attach the picked activity's concept note.

	A written note is rendered to PDF; otherwise the file on the line is copied, so the requisition
	holds its own file and nobody needs to read the plan to open it. The requisition's concept note
	rule (activity_requisition.track_approvals) is then met without writing the note twice; the
	requester may replace the file like any attachment.
	"""
	line_name = doc.flags.pop("folt_concept_note_from", None)
	if not line_name or doc.get("concept_note"):
		return
	line = frappe.get_doc(LINE, line_name)
	plan = frappe.get_doc(DOCTYPE, line.parent)
	stem = frappe.scrub(line.activity_title or "activity")[:60] or "activity"
	if has_written_note(line):
		content, file_name = concept_note_pdf(plan, line), f"concept-note-{stem}.pdf"
	else:
		source = frappe.get_all("File", filters={"file_url": line.concept_note}, fields=["name", "file_name"], limit=1)
		if not source:
			return
		content = frappe.get_doc("File", source[0].name).get_content()
		file_name = source[0].file_name
	f = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"attached_to_doctype": doc.doctype,
			"attached_to_name": doc.name,
			"attached_to_field": "concept_note",
			"is_private": 1,
			"content": content,
		}
	).insert(ignore_permissions=True)
	doc.db_set("concept_note", f.file_url, update_modified=False)
