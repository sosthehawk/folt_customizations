"""The server half of /folt: one read model per screen, and the only write path the SPA has.

THE SPA OWNS A PATCH, NEVER A DOCUMENT. The Desk posts whole documents and gets away with it
because frappe's form keeps every row and every hidden field in step; a lighter client that did
the same would delete every child row it had not loaded (frappe removes rows missing from a save),
silently drop rows whose names it invented, and re-send a committee colleague's score as a new row
that enforce_self_scoring then blames on the sender. So nothing here accepts a document. `save`,
`act` and `create` accept a patch -- scalar values plus explicit row operations -- which is applied
to a document loaded from the database, against step_forms.STEP_FORMS, and refused field by field
with the field's name in the message when it is not what the step takes.

ONE REQUEST PER STEP. "Save & Approve" is a single call. It has to be: frappe's apply_workflow
opens with `load_from_db()` and discards any edit not already saved (frappe/model/workflow.py),
and workflow_access keys a turn-down's reason on the document's `modified`, so any save between
parking a reason and taking the action loses it. `act` therefore saves, parks the reason against
the version it just wrote, and transitions -- in that order, in one transaction, so a refusal at
any point rolls back all of it. Neither frappe's save nor apply_workflow commits.

WHAT IS NOT DONE HERE. apply_workflow is called verbatim, never re-implemented: it re-checks the
transition's role and self-approval, applies `update_field`, saves or submits and writes the
Workflow comment the timeline reads, so an action taken here is indistinguishable from one taken
in the Desk. Every guard -- the custodian, the reason, every controller rule -- stays where it is.
The step's field values ride on a transition only when the actor holds the state's custodian role;
where they do not (the Executive Director approving a float out of the Finance Officer's `Checked`)
the step is act-only and a value sent with it is refused rather than dropped.
"""

import json
from urllib.parse import quote

import frappe
from frappe import _
from frappe.model.workflow import (
	apply_workflow,
	get_transitions,
	get_workflow,
	get_workflow_name,
	has_approval_access,
)
# Imported explicitly: `frappe.sessions` is not bound on the package unless something else has
# imported it first (see www/folt.py).
from frappe.sessions import get_csrf_token
from frappe.utils import cint, flt, getdate

from folt_customizations import activity_chain, approval_signatures, masterdata, procurement_chain, sourcing, step_forms, workflow_shape
from folt_customizations.activity_title import ref_field as activity_ref_field
from folt_customizations.portal_common import complete_item_rows, distinct_moves, print_formats
from folt_customizations.request_title import chain_title_field, first_title, title_fields
from folt_customizations.document_guide import _documents, get_guide, guide_map
from folt_customizations.folt_customizations.page.folt_tasks.folt_tasks import _fields, _row
from folt_customizations.float_lifecycle import FUNDED_FLOAT_STATES
from folt_customizations.supplier_portal import desk_app_visible
from folt_customizations.workflow_access import forget_held_reason, is_turn_down, park_reason

ADMINISTRATOR = "Administrator"


# --- booting a client served from elsewhere -----------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["GET"])
def boot() -> dict:
	"""Who is signed in, and the CSRF token their writes must carry -- for a client NOT rendered here.

	/folt gets this payload rendered into its page by www/folt.py. The separately deployed React
	client (folt-workflow-ui, its own container proxying /api on the same origin) is static files
	and has no server render to carry it, so it asks once at start-up and again after signing in.

	GET on purpose: frappe checks the CSRF header only on unsafe methods (auth.validate_csrf_token),
	and this is how the client gets the token in the first place. Guests are answered rather than
	refused, so "nobody is signed in" reads as data and not as a 403 the client has to interpret.
	A non-staff user (a supplier, a Website User) gets the token too, but no roles: the React client
	gives a supplier its own sections (supplier_portal.portal_overview / save_quotation), and a save
	is a POST Frappe checks the token on. The token is the session's own, so handing it to the
	session's holder discloses nothing. The /folt client still refuses non-staff (www/folt.py).
	NOTHING SENSITIVE GOES IN HERE -- the same rule as www/folt.py's boot payload.
	"""
	user = frappe.session.user
	if user == "Guest":
		return {"user": "Guest", "is_staff": False}
	out = {
		"user": user,
		"full_name": frappe.utils.get_fullname(user),
		"is_staff": desk_app_visible(),
		"sitename": frappe.local.site,
	}
	if out["is_staff"]:
		out["roles"] = frappe.get_roles()
		# The person menu offers "Switch user" only to those frappe would let impersonate.
		out["can_impersonate"] = bool(frappe.has_permission("User", "impersonate"))
	# Set by frappe's impersonate() on the new session: whose session this really is.
	out["impersonated_by"] = (frappe.session.data or {}).get("impersonated_by") or None
	out["csrf_token"] = get_csrf_token()
	return out


# --- reading ------------------------------------------------------------------------------------


@frappe.whitelist()
def catalogue() -> list[dict]:
	"""The workflows this user can read: their lanes, how many documents sit in each state, and
	whether they can start one here. The Workflows screen and the state chips' tones."""
	out = []
	for doctype, guided in guide_map(only_permitted=True).items():
		# Master records have workflows too (masterdata.py); they are Programs master data, not
		# documents this app moves along a chain.
		if doctype not in step_forms.SPA_DOCTYPES:
			continue
		state_field = guided["state_field"]
		counts = {
			row.get(state_field): row.get("COUNT(*)")
			for row in frappe.get_list(doctype, fields=[state_field, {"COUNT": "*"}], group_by=state_field)
		}
		out.append(
			{
				"doctype": doctype,
				"label": _(doctype),
				"lanes": guided["lanes"],
				"off_path": guided["off_path"],
				"chain": guided["chain"],
				"counts": counts,
				"tones": state_tones(doctype),
				"can_create": doctype in step_forms.CREATE_FORMS and bool(frappe.has_permission(doctype, "create")),
			}
		)
	# The two procurement documents with no workflow and so no guide: the RFQ that opens a
	# competition and the bids that answer it. The chain starts there, so a buyer needs somewhere
	# in the SPA to find -- and, for the RFQ, to raise -- them.
	for doctype in ("Request for Quotation", "Supplier Quotation"):
		if not frappe.has_permission(doctype, "read"):
			continue
		by_status = {
			row.get("docstatus"): row.get("COUNT(*)")
			for row in frappe.get_list(doctype, fields=["docstatus", {"COUNT": "*"}], group_by="docstatus")
		}
		out.append(
			{
				"doctype": doctype,
				"label": _(doctype),
				"lanes": [],
				"off_path": {},
				"chain": None,
				"counts": {name: by_status.get(status, 0) for status, name in _DOCSTATUS_NAMES.items()},
				"tones": {"Draft": "plain", "Submitted": "ok", "Cancelled": "danger"},
				"can_create": doctype in step_forms.CREATE_FORMS and bool(frappe.has_permission(doctype, "create")),
			}
		)
	return out


_DOCSTATUS_NAMES = {0: "Draft", 1: "Submitted", 2: "Cancelled"}


@frappe.whitelist()
def documents(doctype: str, state: str | None = None, query: str = "", start: int = 0, limit: int = 20) -> dict:
	"""One workflow's documents, newest first, in the same row shape as My Tasks."""
	_serves(doctype)
	if not frappe.has_permission(doctype, "read"):
		return {"rows": [], "more": False}

	limit = min(cint(limit) or 20, 50)
	start = cint(start)
	shaped = workflow_shape.shape(doctype)
	state_field = shaped["state_field"] if shaped else None
	meta = frappe.get_meta(doctype)

	filters = {}
	if state and state_field:
		filters[state_field] = state
	elif state and not shaped:
		filters["docstatus"] = {"Draft": 0, "Submitted": 1, "Cancelled": 2}.get(state, 0)

	or_filters = None
	if query:
		like = f"%{query.strip()}%"
		or_filters = [["name", "like", like]]
		for field in _title_fields(meta):
			or_filters.append([field, "like", like])
		# Every document of one activity is found by its requisition's number, too.
		ref = activity_ref_field(doctype)
		if ref and ref != "name" and meta.has_field(ref):
			or_filters.append([ref, "like", like])

	if shaped:
		fields = _fields(doctype, state_field)
	else:
		fields = ["name", "owner", "modified", "docstatus"] + _title_fields(meta)

	found = frappe.get_list(
		doctype,
		filters=filters,
		or_filters=or_filters,
		fields=fields,
		order_by="modified desc",
		limit_start=start,
		limit_page_length=limit + 1,
	)
	rows = found[:limit]
	if shaped:
		shaped_rows = [_row(doctype, shaped, shaped["roles_by_state"], row, state_field) for row in rows]
	else:
		shaped_rows = [_plain_row(doctype, meta, row) for row in rows]
	return {"rows": shaped_rows, "more": len(found) > limit}


def _plain_row(doctype, meta, row) -> dict:
	from frappe.utils import date_diff, nowdate

	return {
		"doctype": doctype,
		"name": row.name,
		"title": first_title(row, _title_fields(meta)) or row.name,
		"state": _DOCSTATUS_NAMES[row.docstatus],
		"lane": None,
		"of": 0,
		"step_label": None,
		"waiting_on": [],
		"owner": row.owner,
		"owner_name": frappe.get_cached_value("User", row.owner, "full_name") or row.owner,
		"modified": str(row.modified),
		"age_days": date_diff(nowdate(), row.modified),
		"amount": None,
		"currency_field": None,
	}


@frappe.whitelist()
def document(doctype: str, name: str) -> dict:
	"""Everything the document screen shows, in one call.

	`guide` is document_guide.get_guide unchanged -- the Desk's own read model, so the tracker,
	timeline and checklist here and in the Desk cannot disagree. What is added is what the Desk
	still works out in the browser: which actions THIS user can take (`actions`, with frappe's own
	self-approval rule applied), what this step lets them edit (`form`), and the read-only details.
	"""
	_serves(doctype)
	frappe.has_permission(doctype, doc=name, throw=True)
	doc = frappe.get_doc(doctype, name)

	workflow_name = get_workflow_name(doctype)
	guide = get_guide(doctype, name) if workflow_name else _unguided(doc)
	state = guide.get("state")

	return {
		"doctype": doctype,
		"name": doc.name,
		"title": _title_of(doc),
		"modified": str(doc.modified),
		"docstatus": doc.docstatus,
		"owner": doc.owner,
		"owner_name": frappe.get_cached_value("User", doc.owner, "full_name") or doc.owner,
		"state": state,
		"tones": state_tones(doctype),
		"guide": guide,
		"actions": actions_for(doc),
		"form": form_for(doc),
		"summary": summary_for(doc),
		"context": context_for(doc),
		"desk_url": f"/desk/{frappe.scrub(doctype).replace('_', '-')}/{quote(doc.name)}",
		# Whether `delete` would succeed for this reader, so the screen offers it only then.
		"deletable": _why_not_deletable(doc) is None,
		# Who signed each step so far, and the reader's own signature to prefill the pad with.
		**approval_signatures.document_payload(doctype, doc.name),
		**_files_and_print(doc),
	}


# A salary slip is printed only through hr_portal.payslip_pdf (its own format, its own guard) and
# carries no papers of its own; every other document prints and takes files as in the Desk.
_OWN_PRINT = {"Salary Slip"}


def _files_and_print(doc) -> dict:
	"""The files on a document and how it prints, as the Procurement and Finance screens show them.

	`attachments` is every File on the document (the evidence fields' too, as the Desk sidebar
	lists them). `may_attach` is Frappe's own gate for upload_file: write on the document.
	`can_print` is the print right; Frappe's download_pdf also lets a reader print, so this
	decides whether the screen offers it, not whether the PDF could be had.
	"""
	if doc.doctype in _OWN_PRINT:
		return {"attachments": [], "may_attach": False, "print_formats": [], "can_print": False}
	from frappe.desk.form.load import get_attachments

	return {
		"attachments": [
			{"name": f.get("name"), "file_name": f.get("file_name"), "file_url": f.get("file_url"), "is_private": f.get("is_private")}
			for f in get_attachments(doc.doctype, doc.name)
		],
		"may_attach": bool(frappe.has_permission(doc.doctype, "write", doc=doc)),
		"print_formats": print_formats(doc.doctype),
		"can_print": bool(frappe.has_permission(doc.doctype, "print", doc=doc)) and _printable_status(doc),
	}


def _printable_status(doc) -> bool:
	"""frappe's own status gate on printing (validate_print_permission): a cancelled document
	prints only with Print Settings' allow_print_for_cancelled, a draft only with
	allow_print_for_draft. Mirrored so the screen hides Print rather than offering a 403."""
	if doc.docstatus == 2:
		return bool(frappe.db.get_single_value("Print Settings", "allow_print_for_cancelled"))
	if doc.docstatus == 0 and doc.meta.is_submittable:
		return bool(frappe.db.get_single_value("Print Settings", "allow_print_for_draft"))
	return True


def _unguided(doc) -> dict:
	"""The part of a guide a document with no workflow still has: its hand-offs and its route."""
	state = _state_of(doc)
	return {
		"doctype": doc.doctype,
		"name": doc.name,
		"state": state,
		"docstatus": doc.docstatus,
		"steps": [],
		"lane": None,
		"of": 0,
		"at_optional": None,
		"off_path": None,
		"chain": None,
		"handoffs": procurement_chain.handoffs_for(doc),
		"note": procurement_chain.route_note(doc) or _rfq_note(doc),
		"waiting_for": {"roles": [], "approvers": [], "unassigned": False},
		"can_act": False,
		"timeline": [],
		"documents": [],
		"blocked_by": [],
		"rejection_reason": None,
	}


def _rfq_note(doc) -> str | None:
	"""Where a request for quotation is, in the one sentence its form was missing."""
	if doc.doctype != "Request for Quotation":
		return None
	if doc.docstatus == 0:
		if doc.has_permission("submit"):
			return _("When it is sent, every supplier with Send email ticked is emailed a link to quote on the supplier portal.")
		return _("Sending it to the suppliers needs a Purchase Manager. Prepare it here and ask them to send it.")
	if doc.docstatus == 1:
		quoted = sum(1 for row in doc.suppliers or [] if row.quote_status == "Received")
		return _("Sent. {0} of {1} invited suppliers have quoted. A committee evaluation is raised from any submitted bid.").format(
			quoted, len(doc.suppliers or [])
		)
	return None


def state_tones(doctype: str) -> dict[str, str]:
	"""How each state should read -- derived from the workflow's shape, not from its wording.

	Keying on the words goes wrong here at once: FoLT's Draft is styled Danger in
	workflow_state.json, and Checked, Disbursed, Accounted, Verified and Settled share no keyword
	with anything. The shape already knows: a state documents are turned down into, or detour
	through, is a refusal; a submitted end state is done; the first state is somebody's draft;
	anything else unsubmitted is waiting on a person; anything submitted but not finished is
	moving on its own (a float being spent, a list being paid).
	"""
	if not get_workflow_name(doctype):
		return {}
	workflow = get_workflow(doctype)
	shaped = workflow_shape.shape(doctype) or {}
	off_path = shaped.get("off_path") or {}
	terminal = set(shaped.get("terminal") or [])
	first = workflow.states[0].state if workflow.states else None

	tones = {}
	for row in workflow.states:
		state = row.state
		submitted = int(row.doc_status or 0) == 1
		if state in step_forms.STATE_TONE_OVERRIDES:
			tone = step_forms.STATE_TONE_OVERRIDES[state]
		elif (off_path.get(state) or {}).get("kind") in ("turned_down", "detour"):
			tone = "danger"
		elif submitted and state in terminal:
			tone = "ok"
		elif state == first:
			tone = "plain"
		elif submitted:
			tone = "info"
		else:
			tone = "warn"
		tones[state] = tone
	return tones


def actions_for(doc) -> list[dict]:
	"""The transitions this user can take now, each saying what it needs.

	frappe's get_transitions filters by role and condition but NOT by self-approval -- that is
	checked only inside apply_workflow, so the Desk has kept a JavaScript copy of the rule
	(folt_guide.js may_self_approve) to hide buttons that would throw. Here it is frappe's own
	predicate, called on the server, so the SPA has no copy to drift.
	"""
	if doc.docstatus == 2 or doc.is_new():
		return []
	if not get_workflow_name(doc.doctype):
		label = step_forms.SUBMIT_ACTIONS.get(doc.doctype)
		if not label or doc.docstatus != 0 or not doc.has_permission("submit"):
			return []
		return [
			{
				"action": label,
				"label": _(label),
				"next_state": _("Submitted"),
				"kind": "forward",
				"needs_reason": False,
				"signs": False,
				"submits": True,
				"blocks": [],
				"primary": True,
			}
		]
	workflow = get_workflow(doc.doctype)
	state = doc.get(workflow.workflow_state_field)
	user = frappe.session.user
	evidence = _documents(doc, doc.doctype)
	next_status = {row.state: int(row.doc_status or 0) for row in workflow.states}

	actions = []
	for transition in distinct_moves(t for t in get_transitions(doc, workflow) if has_approval_access(user, doc, t)):
		turn_down = is_turn_down(workflow, transition.state, transition.next_state)
		# The ledger moves a float into these on its own (float_lifecycle) -- a Payment Entry makes
		# it Disbursed, a retirement makes it Accounted -- and the manual transitions exist to correct
		# it, so they are offered as corrections rather than as the next step. FUNDED_FLOAT_STATES,
		# not DERIVED_STATES: the latter includes Approved, which is the Executive Director's real
		# decision and not the ledger's.
		correction = doc.doctype == "Employee Advance" and transition.next_state in FUNDED_FLOAT_STATES
		actions.append(
			{
				"action": transition.action,
				"label": _(transition.action),
				"next_state": transition.next_state,
				"kind": "turn_down" if turn_down else ("correction" if correction else "forward"),
				"needs_reason": turn_down,
				# An approval step: the screen asks for a signature (approval_signatures.signs).
				"signs": approval_signatures.signs(workflow, transition.state, transition.next_state),
				"submits": doc.docstatus == 0 and next_status.get(transition.next_state) == 1,
				"blocks": [
					row["label"]
					for row in evidence
					if not row["attached"] and transition.next_state in row["required_at"]
				],
			}
		)

	primary = next((a for a in actions if a["kind"] == "forward"), None)
	for action in actions:
		action["primary"] = action is primary
	return actions


def form_for(doc) -> dict:
	"""What this step lets the reader edit, with current values -- or why it lets them edit nothing."""
	state = _state_of(doc)
	entry = step_forms.STEP_FORMS.get((doc.doctype, state))
	custodians = _custodians(get_workflow(doc.doctype), state) if get_workflow_name(doc.doctype) else []
	if not entry:
		return _no_form(None, custodians=custodians)

	why_not = _why_not_editable(doc, custodians)
	return _form_payload(doc, entry, editable=not why_not, why_not=why_not, custodians=custodians)


def _no_form(why: str | None, custodians=None) -> dict:
	return {
		"editable": False,
		"act_only": True,
		"why_not": why,
		"custodians": custodians or [],
		"fields": [],
		"virtual": [],
		"tables": [],
		"show_if": {},
		"tools": [],
	}


def _form_payload(doc, entry, editable: bool, why_not: str | None, custodians: list[str]) -> dict:
	meta = doc.meta
	titles = _Titles()
	tables = []
	for fieldname, spec in entry.tables.items():
		field = meta.get_field(fieldname)
		child = frappe.get_meta(field.options)
		rows = []
		for row in doc.get(fieldname) or []:
			mine = spec.rows != "own" or row.get(spec.own_field) == frappe.session.user
			rows.append(
				{
					"name": row.name,
					"idx": row.idx,
					"values": {c: _plain(row.get(c)) for c in [*spec.show, *spec.columns]},
					"display": {
						c: titles.get(child.get_field(c).options, row.get(c))
						for c in [*spec.show, *spec.columns]
						if child.get_field(c).fieldtype == "Link" and row.get(c)
					},
					"editable": editable and mine,
				}
			)
		tables.append(
			{
				"fieldname": fieldname,
				"label": _(field.label),
				"columns": [_filled(_field_spec(child, c, None, spec.required, titles), spec) for c in spec.columns],
				"show": [_field_spec(child, c, None, (), titles) for c in spec.show],
				"rows": rows,
				"add": editable and spec.add,
				"remove": editable and spec.remove,
				"own_rows": spec.rows == "own",
				"reqd": bool(field.reqd),
				"new_row": spec.new_row,
			}
		)

	return {
		"editable": editable,
		"act_only": False,
		"why_not": why_not,
		"custodians": custodians,
		"fields": [_field_spec(meta, f, doc, entry.required, titles) for f in entry.fields],
		"virtual": [_virtual_spec(doc, name) for name in entry.virtual],
		"tables": tables,
		"show_if": entry.show_if,
		"tools": entry.tools if editable else [],
	}


def summary_for(doc) -> list[dict]:
	"""The read-only details, section by section, skipping anything this reader may not see."""
	meta = doc.meta
	titles = _Titles()
	currency = _currency(doc)
	sections = []
	for label, fields in step_forms.SUMMARY.get(doc.doctype, []):
		if isinstance(fields, dict):
			field = meta.get_field(fields["table"])
			if not field or not doc.has_permlevel_access_to(fields["table"]):
				continue
			child = frappe.get_meta(field.options)
			columns = [_field_spec(child, c, None, (), titles) for c in fields["columns"] if child.get_field(c)]
			rows = [
				{
					"name": row.name,
					"values": {c["fieldname"]: _plain(row.get(c["fieldname"])) for c in columns},
					"display": {
						c["fieldname"]: titles.get(c.get("options"), row.get(c["fieldname"]))
						for c in columns
						if c["fieldtype"] == "Link" and row.get(c["fieldname"])
					},
				}
				for row in doc.get(fields["table"]) or []
			]
			sections.append({"label": _(label), "table": {"columns": columns, "rows": rows}, "currency": currency})
			continue
		shown = [
			_field_spec(meta, f, doc, (), titles)
			for f in fields
			if meta.get_field(f) and doc.has_permlevel_access_to(f)
		]
		if shown:
			sections.append({"label": _(label), "fields": shown, "currency": currency})
	return sections


def context_for(doc) -> dict:
	"""Facts from OTHER documents this screen needs and the reader may not be able to open.

	The Finance Manager approving an order has no read on the evaluation or waiver behind it --
	the gate in purchase_order.py reads them on their behalf -- so the order's screen carries the
	few facts the approver is being asked to rely on, and nothing else from those documents.
	"""
	context = {}
	if doc.doctype == "Purchase Order":
		authority = []
		if doc.get("folt_committee_evaluation"):
			row = frappe.db.get_value(
				"Procurement Committee Evaluation",
				doc.folt_committee_evaluation,
				["name", "workflow_state", "recommended_supplier", "request_for_quotation", "modified"],
				as_dict=True,
			)
			if row:
				authority.append({"route": _("Competitive bidding"), "doctype": "Procurement Committee Evaluation", **row})
		if doc.get("folt_waiver_request"):
			row = frappe.db.get_value(
				"Derogation Waiver Request",
				doc.folt_waiver_request,
				["name", "workflow_state", "supplier", "estimated_value", "modified"],
				as_dict=True,
			)
			if row:
				authority.append({"route": _("Single sourcing (waiver)"), "doctype": "Derogation Waiver Request", **row})
		context["authority"] = [{k: _plain(v) for k, v in a.items()} for a in authority]
	elif doc.doctype == "Procurement Committee Evaluation" and doc.get("request_for_quotation"):
		from folt_customizations.procurement import rfq_quotations

		context["bids"] = [{k: _plain(v) for k, v in bid.items()} for bid in rfq_quotations(doc.request_for_quotation)]
		context["me_on_committee"] = any(row.member == frappe.session.user for row in doc.members or [])
	elif doc.doctype == "Request for Quotation" and doc.docstatus == 1:
		from folt_customizations.procurement import rfq_quotations

		context["bids"] = [{k: _plain(v) for k, v in bid.items()} for bid in rfq_quotations(doc.name)]
	elif doc.doctype == "Employee Advance":
		paid, claimed, returned = flt(doc.paid_amount), flt(doc.claimed_amount), flt(doc.return_amount)
		context["float"] = {"paid": paid, "claimed": claimed, "returned": returned, "balance": paid - claimed - returned}
	elif doc.doctype == "Participant Reimbursement List" and doc.get("employee_advance"):
		row = frappe.db.get_value(
			"Employee Advance",
			doc.employee_advance,
			["name", "employee_name", "paid_amount", "claimed_amount", "workflow_state"],
			as_dict=True,
		)
		context["float"] = {k: _plain(v) for k, v in (row or {}).items()}
	return context


# --- writing ------------------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def save(doctype: str, name: str, values: str | dict | None = None, modified: str | None = None) -> dict:
	"""Edit a document without moving it: the step's fields, as a patch."""
	doc = _load(doctype, name, modified)
	entry = _editable_step(doc)
	_apply_patch(doc, entry, _parse(values))
	_complete(doc)
	doc.save()
	return document(doctype, doc.name)


@frappe.whitelist(methods=["POST"])
def act(
	doctype: str,
	name: str,
	action: str,
	reason: str | None = None,
	values: str | dict | None = None,
	modified: str | None = None,
	signature: str | None = None,
	remember: int = 0,
) -> dict:
	"""Take a workflow action -- with its reason, and the step's edits if the actor may make them.

	`signature` is the one drawn for an approval step (Action.signs), stamped onto the step by
	approval_signatures.record; `remember` keeps it as the user's own. Without one the saved
	signature is used, so a screen with no pad still signs for somebody who keeps one.

	The order below is forced; see the module docstring.
	"""
	doc = _load(doctype, name, modified)
	if not get_workflow_name(doctype):
		return _submit(doc, action, _parse(values))
	workflow = get_workflow(doctype)
	state = doc.get(workflow.workflow_state_field)

	transition = next((t for t in get_transitions(doc, workflow) if t.action == action), None)
	if not transition:
		frappe.throw(
			_("{0} cannot be taken on {1} at {2} by you.").format(
				frappe.bold(_(action)), frappe.bold(doc.name), frappe.bold(_(state))
			),
			title=_("Not an action you can take"),
		)
	if not has_approval_access(frappe.session.user, doc, transition):
		frappe.throw(
			_("You raised {0}, so {1} has to be taken by somebody else: this step does not let a document's author approve it.").format(
				frappe.bold(doc.name), frappe.bold(_(action))
			),
			title=_("Self approval is not allowed"),
		)

	turn_down = is_turn_down(workflow, transition.state, transition.next_state)
	reason = (reason or "").strip()
	# Refused before anything is written: a turn-down with no reason must leave the document
	# exactly as it was, not half-edited.
	if turn_down and not reason:
		frappe.throw(
			_("Say why: {0} cannot be sent to {1} without a reason, because somebody has to act on it.").format(
				frappe.bold(doc.name), frappe.bold(_(transition.next_state))
			),
			title=_("A reason is required"),
		)

	patch = _parse(values)
	if patch:
		entry = _editable_step(doc, taking=action)
		_apply_patch(doc, entry, patch)
		doc.save()

	parked = park_reason(doctype, doc.name, reason) if turn_down else None
	signed = None if turn_down else approval_signatures.take_signature(doctype, doc.name, signature, remember)
	try:
		# By name, not the in-memory document: apply_workflow reloads from the database anyway,
		# and handing it a dict makes that explicit.
		apply_workflow({"doctype": doctype, "name": doc.name}, action)
	finally:
		if parked is not None:
			forget_held_reason(doctype, doc.name, parked)
		if signed is not None:
			approval_signatures.forget_held_signature(doctype, doc.name, signed)

	return document(doctype, doc.name)


# --- throwing a draft away ----------------------------------------------------------------------

# The doctypes whose drafts the person who raised them may delete from here: the attendance
# register (one per session, often made by mistake -- the wrong activity, a second copy) and the
# activity requisition that starts the chain (an activity that will not happen after all). The
# people who raise them -- the Employee role -- hold no delete permission in the Desk, rightly,
# because that permission would not stop at the draft. So the rule lives here instead, narrower
# than any DocPerm can express:
#   - still at the workflow's FIRST state. "Pending Verification" and "Pending Head of Programs"
#     are docstatus 0 too, but by then the document is somebody else's to act on, and deleting it
#     would pull it out from under them. A requisition RETURNED for revision is back at Draft and
#     its author's again, so it may be deleted; its history goes with it into the Deleted Document;
#   - by whoever raised it, or by somebody who already holds delete permission on the doctype.
# Anything that already points at the draft (a float, a register, a material request) makes
# frappe.delete_doc refuse, so the chain cannot be left with a dangling link.
DELETABLE_DRAFTS = frozenset({"Activity Participant List", "Activity Requisition"})


def _first_state(doctype: str) -> str | None:
	if not get_workflow_name(doctype):
		return None
	states = get_workflow(doctype).states
	return states[0].state if states else None


def _why_not_deletable(doc) -> tuple[str, type] | None:
	"""Why this reader may not delete this document, and the error to refuse with -- or None.

	What the document is (its doctype, its state) is a ValidationError; who is asking is a
	PermissionError, so the BFF answers 422 for the first and 403 for the second.
	"""
	if doc.doctype not in DELETABLE_DRAFTS:
		return _("{0} cannot be deleted here.").format(_(doc.doctype)), frappe.ValidationError
	if doc.docstatus != 0:
		return _("{0} is no longer a draft, so it cannot be deleted.").format(doc.name), frappe.ValidationError
	first = _first_state(doc.doctype)
	if first and _state_of(doc) != first:
		return _("{0} is at {1}: only a draft that has not been sent on can be deleted.").format(
			doc.name, _(_state_of(doc))
		), frappe.ValidationError
	if frappe.session.user not in (doc.owner, ADMINISTRATOR) and not doc.has_permission("delete"):
		return _("Only the person who raised {0} can delete it.").format(doc.name), frappe.PermissionError
	return None


@frappe.whitelist(methods=["POST"])
def delete(doctype: str, name: str, modified: str | None = None) -> dict:
	"""Delete a draft the reader raised (see DELETABLE_DRAFTS for exactly which).

	frappe.delete_doc does the rest as it would in the Desk: the attachments (a register's signed
	sheet) go with it, on_trash hooks run, a document linking to it refuses the delete, and a
	Deleted Document copy is kept so an administrator can restore it. ignore_permissions is what
	lets the author through without the Desk's delete permission; _why_not_deletable is the check
	that replaces it, and it runs first.
	"""
	doc = _load(doctype, name, modified)
	refusal = _why_not_deletable(doc)
	if refusal:
		message, exc = refusal
		frappe.throw(message, exc, title=_("Cannot be deleted"))
	frappe.delete_doc(doctype, doc.name, ignore_permissions=True)
	return {"doctype": doctype, "name": doc.name, "deleted": True}


def _submit(doc, action: str, patch: dict) -> dict:
	"""The one move a document with no workflow has: submitting it (for an RFQ, sending it).

	Edits travel with it exactly as they do on a workflow transition -- applied, completed, then
	submitted in the same request -- so a buyer who fixes a line and presses Send does not send
	the old line.
	"""
	label = step_forms.SUBMIT_ACTIONS.get(doc.doctype)
	if action != label or doc.docstatus != 0:
		frappe.throw(_("{0} cannot be taken on {1}.").format(frappe.bold(_(action)), frappe.bold(doc.name)), title=_("Not an action you can take"))
	if not doc.has_permission("submit"):
		frappe.throw(
			_("Sending {0} needs submit permission on {1}, which a Purchase Manager holds.").format(frappe.bold(doc.name), _(doc.doctype)),
			frappe.PermissionError,
			title=_("Not an action you can take"),
		)
	if patch:
		_apply_patch(doc, _editable_step(doc, taking=action), patch)
	_complete(doc)
	doc.submit()
	return document(doc.doctype, doc.name)


def _complete(doc):
	"""What the Desk's form script fills in the browser and a patch does not carry.

	An RFQ line needs its UOM, stock UOM, conversion factor, name and description; erpnext's form
	gets them from get_item_details as the item is picked, and the controller does not (it only
	multiplies by the conversion factor it is given). A supplier row needs a contact for the email
	to have an address. Filled only where empty, so nothing a buyer chose is overwritten.
	"""
	if doc.doctype != "Request for Quotation":
		return
	complete_item_rows(doc)
	for row in doc.get("items") or []:
		if row.item_code and not row.schedule_date:
			row.schedule_date = doc.transaction_date
	for row in doc.get("suppliers") or []:
		if row.supplier and not row.contact:
			row.contact = frappe.db.get_value("Supplier", row.supplier, "supplier_primary_contact") or frappe.db.get_value(
				"Dynamic Link", {"link_doctype": "Supplier", "link_name": row.supplier, "parenttype": "Contact"}, "parent"
			)


@frappe.whitelist()
def new_form(doctype: str) -> dict:
	"""The blank form for a chain starter, with the defaults a new document would get."""
	entry = step_forms.CREATE_FORMS.get(doctype)
	if not entry:
		frappe.throw(_("{0} is not raised from here. It is created by the step before it.").format(_(doctype)))
	frappe.has_permission(doctype, "create", throw=True)

	doc = frappe.new_doc(doctype)
	if doctype == "Derogation Waiver Request" and not doc.get("organisation_project_name"):
		doc.organisation_project_name = procurement_chain.get_waiver_heading()
	payload = _form_payload(doc, entry, editable=True, why_not=None, custodians=[])
	payload["doctype"] = doctype
	payload["label"] = _(doctype)
	return payload


@frappe.whitelist(methods=["POST"])
def create(doctype: str, values: str | dict | None = None) -> dict:
	"""Raise a chain starter from a patch. Everything the controller defaults, it defaults."""
	entry = step_forms.CREATE_FORMS.get(doctype)
	if not entry:
		frappe.throw(_("{0} is not raised from here. It is created by the step before it.").format(_(doctype)))
	frappe.has_permission(doctype, "create", throw=True)

	doc = frappe.new_doc(doctype)
	_apply_patch(doc, entry, _parse(values), state=_("a new document"))
	if doctype == "Derogation Waiver Request" and not doc.get("organisation_project_name"):
		doc.organisation_project_name = procurement_chain.get_waiver_heading(doc.get("project"))
	_complete(doc)
	doc.insert()
	return {"name": doc.name, "document": document(doctype, doc.name)}


@frappe.whitelist(methods=["POST"])
def handoff(doctype: str, name: str, target: str, extra: str | dict | None = None) -> dict:
	"""Create the next document in a chain, filled in from this one.

	A thin router onto the existing makers in activity_chain and procurement_chain, which keep
	every rule (ready state, exclusivity, what is copied). Two things are added: the target is
	checked against the declared hand-offs, so this cannot call an arbitrary method, and create
	permission is asked up front -- activity_chain's buttons never asked, so a role that could not
	create the target got a button that threw.
	"""
	_serves(doctype)
	declared = [
		(module, row)
		for module in (activity_chain, procurement_chain)
		for row in module.HANDOFFS.get(doctype, [])
		if row.target == target
	]
	if not declared:
		frappe.throw(_("{0} does not lead to a {1}.").format(_(doctype), _(target)))
	module, row = declared[0]
	frappe.has_permission(target, "create", throw=True)

	kwargs = {row.arg: name}
	extra = _parse(extra)
	if target == "Participant Reimbursement List" and extra.get("employee_advance"):
		kwargs["employee_advance"] = extra["employee_advance"]

	result = getattr(module, row.method)(**kwargs)

	if isinstance(result, dict) and result.get("needs_float"):
		return {
			"needs_float": True,
			"activity": result.get("activity"),
			"floats": [{k: _plain(v) for k, v in f.items()} for f in result.get("floats") or []],
		}

	new_name = result if isinstance(result, str) else (result or {}).get("name")
	return {"doctype": target, "name": new_name, "label": _(row.label), "lines": _handoff_lines(target, result)}


def _handoff_lines(target: str, result) -> list[str]:
	"""What the hand-off found and what is left -- the same sentences the Desk shows
	(folt_guide.js folt.chain.report), so the two surfaces tell the next person the same thing."""
	if not isinstance(result, dict):
		return []
	lines = []
	if "added" in result:
		lines.append(_("{0} payees pulled from the register").format(result["added"]))
		if result.get("skipped_ineligible"):
			lines.append(_("{0} attendees skipped as not eligible by category").format(result["skipped_ineligible"]))
		if result.get("no_rate"):
			lines.append(_("No rate schedule applies to this activity — each amount has to be entered and justified."))
	if "bids" in result:
		lines.append(_("{0} bid(s) received against {1}.").format(result["bids"], result.get("rfq")))
		lines.append(_("Add the committee members: each of them gets a row to score every bid, and nobody can fill in anybody else's."))
	if "to_write" in result:
		lines.append(
			_("Filled in from the bid: {0}, {1} and the lines quoted for.").format(
				result.get("supplier"), frappe.utils.fmt_money(result.get("value"), currency=result.get("currency"))
			)
		)
		lines.append(_("Still to write: {0}.").format(", ".join(result["to_write"])))
	if "total" in result:
		lines.append(
			_("{0} to {1}, from quotation {2}.").format(
				frappe.utils.fmt_money(result["total"], currency=result.get("currency")),
				result.get("supplier"),
				result.get("quotation"),
			)
		)
		lines.append(_("Check Required By before sending it for approval."))
	if "spent" in result:
		lines.append(
			_("{0} accounted for against a float of {1}. Balance {2}.").format(
				frappe.utils.fmt_money(result["spent"]),
				frappe.utils.fmt_money(result.get("float_paid")),
				frappe.utils.fmt_money(result.get("balance")),
			)
		)
		lines.append(_("Add any other receipts — fuel, transaction charges — as further rows, in the Desk."))
		# make_float_retirement makes its caller the claim's owner, and Review & Forward refuses
		# self-approval: a Finance Officer who raises a retirement cannot forward it themselves.
		if "Finance Officer" in frappe.get_roles():
			lines.append(_("You raised this claim, so another Finance Officer has to review it: the author cannot forward their own."))
	return lines


@frappe.whitelist(methods=["POST"])
def attach(doctype: str, name: str, fieldname: str | None = None, modified: str | None = None) -> dict:
	"""Upload a file into one of this step's Attach fields, and set the field, in one transaction.

	Every gate is asked BEFORE the file is stored. frappe's own upload_file checks only write
	permission and does not set the field -- a lone upload would leave an orphaned File and an
	empty field, and it would not ask whether this step, or this person, may touch the field.

	With no fieldname the file goes on the document itself (its Files, as the Desk's sidebar
	attaches): a supporting paper, not a step's evidence. That is frappe's own upload_file, which
	asks for write on the document; it changes no field, so it is not tied to the version opened.
	"""
	if not fieldname:
		return _attach_file(doctype, name)
	doc = _load(doctype, name, modified)
	entry = _editable_step(doc)
	field = doc.meta.get_field(fieldname)
	if fieldname not in entry.fields or not field or field.fieldtype not in ("Attach", "Attach Image"):
		frappe.throw(
			_("{0} is not an attachment this step takes.").format(frappe.bold(fieldname)),
			title=_("Not part of this step"),
		)
	_guard_field(doc, field, fieldname, _step_label(doc))

	upload = (frappe.request.files or {}).get("file") if frappe.request else None
	if not upload:
		frappe.throw(_("No file was sent."))

	stored = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": upload.filename,
			"attached_to_doctype": doctype,
			"attached_to_name": doc.name,
			"attached_to_field": fieldname,
			# Signed sheets carry participants' names, phone numbers and signatures.
			"is_private": 1,
			"content": upload.stream.read(),
		}
	)
	stored.save()
	doc.set(fieldname, stored.file_url)
	doc.save()
	return document(doctype, doc.name)


def _attach_file(doctype: str, name: str) -> dict:
	if doctype in _OWN_PRINT:
		frappe.throw(_("Files are not attached to a {0} here.").format(_(doctype)), frappe.PermissionError)
	doc = _load(doctype, name, None)
	if not (frappe.request and (frappe.request.files or {}).get("file")):
		frappe.throw(_("No file was sent."))
	# Private: a supporting paper can carry names, phone numbers and amounts.
	# Only the upload itself: not a library file, a URL, a folder or a method to call afterwards.
	frappe.form_dict.update({"doctype": doctype, "docname": doc.name, "is_private": 1, "fieldname": None,
	                         "file_url": None, "library_file_name": None, "folder": None, "method": None})
	from frappe.handler import upload_file

	upload_file()
	return document(doctype, doc.name)


# --- link pickers -------------------------------------------------------------------------------


@frappe.whitelist()
def options(doctype: str, fieldname: str, query: str = "", context: str | dict | None = None, limit: int = 20) -> dict:
	"""Choices for one field of one step form: {allowed, reason, options: [{value, label, hint}]}.

	Never a bare 403 halfway through a form. frappe's search_link throws for a role that cannot
	read the target -- the Head of Finance asking for a Donor, the Executive Director for a Project
	-- so the permission question is asked first and answered in words the form can show beside
	the field. Scoped to fields a step form actually offers, so this is not a way to enumerate any
	link on any doctype.
	"""
	_serves(doctype)
	context = _parse(context)
	limit = min(cint(limit) or 20, 50)
	# Not `table, _, column`: that would shadow gettext for the rest of this function.
	table, _dot, column = fieldname.partition(".")
	if not _offered(doctype, table if column else fieldname, column or None):
		frappe.throw(_("{0} is not a field any step form offers.").format(fieldname))

	meta = frappe.get_meta(doctype)
	if column:
		parent_field = meta.get_field(table)
		field = frappe.get_meta(parent_field.options).get_field(column)
	else:
		field = meta.get_field(fieldname) or step_forms.VIRTUAL_FIELDS.get(fieldname)
	if not field or field.fieldtype != "Link":
		return {"allowed": False, "reason": _("Not a link field."), "options": []}
	target = field.options

	if not (frappe.has_permission(target, "select") or frappe.has_permission(target, "read")):
		return {
			"allowed": False,
			"reason": _("You cannot pick from the {0} list. Ask an administrator, or fill this in the Desk.").format(_(target)),
			"options": [],
		}

	custom = _custom_source(doctype, column or fieldname, target, query, context, limit)
	if custom is not None:
		return {"allowed": True, "reason": None, "options": custom}

	return {"allowed": True, "reason": None, "options": _generic_options(target, field, query, context, limit)}


def _custom_source(doctype, fieldname, target, query, context, limit):
	"""The four link queries FoLT already wrote for these fields, reused rather than restated."""
	txt = query or ""
	if doctype == "Participant Reimbursement List" and fieldname == "employee_advance":
		from folt_customizations.folt_customizations.doctype.participant_reimbursement_list.participant_reimbursement_list import (
			get_payable_floats,
		)

		filters = {"folt_project": context["activity"]} if context.get("activity") else {}
		return _tuples(get_payable_floats(target, txt, "name", 0, limit, filters))
	if doctype == "Participant Reimbursement List" and fieldname == "attendance_reference":
		from folt_customizations.folt_customizations.doctype.activity_participant_list.activity_participant_list import (
			get_verified_registers,
		)

		filters = {"activity": context["activity"]} if context.get("activity") else {}
		return _tuples(get_verified_registers(target, txt, "name", 0, limit, filters))
	if doctype == "Request for Quotation" and fieldname == "requisition":
		# Only what sourcing.before_submit_rfq will send from, read through get_list so the
		# buyer's own permissions (and any User Permission on company) still apply.
		rows = frappe.get_list(
			target,
			filters=sourcing.approved_requisition_filters(),
			or_filters=[["name", "like", f"%{txt}%"], ["title", "like", f"%{txt}%"]] if txt else None,
			fields=["name", "title", "schedule_date", "folt_department"],
			order_by="modified desc",
			limit_page_length=limit,
		)
		return [
			{
				"value": r.name,
				"label": r.title or r.name,
				"hint": " · ".join(str(x) for x in (r.name, r.folt_department, r.schedule_date and frappe.format(r.schedule_date, {"fieldtype": "Date"})) if x),
			}
			for r in rows
		]
	if doctype == "Request for Quotation" and fieldname == "supplier":
		# The pre-qualified register: disabled suppliers and those whose folt_qualified_until has
		# passed are left out, so a lapsed supplier is not invited to a competition it could not
		# be awarded (purchase_order.require_award_authority would refuse the order).
		from folt_customizations.supplier import qualified_supplier_query

		rows = qualified_supplier_query("Supplier", txt, "name", 0, limit, {})
		# The query answers [name, supplier_group]; the group is the hint, not the label.
		return [{"value": name, "label": name, "hint": group or ""} for name, group in rows or []]
	if doctype == "Procurement Committee Evaluation" and fieldname == "recommended_supplier_quotation":
		# Only bids in this competition, and only submitted ones: a draft bid can be recommended and
		# approved, and then erpnext's mapper refuses to order it.
		name = context.get("name")
		if not name:
			return []
		frappe.has_permission(doctype, doc=name, throw=True)
		quotations = sorted(
			{
				row.supplier_quotation
				for row in frappe.get_doc(doctype, name).quotation_scores or []
				if row.supplier_quotation
			}
		)
		rows = frappe.get_all(
			"Supplier Quotation",
			filters={"name": ("in", quotations), "docstatus": 1},
			fields=["name", "supplier_name", "grand_total", "currency"],
		)
		return [
			{"value": r.name, "label": r.supplier_name or r.name, "hint": frappe.utils.fmt_money(r.grand_total, currency=r.currency)}
			for r in rows
			if not txt or txt.lower() in (r.name + (r.supplier_name or "")).lower()
		]
	return None


def _tuples(rows) -> list[dict]:
	out = []
	for row in rows or []:
		values = list(row)
		out.append(
			{
				"value": values[0],
				"label": str(values[1]) if len(values) > 1 and values[1] else values[0],
				"hint": " · ".join(str(v) for v in values[2:] if v not in (None, "")),
			}
		)
	return out


def _generic_options(target, field, query, context, limit) -> list[dict]:
	meta = frappe.get_meta(target)
	title = meta.title_field if meta.title_field and meta.get_field(meta.title_field) else None
	if target == "User":
		title = "full_name"
	hint = next(
		(f for f in (meta.search_fields or "").split(",") if f.strip() and f.strip() != title and meta.get_field(f.strip())),
		None,
	)
	hint = hint.strip() if hint else None

	filters = _default_filters(target, meta)
	filters.update(_link_filters(field, context))

	fields = ["name"] + ([title] if title else []) + ([hint] if hint else [])
	extra = _PREFILL.get(target)
	if extra:
		fields += [f for f in extra if f not in fields]

	or_filters = None
	if query:
		like = f"%{query.strip()}%"
		or_filters = [["name", "like", like]] + ([[title, "like", like]] if title else [])

	rows = frappe.get_list(
		target,
		filters=filters,
		or_filters=or_filters,
		fields=fields,
		order_by=f"{title or 'name'} asc",
		limit_page_length=limit,
	)
	out = []
	for row in rows:
		option = {
			"value": row.name,
			"label": str(row.get(title) or row.name) if title else row.name,
			"hint": str(row.get(hint)) if hint and row.get(hint) else "",
		}
		if extra:
			option["extra"] = {f: _plain(row.get(f)) for f in extra}
		out.append(option)
	return out


# Picking a known participant fills their profile in, as the Desk form does
# (activity_participant_list.js), so a returning attendee is not typed out again.
_PREFILL = {
	"FoLT Participant": ("participant_name", "mobile_number", "id_number", "location", "gender", "is_pwd", "photo_consent"),
}


def _default_filters(target: str, meta) -> dict:
	"""The obvious exclusions a Desk picker makes -- disabled records, group nodes, item
	templates -- written out because get_list makes none of them."""
	filters = {}
	if meta.get_field("disabled"):
		filters["disabled"] = 0
	if meta.get_field("is_group"):
		filters["is_group"] = 0
	if target == "User":
		filters.update({"enabled": 1, "user_type": "System User"})
	if target == "Employee":
		filters["status"] = "Active"
	if target == "Project":
		# `is_active` is a Select of Yes/No on Project, not a Check: filtering it with 1 matched
		# nothing and the picker just looked empty (the Gosolar lesson). Status is unambiguous.
		filters["status"] = "Open"
	if target == "FoLT Participant" and meta.get_field("is_active"):
		filters["is_active"] = 1
	# A Programs master record is offered once approved (masterdata.py), never as a draft.
	if target in masterdata.MASTERS:
		filters["is_active"] = 1
	if target == "Item":
		# Variant templates cannot be bought, and a sales-only item is not something to quote for.
		filters.update({"has_variants": 0, "is_purchase_item": 1})
	return filters


def _link_filters(field, context: dict) -> dict:
	"""A field's own `link_filters`, with `eval:doc.x` resolved from the form's current values."""
	raw = field.get("link_filters")
	if not raw:
		return {}
	try:
		rules = json.loads(raw)
	except (TypeError, ValueError):
		return {}
	out = {}
	for rule in rules:
		if len(rule) < 4:
			continue
		_, column, operator, value = rule[:4]
		if isinstance(value, str) and value.startswith("eval:doc."):
			value = context.get(value[len("eval:doc.") :])
			if value in (None, ""):
				continue
		out[column] = (operator, value) if operator != "=" else value
	return out


def _offered(doctype: str, fieldname: str, column: str | None) -> bool:
	entries = [entry for (dt, _state), entry in step_forms.STEP_FORMS.items() if dt == doctype]
	if doctype in step_forms.CREATE_FORMS:
		entries.append(step_forms.CREATE_FORMS[doctype])
	for entry in entries:
		if column:
			spec = entry.tables.get(fieldname)
			if spec and column in spec.columns:
				return True
		elif fieldname in entry.fields or fieldname in entry.virtual:
			return True
	return False


# --- the patch --------------------------------------------------------------------------------


def _apply_patch(doc, entry, patch: dict, state: str | None = None):
	"""Apply `patch` to `doc` against the step's allowlist. Refuses by name; never deletes quietly."""
	where = state or _step_label(doc)
	meta = doc.meta
	# A requisition replaces the lines, so it goes first: rows the same patch adds are kept.
	for key, value in sorted((patch or {}).items(), key=lambda kv: kv[0] != "requisition"):
		if key in entry.tables:
			_apply_rows(doc, key, entry.tables[key], value, where)
			continue
		if key in entry.virtual:
			_apply_virtual(doc, key, value)
			continue
		if key not in entry.fields:
			label = meta.get_field(key).label if meta.get_field(key) else key
			frappe.throw(
				_("{0} cannot be changed at {1}. This step writes only: {2}.").format(
					frappe.bold(_(label)), frappe.bold(where), _labels(meta, entry)
				),
				title=_("Not part of this step"),
			)
		field = meta.get_field(key)
		_guard_field(doc, field, key, where)
		doc.set(key, _coerce(field, value))


def _apply_rows(doc, fieldname: str, spec, ops, where: str):
	"""Row operations, by row name: {update: [{name, ...}], add: [{...}], remove: [names]}.

	A row the patch does not mention is left alone -- the opposite of a document save, where a row
	missing from the payload is deleted. Adding and removing are separate verbs because they are
	separate permissions: a payout step may mark payees paid but must not add one.
	"""
	ops = ops if isinstance(ops, dict) else {}
	field = doc.meta.get_field(fieldname)
	child = frappe.get_meta(field.options)
	rows = {row.name: row for row in doc.get(fieldname) or []}
	table_label = _(field.label)

	for patch in ops.get("update") or []:
		row = rows.get(patch.get("name"))
		if not row:
			frappe.throw(
				_("A row of {0} is not on {1} any more. Reload the document and try again.").format(
					frappe.bold(table_label), frappe.bold(doc.name)
				),
				title=_("Changed since you opened it"),
			)
		if spec.rows == "own" and row.get(spec.own_field) != frappe.session.user:
			frappe.throw(
				_("That row of {0} belongs to {1}. Each member fills in their own.").format(
					frappe.bold(table_label), frappe.bold(row.get(spec.own_field) or _("somebody else"))
				),
				title=_("Not your row"),
			)
		for column, value in patch.items():
			if column == "name":
				continue
			_set_cell(doc, row, child, spec, column, value, table_label, where)

	for patch in ops.get("add") or []:
		if not spec.add:
			frappe.throw(
				_("Rows cannot be added to {0} at {1}.").format(frappe.bold(table_label), frappe.bold(where)),
				title=_("Not part of this step"),
			)
		row = doc.append(fieldname, dict(spec.new_row))
		for column, value in (patch or {}).items():
			if column in ("name", "idx"):
				continue
			_set_cell(doc, row, child, spec, column, value, table_label, where)

	remove = set(ops.get("remove") or [])
	if remove:
		if not spec.remove:
			frappe.throw(
				_("Rows cannot be removed from {0} at {1}.").format(frappe.bold(table_label), frappe.bold(where)),
				title=_("Not part of this step"),
			)
		doc.set(fieldname, [row for row in doc.get(fieldname) or [] if row.name not in remove])


def _set_cell(doc, row, child, spec, column, value, table_label, where):
	if column not in spec.columns:
		label = child.get_field(column).label if child.get_field(column) else column
		frappe.throw(
			_("{0} in {1} cannot be changed at {2}.").format(frappe.bold(_(label)), frappe.bold(table_label), frappe.bold(where)),
			title=_("Not part of this step"),
		)
	field = child.get_field(column)
	if doc.docstatus == 1 and not field.allow_on_submit:
		frappe.throw(
			_("{0} in {1} cannot change once {2} is submitted.").format(frappe.bold(_(field.label)), frappe.bold(table_label), doc.name),
			title=_("Not part of this step"),
		)
	row.set(column, _coerce(field, value))


def _apply_virtual(doc, name: str, value):
	if name == "requisition":
		if value:
			_fill_from_requisition(doc, value)
		return
	if name == "required_by":
		if not value:
			frappe.throw(_("Required By cannot be empty."))
		date = getdate(value)
		# Every row in place, by the row objects the document already holds, so no row is
		# re-created and each keeps the supplier_quotation_item link that ties it to the award.
		for row in doc.get("items") or []:
			row.schedule_date = date
		doc.schedule_date = date


def _fill_from_requisition(doc, requisition: str):
	"""The RFQ's lines become the approved requisition's, each linked to its requisition line.

	The row mapping is erpnext's make_request_for_quotation's (name -> material_request_item,
	parent -> material_request, project -> project_name), applied to the rows only: that mapper
	given an existing RFQ would also copy the requisition's header over the buyer's title and dates.
	"""
	frappe.has_permission("Material Request", "read", doc=requisition, throw=True)
	if not sourcing.is_approved_requisition(requisition):
		state = frappe.db.get_value("Material Request", requisition, "workflow_state") or _("missing")
		frappe.throw(
			_("{0} is not an approved purchase requisition (it is {1}). An RFQ is raised from a requisition the Head of Programs and the Head of Finance have approved.").format(
				frappe.bold(requisition), state
			),
			title=_("Requisition not approved"),
		)
	mr = frappe.get_doc("Material Request", requisition)
	if doc.get("company") and mr.company != doc.company:
		frappe.throw(_("{0} belongs to {1}, not {2}.").format(frappe.bold(requisition), mr.company, doc.company))
	doc.company = doc.get("company") or mr.company
	doc.set("items", [])
	for row in mr.items:
		doc.append(
			"items",
			{
				"item_code": row.item_code,
				"item_name": row.item_name,
				"description": row.description,
				"qty": row.qty,
				"uom": row.uom,
				"stock_uom": row.stock_uom,
				"conversion_factor": row.conversion_factor,
				"schedule_date": row.schedule_date,
				"warehouse": row.warehouse,
				"project_name": row.project,
				"material_request": mr.name,
				"material_request_item": row.name,
			},
		)
	if not doc.get("schedule_date"):
		doc.schedule_date = mr.schedule_date


def _guard_field(doc, field, fieldname: str, where: str):
	"""What the registry audit guarantees, asked again at write time -- a registry edit that slips
	past the audit must not become a way to write a derived or protected field."""
	if not field:
		frappe.throw(_("{0} has no field {1}.").format(_(doc.doctype), fieldname))
	if field.read_only or int(field.permlevel or 0) > 0:
		frappe.throw(
			_("{0} is set by the system, not typed.").format(frappe.bold(_(field.label))),
			title=_("Not part of this step"),
		)
	if doc.docstatus == 1 and not field.allow_on_submit:
		frappe.throw(
			_("{0} cannot change once {1} is submitted.").format(frappe.bold(_(field.label)), doc.name),
			title=_("Not part of this step"),
		)


def _coerce(field, value):
	if value == "":
		value = None
	fieldtype = field.fieldtype
	if fieldtype == "Check":
		return 1 if value in (1, "1", True, "true") else 0
	if value is None:
		return None
	if fieldtype == "Int":
		return cint(value)
	if fieldtype in ("Float", "Currency", "Percent"):
		return flt(value)
	if fieldtype == "Date":
		return str(getdate(value))
	return value


# --- shared -------------------------------------------------------------------------------------


def _serves(doctype: str):
	if doctype not in step_forms.SPA_DOCTYPES:
		frappe.throw(_("{0} is not served here.").format(_(doctype)), frappe.PermissionError)


def _load(doctype: str, name: str, modified: str | None):
	"""The document, readable by this user, and still the version they were looking at."""
	_serves(doctype)
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("read")
	if modified and str(doc.modified) != str(modified):
		frappe.throw(
			_("{0} has changed since you opened it. Reload it to see what changed, then try again.").format(
				frappe.bold(doc.name)
			),
			frappe.TimestampMismatchError,
			title=_("Changed since you opened it"),
		)
	return doc


def _custodians(workflow, state) -> list[str]:
	return [row.allow_edit for row in workflow.states if row.state == state and row.allow_edit]


def _why_not_editable(doc, custodians: list[str]) -> str | None:
	"""Why this reader cannot edit this step, in words -- or None when they can."""
	if doc.docstatus == 2:
		return _("{0} is cancelled.").format(doc.name)
	if frappe.session.user != ADMINISTRATOR and custodians and not set(custodians) & set(frappe.get_roles()):
		return _("This step belongs to {0}.").format(", ".join(_(r) for r in custodians))
	if not doc.has_permission("write"):
		return _("You do not have permission to change {0}.").format(doc.name)
	if doc.docstatus == 1 and not doc.has_permission("submit"):
		return _("{0} is submitted, and changing it needs submit permission.").format(doc.name)
	return None


def _editable_step(doc, taking: str | None = None):
	"""The step form for the document's current state, if this user may use it -- else refuse."""
	state = _state_of(doc)
	entry = step_forms.STEP_FORMS.get((doc.doctype, state))
	custodians = _custodians(get_workflow(doc.doctype), state) if get_workflow_name(doc.doctype) else []
	if not entry:
		frappe.throw(
			_("Nothing on {0} is edited at {1}{2}.").format(
				frappe.bold(doc.name),
				frappe.bold(_(state)),
				_(": {0} only moves it on").format(frappe.bold(_(taking))) if taking else "",
			),
			title=_("Not part of this step"),
		)
	why = _why_not_editable(doc, custodians)
	if why:
		frappe.throw(
			_("{0} is at {1}. {2} Taking {3} does not change anything else on it.").format(
				frappe.bold(doc.name), frappe.bold(_(state)), why, frappe.bold(_(taking))
			)
			if taking
			else why,
			title=_("Not your step"),
		)
	return entry


def _step_label(doc) -> str:
	return _(_state_of(doc) or "")


def _state_of(doc) -> str | None:
	"""The workflow state, or -- for a document with no workflow -- Draft, Submitted or Cancelled."""
	name = get_workflow_name(doc.doctype)
	if name:
		return doc.get(get_workflow(doc.doctype).workflow_state_field)
	return _DOCSTATUS_NAMES.get(doc.docstatus)


def _labels(meta, entry) -> str:
	labels = [_(meta.get_field(f).label) for f in entry.fields if meta.get_field(f)]
	labels += [_(meta.get_field(t).label) for t in entry.tables if meta.get_field(t)]
	return ", ".join(labels) or _("nothing")


def _field_spec(meta, fieldname: str, doc, required, titles) -> dict:
	field = meta.get_field(fieldname)
	spec = {
		"fieldname": fieldname,
		"label": _(field.label or fieldname),
		"fieldtype": field.fieldtype,
		"reqd": bool(field.reqd) or fieldname in (required or ()),
		"description": _(field.description) if field.description else None,
		"options": field.options if field.fieldtype in ("Link", "Dynamic Link") else None,
		"choices": [c for c in (field.options or "").split("\n")] if field.fieldtype == "Select" else None,
	}
	if doc is not None:
		value = doc.get(fieldname)
		spec["value"] = _plain(value)
		if field.fieldtype == "Link" and value:
			spec["display"] = titles.get(field.options, value)
		if field.fieldtype == "Currency":
			spec["currency"] = _currency(doc)
	return spec


def _filled(spec: dict, table) -> dict:
	"""A column the server completes is offered, not demanded -- see step_forms.table(filled=)."""
	hint = (table.filled or {}).get(spec["fieldname"])
	if hint:
		spec["reqd"] = False
		spec["description"] = _(hint)
	return spec


def _virtual_spec(doc, name: str) -> dict:
	spec = dict(step_forms.VIRTUAL_FIELDS[name])
	spec["fieldname"] = name
	if name == "required_by":
		dates = sorted(str(row.schedule_date) for row in doc.get("items") or [] if row.schedule_date)
		spec["value"] = dates[0] if dates else _plain(doc.get("schedule_date"))
	if name == "requisition":
		# Shown when every line comes from one requisition; lines from several (raised in the
		# Desk) or from none show it empty.
		linked = {row.get("material_request") for row in doc.get("items") or []}
		single = next(iter(linked)) if len(linked) == 1 else None
		spec["value"] = single
		spec["display"] = (single and frappe.db.get_value("Material Request", single, "title")) or single
	return spec


def _currency(doc) -> str | None:
	return doc.get("currency") or frappe.db.get_default("currency")


# What a document is called, for the three FoLT doctypes that declare no title_field: a requisition
# is known by its activity, an evaluation by the competition, a waiver by whose purchase it is.
_TITLE_FALLBACK = {
	"Activity Requisition": "activity_program",
	"Procurement Committee Evaluation": "request_for_quotation",
	"Derogation Waiver Request": "organisation_project_name",
	"Participant Reimbursement List": "activity",
}


# Where a doctype's declared title_field names the wrong thing. erpnext sets Request for
# Quotation's to `company`, which is the same for every RFQ FoLT raises; its `title` field is what
# says which competition it is.
_TITLE_OVERRIDE = {"Request for Quotation": "title"}


def _title_field(meta) -> str | None:
	return _TITLE_OVERRIDE.get(meta.name) or meta.title_field


def _title_fields(meta) -> list[str]:
	"""Every field that may name a document, best first: a buying document's request title, then
	_title_field (request_title.title_fields)."""
	return title_fields(meta, _TITLE_OVERRIDE.get(meta.name))


def _title_of(doc) -> str:
	# A purchase by its request title, an activity's documents by the activity's (request_title).
	lead = chain_title_field(doc.meta)
	if lead and doc.get(lead):
		return doc.get(lead)
	title_field = _TITLE_OVERRIDE.get(doc.doctype) or doc.meta.title_field or _TITLE_FALLBACK.get(doc.doctype)
	value = title_field and doc.get(title_field)
	if not value:
		return doc.name
	# A fallback that is a link (a list's activity is a Project) reads as the thing it links to --
	# "Gender Budgeting Public Participation", not PROJ-0001 -- where the reader may see its title.
	field = doc.meta.get_field(title_field)
	if field and field.fieldtype == "Link":
		return _Titles().get(field.options, value) or value
	return value


def _plain(value):
	"""JSON-safe, and dates as the ISO strings an <input type=date> takes."""
	if value is None:
		return None
	if hasattr(value, "isoformat"):
		return str(value)
	if isinstance(value, (int, float, str, bool)):
		return value
	return str(value)


def _parse(value) -> dict:
	if not value:
		return {}
	if isinstance(value, str):
		value = json.loads(value)
	return value if isinstance(value, dict) else {}


class _Titles:
	"""Display labels for link values, cached per request, and only for doctypes the reader may
	list -- a title is not worth leaking a record the reader could not otherwise see exists."""

	def __init__(self):
		self.cache = {}
		self.allowed = {}

	def get(self, doctype: str | None, name):
		if not doctype or not name:
			return None
		if doctype not in self.allowed:
			self.allowed[doctype] = bool(frappe.has_permission(doctype, "select") or frappe.has_permission(doctype, "read"))
		if not self.allowed[doctype]:
			return None
		key = (doctype, name)
		if key not in self.cache:
			meta = frappe.get_meta(doctype)
			fields = ["full_name"] if doctype == "User" else [f for f in _title_fields(meta) if meta.get_field(f)]
			got = frappe.db.get_value(doctype, name, fields, as_dict=True) if fields else None
			value = first_title(got, fields) if got else None
			self.cache[key] = value if value and value != name else None
		return self.cache[key]
