"""Work plans are private to their planner until submitted (ADR-010, the user's choice 2026-12-22).

A planner drafts, reworks and abandons plans without anybody watching; that is what makes the
workspace personal. Once a plan is submitted it is a request for money, and the people who decide
on it -- and those who audit the decision -- must see it. Once approved it is the programme's
operative plan, and the programme team reads it: their requisitions are measured against it.

  - Draft (including a plan returned for revision): its planner only.
  - Submitted, approved or superseded: also REVIEWERS.
  - Approved or superseded: also TEAM, to read.

Administrator always passes. Background jobs and seeders run with ignore_permissions. The same
two hooks as salary_slip_access.py: one for lists, counts and reports, one for a single plan
(form, print, PDF, API, and Frappe's choice of who receives a workflow-action email).
"""

import frappe

from folt_customizations.work_plan import AGREED, DOCTYPE, DRAFT

REVIEWERS = {"Head of Programs", "Head of Finance", "System Manager", "Auditor"}
TEAM = {"Program Manager", "Program Officer", "M&E Officer"}


def work_plan_query(user=None):
	user = user or frappe.session.user
	if user == "Administrator":
		return ""
	who = frappe.db.escape(user)
	table = f"`tab{DOCTYPE}`"
	parts = [f"{table}.planner = {who}", f"{table}.owner = {who}"]
	roles = set(frappe.get_roles(user))
	if roles & REVIEWERS:
		parts.append(f"ifnull({table}.workflow_state, '') not in ('', {frappe.db.escape(DRAFT)})")
	elif roles & TEAM:
		agreed = ", ".join(frappe.db.escape(s) for s in AGREED)
		parts.append(f"{table}.workflow_state in ({agreed})")
	return "(" + " or ".join(parts) + ")"


def may_see(doc, user) -> bool:
	if user == "Administrator" or doc.is_new():
		return True
	stored = frappe.db.get_value(DOCTYPE, doc.name, ["planner", "owner", "workflow_state"], as_dict=True) or doc
	if user in (stored.get("planner"), stored.get("owner")):
		return True
	# The stored state, not the one in hand: a Head returning a plan to Draft is checked for write
	# after the new state is set, and a client must not open a draft by claiming another state.
	state = stored.get("workflow_state") or DRAFT
	roles = set(frappe.get_roles(user))
	if state != DRAFT and roles & REVIEWERS:
		return True
	return state in AGREED and bool(roles & TEAM)


def work_plan_permission(doc, ptype=None, user=None, debug=False):
	# frappe 16 treats any falsy answer as a denial; True means "the role permissions decide".
	user = user or frappe.session.user
	if isinstance(doc, str):
		doc = frappe.get_doc(DOCTYPE, doc)
	return may_see(doc, user)
