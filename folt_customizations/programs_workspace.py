"""Programs › My workspace, server half (folt-workflow-ui /programs/workspace; BFF package `programs`;
ADR-010).

A person's own planning desk: the annual work plans they are drafting, the ones waiting on them to
approve, the approved plans of their programmes with how the money is going this quarter, and the
planned activities coming up that nobody has raised a requisition for yet.

Nothing here decides anything. Plans are FoLT Work Plan documents, saved as the person asking, moved
by their workflow's own transitions; who sees which plan is work_plan_access.py's rule, which every
query here goes through (frappe.get_list, check_permission). The rules a plan must meet are
work_plan.py's. This module is the allow-listed edge: one call per screen, composed.
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, nowdate

from folt_customizations import work_plan as wp
from folt_customizations.portal_common import PROTECTED, _may_make, act_on, attach_file, link_search as _link_search, parse_json, record_view, save_doc
from folt_customizations.programs_portal import _doc_link_pairs, link_titles
from folt_customizations.work_plan_access import REVIEWERS

PLANNERS = ("Program Manager", "Program Officer", "M&E Officer", "Head of Programs")
READERS = (*PLANNERS, *REVIEWERS)

# What a plan form may link to: the programme's masters and the ERPNext records they point at.
LINK_TARGETS = {
	"FoLT Program", "Fiscal Year", "FoLT Activity Template", "FoLT Location", "FoLT Objective", "FoLT Output",
	"FoLT Indicator", "FoLT Budget Line", "FoLT Funding Allocation", "Employee", "Company", "Currency",
}
_ACTIVE_MASTERS = LINK_TARGETS - {"Fiscal Year", "Employee", "Company", "Currency"}

# The server's to set: the planner, the revision chain, every total, the approvals.
_PROTECTED = (
	*PROTECTED, "planner", "planner_name", "revision_of", "revision_no", "envelope", "unallocated",
	"total_q1", "total_q2", "total_q3", "total_q4", "total_h1", "total_h2", "total_annual", *wp.STAMPS,
)

_LIST_FIELDS = ["name", "plan_title", "program", "fiscal_year", "workflow_state", "docstatus", "planner", "planner_name", "total_annual",
                "envelope", "revision_no", "revision_of", "folt_rejection_reason", "modified"]
_PENDING = (wp.PROGRAMS_REVIEW, wp.FINANCE_REVIEW)
COMING_UP_DAYS = 30


def _work_plan(doctype):
	"""The BFF's shared edge names the doctype on every document call; here it can only be one."""
	if doctype != wp.DOCTYPE:
		frappe.throw(_("{0} is not part of the Programs workspace.").format(doctype), frappe.PermissionError)


def _only_readers():
	if not set(frappe.get_roles()) & set(READERS):
		frappe.throw(_("The Programs workspace is open to the programme, finance and audit roles only."), frappe.PermissionError)


def _plain(row):
	return {k: (str(v) if hasattr(v, "isoformat") else v) for k, v in row.items()}


# --- the workspace ------------------------------------------------------------------------------


@frappe.whitelist()
def workspace():
	"""Everything My workspace shows, for the person asking, in one call."""
	_only_readers()
	user = frappe.session.user
	today = getdate(nowdate())
	fy = wp.fiscal_year_of(today)
	employee = frappe.db.get_value("Employee", {"user_id": user, "status": "Active"})

	plans = frappe.get_list(wp.DOCTYPE, filters={"docstatus": ["<", 2]}, fields=_LIST_FIELDS, order_by="modified desc", limit_page_length=300)
	mine = [p for p in plans if p.planner == user]

	waiting = []
	for p in plans:
		if p.workflow_state in _PENDING:
			moves = _may_make(frappe.get_doc(wp.DOCTYPE, p.name))
			if moves:
				waiting.append({**_plain(p), "actions": [m.action for m in moves]})

	managed = set(frappe.get_all("FoLT Program", filters={"program_manager": employee}, pluck="name")) if employee else set()
	my_programmes = managed | {p.program for p in mine}

	approved, coming_up = [], []
	quarter = f"q{wp.quarter_of(fy, today)}" if fy else None
	for p in plans:
		if p.workflow_state != wp.APPROVED or not (p.planner == user or p.program in my_programmes):
			continue
		doc = frappe.get_doc(wp.DOCTYPE, p.name)
		bva = wp.budget_vs_actual(doc, "quarterly")
		approved.append({**_plain(p), "quarter": quarter if doc.fiscal_year == fy else None,
		                 "now": bva["totals"].get(quarter) if doc.fiscal_year == fy and quarter else None, "year": _year(bva)})
		coming_up += _coming_up(doc, today)
	coming_up.sort(key=lambda r: (not r["overdue"], r["planned_start"]))

	programmes = []
	for name in sorted(my_programmes):
		programmes.append({"name": name, "managed": name in managed, "operative_plan": wp.operative_plan(name, fy) if fy else None})

	return {
		"user": user,
		"fiscal_year": fy,
		"fiscal_years": frappe.get_all("Fiscal Year", filters={"disabled": 0}, pluck="name", order_by="year_start_date desc"),
		"quarter": quarter,
		"can_plan": bool(frappe.has_permission(wp.DOCTYPE, "create")),
		# Start requisition is offered only to whoever may raise one (the Employee role on FoLT).
		"can_requisition": bool(frappe.has_permission("Activity Requisition", "create")),
		"waiting": waiting,
		"drafts": [_plain(p) for p in mine if p.workflow_state == wp.DRAFT],
		"submitted": [_plain(p) for p in mine if p.workflow_state in _PENDING],
		"approved": approved,
		"coming_up": coming_up[:20],
		"programmes": programmes,
		# Every plan the person may see, for the "All plans" list: their own and the agreed ones.
		"plans": [_plain(p) for p in plans],
	}


def _year(bva):
	t = bva["totals"]
	return {k: sum(t[q][k] for q in t) for k in ("planned", "committed", "spent")}


def _coming_up(plan, today):
	"""Planned activities starting within COMING_UP_DAYS, or already started in the last as many,
	that have no requisition yet. The second kind is overdue: the plan said it would be under way."""
	keys = [l.line_key for l in plan.lines]
	raised = {r.line_key for r in wp._committed(keys)}
	drafts = set()
	if keys:
		drafts = {
			r[0]
			for r in frappe.db.sql(
				f"""select l.line_key from `tab{wp.REQUISITION}` r join `tab{wp.LINE}` l on l.name = r.work_plan_line
				    where r.docstatus = 0 and ifnull(r.workflow_state, '') in ('', %s) and l.line_key in %s""",
				(wp.DRAFT, tuple(keys)),
			)
		}
	out = []
	for line in plan.lines:
		if not line.planned_start or line.line_key in raised:
			continue
		start = getdate(line.planned_start)
		if add_days(today, -COMING_UP_DAYS) <= start <= add_days(today, COMING_UP_DAYS):
			quarter = wp.quarter_of(plan.fiscal_year, start)
			out.append({
				"plan": plan.name, "plan_title": plan.plan_title, "program": plan.program, "line": line.name,
				"activity_title": line.activity_title, "planned_start": str(start), "planned_end": str(line.planned_end) if line.planned_end else None,
				"amount": flt(line.get(f"q{quarter}")) if quarter else 0, "overdue": start < today, "drafted": line.line_key in drafts,
			})
	return out


# --- a plan -------------------------------------------------------------------------------------


@frappe.whitelist()
def defaults(program, fiscal_year):
	"""What a new plan for this programme and year starts from: its funding, its quarters, and what
	already exists for it (the operative plan, and any draft of the person's own)."""
	_only_readers()
	frappe.has_permission("FoLT Program", "read", doc=program, throw=True)
	company = frappe.defaults.get_user_default("Company") or frappe.db.get_default("company")
	return {
		"program": program,
		"fiscal_year": fiscal_year,
		"company": company,
		"currency": frappe.get_cached_value("Company", company, "default_currency") if company else None,
		"quarters": _quarters(fiscal_year),
		"months": _months(fiscal_year),
		"allocations": [_plain(a) for a in wp.allocations(program, fiscal_year)],
		"operative_plan": wp.operative_plan(program, fiscal_year),
		"my_drafts": frappe.get_list(wp.DOCTYPE, filters={"program": program, "fiscal_year": fiscal_year, "planner": frappe.session.user, "workflow_state": wp.DRAFT}, pluck="name"),
	}


def _months(fiscal_year):
	"""Months 1..12 of the fiscal year, labelled by their calendar month ("Jul 2026")."""
	return [{"key": f"m{n}", "label": start.strftime("%b %Y"), "start": str(start), "end": str(end)} for n, (start, end) in enumerate(wp.month_windows(fiscal_year), start=1)]


def _quarters(fiscal_year):
	return [{"key": f"q{n}", "label": f"Q{n}", "start": str(s), "end": str(e)} for n, (s, e) in enumerate(wp.quarter_windows(fiscal_year), start=1)]


@frappe.whitelist()
def record(doctype, name):
	"""A plan with what its screen needs: the document, the moves this person may make, signatures,
	timeline, files and print formats (record_view), plus its quarters, each allocation's headroom,
	and the versions it belongs to."""
	_only_readers()
	_work_plan(doctype)
	view = record_view(wp.DOCTYPE, name)
	doc = frappe.get_doc(wp.DOCTYPE, name)
	planned = wp._planned_by_allocation(doc)
	view["quarters"] = _quarters(doc.fiscal_year)
	view["months"] = _months(doc.fiscal_year)
	view["allocations"] = [{**_plain(a), "planned": planned.get(a.name, 0.0), "left": flt(a.amount) - planned.get(a.name, 0.0)} for a in wp.allocations(doc.program, doc.fiscal_year)]
	view["link_titles"] = link_titles(_doc_link_pairs(doc))
	view["versions"] = _versions(doc)
	view["deletable"] = view["permissions"]["delete"] and (doc.workflow_state or wp.DRAFT) == wp.DRAFT
	view["revisable"] = doc.workflow_state == wp.APPROVED and bool(frappe.has_permission(wp.DOCTYPE, "create"))
	return view


def _versions(doc):
	"""The revision chain this plan is part of, oldest first, as far as the person may see it."""
	root = doc
	seen = {doc.name}
	while root.revision_of and root.revision_of not in seen:
		seen.add(root.revision_of)
		parent = frappe.db.get_value(wp.DOCTYPE, root.revision_of, ["name", "revision_of"], as_dict=True)
		if not parent:
			break
		root = parent
	chain, frontier = [root.name], [root.name]
	while frontier:
		children = frappe.get_all(wp.DOCTYPE, filters={"revision_of": ["in", frontier]}, pluck="name")
		children = [c for c in children if c not in chain]
		chain += children
		frontier = children
	visible = frappe.get_list(wp.DOCTYPE, filters={"name": ["in", chain]}, fields=["name", "revision_no", "workflow_state", "docstatus", "planner_name", "modified"], order_by="revision_no asc, creation asc")
	return [_plain(v) for v in visible]


@frappe.whitelist(methods=["POST"])
def save(doctype, doc, name=None):
	"""Save a plan (new or existing). Never moves it: Submit is a workflow step (act)."""
	_only_readers()
	_work_plan(doctype)
	target = save_doc(wp.DOCTYPE, doc, name, protected=_PROTECTED)
	return {"name": target.name}


@frappe.whitelist(methods=["POST"])
def act(doctype, name, action, transition=None, reason=None, signature=None, remember=0):
	"""A workflow step (with the turn-down reason and approval signature), or delete a draft."""
	_only_readers()
	_work_plan(doctype)
	if action not in ("transition", "delete"):
		frappe.throw(_("A work plan moves only by its approval steps."), frappe.PermissionError)
	return act_on(wp.DOCTYPE, name, action, transition, reason, signature, remember)


@frappe.whitelist(methods=["POST"])
def revise(name, note=None):
	"""Start a revision of the approved plan: a new draft of your own, the original still operative."""
	_only_readers()
	return {"name": wp.make_revision(name, (note or "").strip() or None).name}


@frappe.whitelist()
def budget_vs_actual(name, view="quarterly"):
	"""Planned, committed, spent and remaining for a plan, by month, quarter, half or year."""
	_only_readers()
	doc = frappe.get_doc(wp.DOCTYPE, name)
	doc.check_permission("read")
	return wp.budget_vs_actual(doc, view)


@frappe.whitelist()
def plan_lines(program, date=None):
	"""The approved plan's activities a requisition for `program` may carry out, with what is left
	for each in the quarter of `date`. Open to whoever may raise a requisition: it shows titles and
	figures, not the plan."""
	if not frappe.has_permission(wp.REQUISITION, "create"):
		frappe.throw(_("You do not raise activity requisitions."), frappe.PermissionError)
	return wp.plan_lines(program, date)


@frappe.whitelist(methods=["POST"])
def attach(doctype, docname):
	_only_readers()
	_work_plan(doctype)
	return attach_file(wp.DOCTYPE, docname)


@frappe.whitelist()
def link_search(doctype, txt="", filters=None, page_length=20):
	"""Frappe's link search over what a plan links to. Masters offer active records only."""
	_only_readers()
	if doctype not in LINK_TARGETS:
		frappe.throw(_("{0} is not searched from the workspace.").format(doctype), frappe.PermissionError)
	flt_ = parse_json(filters) or {}
	if doctype in _ACTIVE_MASTERS:
		flt_ = {**flt_, "is_active": 1} if isinstance(flt_, dict) else [*flt_, [doctype, "is_active", "=", 1]]
	if doctype == "FoLT Budget Line":
		flt_ = {**flt_, "is_group": 0} if isinstance(flt_, dict) else [*flt_, [doctype, "is_group", "=", 0]]
	return _link_search(doctype, txt, flt_ or None, cint(page_length) or 20)
