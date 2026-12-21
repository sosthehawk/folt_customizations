import json

import frappe
from frappe.permissions import add_permission, update_permission_property

# Role permissions on STANDARD (ERPNext / HRMS) doctypes that FoLT's custom roles have to
# touch. Without these, an approver's Desk sidebar simply doesn't show the document they are
# supposed to act on -- sidebar and workspace links are filtered per user by read permission
# (frappe/boot.py:get_sidebar_items -> DeskViews.is_item_allowed), so "no permission" reads as
# "no link". The workflow transitions in fixtures/workflow.json are the source of truth for
# who needs what:
#
#   FoLT Purchase Order Approval      Finance Manager approves Pending Approval -> Approved (submit)
#                                     ...and needs read on Supplier to do it: ERPNext re-reads
#                                     party details on every save, so submit alone is unusable.
#   Employee Advance Float Approval   Finance Officer checks (draft), Executive Director approves (submit)
#   FoLT Payroll Approval             Finance Assistant drafts, Finance Officer rejects, ED approves (submit)
#   FoLT Float Retirement Approval    Finance Officer reviews (draft), ED approves (submit),
#                                     Finance Assistant settles (after submit) -- plus permlevel 1
#                                     on approval_status, see PERMLEVEL_1_PERMISSIONS below.
#   Employee Advance Float Approval   ...and after approval: Finance Assistant records the
#                                     disbursement, Head of Finance flags overdue and closes
#
# Permissions for FoLT's OWN doctypes are NOT here -- they live in each doctype's .json, which
# `bench migrate` re-imports, so they stay standard DocPerms.
#
# Trade-off to be aware of: Frappe resolves a doctype's permissions from Custom DocPerm as soon
# as ONE such row exists for it (frappe/model/meta.py:set_custom_permissions), and
# `add_permission` therefore copies the whole standard permission set into Custom DocPerm first.
# From then on this site pins the permissions of the doctypes listed below, i.e. upstream
# changes to their default roles no longer apply. That is the same thing the Role Permissions
# Manager does when you tick a box in the UI; doing it here keeps it version-controlled and
# reproducible on a fresh site instead of being a one-off Desk edit.
WORKFLOW_PERMISSIONS = {
	"Purchase Order": {
		# Print: the approver of an order prints the LPO it signs (FoLT Local Purchase Order).
		"Finance Manager": ("read", "write", "submit", "print"),
		# Above FoLT Procurement Settings' threshold the Executive Director approves after the
		# Finance Manager, and that Approve is what submits the order (ADR-008).
		"Executive Director": ("read", "write", "submit", "print"),
	},
	# Not decoration on the grant above -- its prerequisites. ERPNext re-derives party, item and
	# account details on every Purchase Order save, and several of those reads are
	# permission-checked and THROW rather than degrade. Miss any one and the Finance Manager's
	# Approve step dies with a bare PermissionError partway through validation, so the `submit`
	# granted above can never be exercised:
	#
	#   Supplier   party.py:142            has_permission(party_type, "read", party, throw=True)
	#   Address    party.py:225/245        render_address() -> Address.check_permission()
	#   Item       get_item_details.py:87  get_cached_doc("Item", ...).check_permission()
	#   Account    party.py:432            account_perm_check() -- accepts "select" OR "read"
	#
	# Account gets `select` rather than `read`, which account_perm_check() treats as equivalent:
	# the lookup is internal to the save, so an approver has no reason to browse the chart of
	# accounts. Everything else here is read-only and only on masters the order being approved
	# already displays.
	#
	# This list was arrived at by running an approval as a Finance Manager and following the
	# tracebacks, one grant at a time -- the checks live in four different modules and no single
	# grep finds them all. If ERPNext adds one, the symptom is the same bare PermissionError, so
	# reproduce it the same way rather than guessing.
	"Supplier": {
		"Finance Manager": ("read",),
		"Executive Director": ("read",),
	},
	"Address": {
		"Finance Manager": ("read",),
		"Executive Director": ("read",),
	},
	"Item": {
		"Finance Manager": ("read",),
		"Executive Director": ("read",),
	},
	"Account": {
		"Finance Manager": ("select",),
		"Executive Director": ("select",),
		# A Purchase Manager amending a cancelled order re-saves it from scratch (ADR-008).
		"Purchase Manager": ("select",),
		# The receiving officer's goods receipt re-derives the party account on save (ADR-008).
		"Stock User": ("select",),
	},
	# The float's life after approval is now tracked on the advance itself -- Disbursed,
	# Overdue, Accounted, Closed -- and every one of those is a transition on an already
	# submitted document. Frappe has no permission of its own for that: `check_if_latest` maps
	# an update-after-submit to the `submit` ptype (document.py:check_docstatus_transition), so
	# a role that only has `write` gets a bare PermissionError the moment it tries to move the
	# state. Hence `submit` on roles that never approve a float: the doctype permission decides
	# whether they may write to a submitted document at all, and the workflow decides which
	# transition each of them may actually make. Frappe also hides the standard Submit button
	# outright while a workflow is active, so this does not hand anybody an approval route
	# around the chain.
	"Employee Advance": {
		"Finance Officer": ("read", "write", "submit"),
		"Executive Director": ("read", "write", "submit"),
		"Finance Assistant": ("read", "write", "submit"),
		"Head of Finance": ("read", "write", "submit"),
	},
	# Step 4 of the finance workflow -- float accountability -- runs on the Expense Claim.
	# hrms ships it with permissions for HR roles and Expense Approver, none of which FoLT
	# uses; the retirement chain is Finance Officer -> Executive Director, then the Finance
	# Assistant settles the balance after submission (hence `submit` there too, per above).
	# `create` on top of that, because the retirement claim is no longer typed from scratch: it
	# is raised from the paid reimbursement list by whoever is closing the activity off, and on
	# FoLT's chain that is the Finance Officer or the Finance Assistant, not the claimant. See
	# activity_chain.make_float_retirement.
	"Expense Claim": {
		"Finance Officer": ("read", "write", "create"),
		"Executive Director": ("read", "write", "submit"),
		"Finance Assistant": ("read", "write", "create", "submit"),
	},
	"Salary Slip": {
		"Finance Assistant": ("read", "write", "create"),
		"Finance Officer": ("read", "write"),
		"Executive Director": ("read", "write", "submit"),
	},
}

# Expense Claim.approval_status sits at permlevel 1, and the retirement workflow writes it
# (the Approved and Rejected states carry update_field). Frappe silently reverts a permlevel
# field the acting user cannot write -- `Document.validate_higher_perm_levels` resets it to the
# stored value -- so without these grants the Executive Director's Approve would save, the
# field would snap back to Draft, and the submit would then fail with hrms's own
# "Approval Status must be 'Approved' or 'Rejected'". Read comes with it so the field is
# visible to the person being asked to act on it.
PERMLEVEL_1_PERMISSIONS = {
	"Expense Claim": {
		"Finance Officer": ("read", "write"),
		"Executive Director": ("read", "write"),
	},
	# A user's roles are permlevel 1; the User Administrator reads them (ADMIN_PERMISSIONS).
	"User": {
		"FoLT User Administrator": ("read",),
	},
	# Salary payment details (ADR-009 phase 5): Employee.salary_mode, bank_name, bank_ac_no and iban
	# are moved to permlevel 1 (Property Setter fixtures). Payroll roles (salary_slip_access.PAYROLL_ROLES)
	# read them; HR Manager and System Manager change them. Nobody else -- not the employee's own login.
	"Employee": {
		"HR Manager": ("read", "write"),
		"System Manager": ("read", "write"),
		"HR User": ("read",),
		"Finance Assistant": ("read",),
		"Finance Officer": ("read",),
		"Executive Director": ("read",),
	},
}

# Personal details (HR onboarding, employee_details.py): Employee's addresses, emergency contact,
# marital status, family, blood group, health, health insurance, passport and the Kenyan statutory
# numbers (National ID, KRA PIN, NSSF, SHA) are moved to permlevel 2 (Property Setter and Custom Field
# fixtures). The Employee role reads every Employee on this site, so at permlevel 0 any member of staff
# could read a colleague's passport or health notes in the Desk. HR keeps them; nobody else sees them,
# not payroll (that is permlevel 1) and not the employee's own login.
PERMLEVEL_2_PERMISSIONS = {
	"Employee": {
		"HR Manager": ("read", "write"),
		"HR User": ("read", "write"),
		"System Manager": ("read", "write"),
	},
}

# Delegated administration (admin_portal.py). READ only: the Settings screens list users and
# roles as the person asking, and every write is made by admin_portal after its ceiling rules
# pass -- so the Desk offers these roles nothing to change and nothing to step around.
ADMIN_PERMISSIONS = {
	"User": {"FoLT User Administrator": ("read",)},
	"Role": {"FoLT User Administrator": ("read",)},
	"Role Profile": {"FoLT User Administrator": ("read",)},
	"Module Profile": {"FoLT User Administrator": ("read",)},
	# The Security Administrator reads the settings it changes (admin_portal.update_settings).
	"System Settings": {"FoLT Security Administrator": ("read",)},
}

# `select` lets a role pick a record in a Link field without granting access to its list view
# (frappe/desk/search.py checks "select" when that is all the role has). These are the masters
# referenced by Link fields on the FoLT forms, so the people who fill those forms can actually
# complete them: Activity Requisition -> Project / Cost Center, Derogation Waiver Request ->
# Supplier / Project / Cost Center, Participant Reimbursement List -> Project.
LINK_FIELD_PERMISSIONS = {
	"Project": {
		role: ("select",)
		for role in (
			"Employee",
			"Head of Programs",
			"Head of Finance",
			"Finance Officer",
			"Finance Assistant",
			"Operations Support Officer",
		)
	},
	"Cost Center": {
		role: ("select",)
		for role in ("Employee", "Head of Programs", "Head of Finance", "Operations Support Officer")
	},
	# An Activity Requisition names two people -- who is asking, and who will hold the float --
	# and they are frequently not the same person (in the worked float pack the requester was the
	# Programme Officer and the holder the Finance Assistant). Without `select` the second field
	# cannot be filled at all, and the float would go out in the requester's name.
	"Employee": {
		role: ("select",)
		for role in (
			"Employee",
			"Head of Programs",
			"Head of Finance",
			"Finance Officer",
			"Finance Assistant",
			"Operations Support Officer",
		)
	},
	"Supplier": {
		role: ("select",) for role in ("Operations Support Officer", "Procurement Committee", "Head of Finance")
	},
	# The committee and the Head of Finance award against the quotations, so they need to read
	# them, not just reference them. The Operations Support Officer prepares a Derogation / Waiver
	# Request from the bid it waives competition for (procurement_chain.make_waiver_request reads
	# it first), and nobody else may prepare one -- so without read here the hand-off could only
	# ever be made as Administrator.
	"Supplier Quotation": {
		role: ("read",) for role in ("Procurement Committee", "Head of Finance", "Operations Support Officer")
	},
	"Request for Quotation": {
		role: ("read",) for role in ("Procurement Committee", "Head of Finance")
	},
}

# Programs master data (masterdata.py, programs_portal.py) reuses ERPNext's records rather than
# copying them: a programme names its company, department, manager, cost centre and project; a
# partner its supplier; a budget line its account; an allocation its fiscal year and budget. The
# master-data roles need to pick those (`select`), and to read the departments the Master Data
# section lists with the programmes that use them.
_MASTER_DATA_ROLES = ("Master Data Administrator", "Master Data Approver", "Program Manager", "Program Officer", "M&E Officer")
# Bulk import goes through Frappe's own Data Import (programs_portal.import_*), which only the
# System Manager may use by default. Those who import master data are given it; Data Import still
# asks for `import` on the doctype being imported, which only they hold.
_IMPORTERS = ("Master Data Administrator", "Head of Programs")
MASTER_DATA_PERMISSIONS = {
	"Data Import": {role: ("read", "write", "create") for role in _IMPORTERS},
	"Data Import Log": {role: ("read",) for role in _IMPORTERS},
	"Department": {role: ("read",) for role in (*_MASTER_DATA_ROLES, "Head of Programs")},
	**{
		doctype: {role: ("select",) for role in _MASTER_DATA_ROLES}
		for doctype in ("Company", "Employee", "Cost Center", "Project", "Supplier", "Account", "Budget", "Fiscal Year", "Project Template")
	},
}


# Procurement (procurement_portal.py, ADR-008). A purchase requisition is ERPNext's Material
# Request, and raising one is open to staff: any Employee prepares their own (OWNER_PERMISSIONS,
# if_owner rows) and picks the items they need (`select` on Item). Everything after the request
# -- approval, sourcing, ordering -- belongs to the roles ERPNext and FoLT's workflows already name.
PROCUREMENT_PERMISSIONS = {
	# Read, not select: ERPNext's get_item_details checks read on the Item (get_item_details.py:87)
	# on every save of a requisition, so select alone fails the requester's own draft. The item
	# master names what FoLT buys; nothing on it is confidential. ERPNext gives it to the Purchase
	# User but not the Purchase Manager, whose saves of an order (an amendment) need it as much.
	#
	# The catalogue itself -- the items and services, their groups and their units -- is kept by
	# Procurement (Procurement > Settings > Items and services): the Purchase Manager and Purchase
	# Master Manager add and change them. ERPNext keeps all three for the Item Manager alone.
	"Item": {
		**{role: ("read",) for role in ("Employee", "Head of Programs", "Head of Finance")},
		**{role: ("read", "write", "create") for role in ("Purchase Manager", "Purchase Master Manager")},
	},
	"Item Group": {
		**{role: ("read",) for role in ("Employee", "Purchase User")},
		**{role: ("read", "write", "create") for role in ("Purchase Manager", "Purchase Master Manager")},
	},
	# A requisition line's unit is picked from UOM: a requester who may not read it cannot choose one.
	"UOM": {
		**{role: ("read",) for role in ("Employee", "Purchase User")},
		**{role: ("read", "write", "create") for role in ("Purchase Manager", "Purchase Master Manager")},
	},
	# Supplier evaluation is ERPNext's Supplier Scorecard, which ships for the System Manager
	# alone. The people who keep suppliers keep their scorecards; buyers read them.
	"Supplier Scorecard": {
		"Purchase Manager": ("read", "write", "create"),
		"Purchase Master Manager": ("read", "write", "create"),
		"Purchase User": ("read",),
		"Procurement Committee": ("read",),
	},
	"Supplier Scorecard Period": {role: ("read",) for role in ("Purchase Manager", "Purchase Master Manager", "Purchase User")},
	# ERPNext lets the Purchase User and the stores read goods receipts but not the Purchase
	# Manager, who answers for whether what was ordered arrived.
	"Purchase Receipt": {"Purchase Manager": ("read", "print")},
	# Finance registers and approves supplier invoices against the order (three-way match): the
	# accounting roles read what was ordered. ERPNext gives them the receipt, not the order.
	# ...and print it, to file with the invoice they approve.
	"Purchase Order": {role: ("read", "print") for role in ("Accounts User", "Accounts Manager")},
	# The requisition's approvers (FoLT Purchase Requisition Approval). Write, because a turn-down
	# parks its reason on the document first (workflow_access.hold_rejection_reason); submit for
	# the Head of Finance, whose Approve is what submits it.
	"Material Request": {
		"Head of Programs": ("read", "write", "print"),
		"Head of Finance": ("read", "write", "submit", "print"),
	},
	# Procurement's settings screen (ADR-008 phase 7) is the Purchase Manager's: ERPNext gives them
	# Buying Settings but keeps the buying terms, payment terms and the scorecard's criteria and
	# standings for the System Manager (and the accounting roles). Purchase User reads them to pick.
	**{
		doctype: {"Purchase Manager": ("read", "write", "create"), "Purchase User": ("read",)}
		for doctype in ("Terms and Conditions", "Payment Terms Template", "Supplier Scorecard Criteria", "Supplier Scorecard Standing")
	},
}

# HR settings (ADR-009): HR Manager changes them, HR User reads them (the user's choice,
# 2026-11-03). ERPNext ships the opposite for most: HR User writes leave types, policies, salary
# components, structures and assignments, and cannot read Payroll Settings or Holiday Lists at all.
# These are the reads HR User lacks; HR_READ_ONLY below takes the writes away.
HR_SETTINGS_PERMISSIONS = {
	"Payroll Settings": {"HR User": ("read",)},
	"Holiday List": {"HR User": ("read",)},
	"Holiday List Assignment": {"HR User": ("read",)},
}

# Doctypes HR User may read but not change: every HR setting the HR settings area keeps (the
# hr_settings_portal allow-list), whatever ERPNext grants. apply_read_only takes the writes away on
# every migrate, unless an administrator gave one back on purpose in Settings > Permissions (the
# overrides store records that as 1, and it is respected).
HR_READ_ONLY = {
	doctype: ("HR User",)
	for doctype in (
		"HR Settings", "Payroll Settings", "Department", "Designation", "Employment Type", "Branch", "Employee Grade",
		"Holiday List", "Holiday List Assignment", "Leave Type", "Leave Period", "Leave Policy", "Leave Policy Assignment",
		"Leave Allocation", "Leave Control Panel", "Salary Component", "Salary Structure", "Salary Structure Assignment",
		"Bulk Salary Structure Assignment", "Income Tax Slab", "Payroll Period", "Shift Type", "Employee Onboarding Template",
	)
}
READ_ONLY_PTYPES = ("write", "create", "delete", "submit", "cancel", "amend", "import")


def apply_read_only():
	"""Take the writes in HR_READ_ONLY away. Idempotent; hooked after apply_role_permissions."""
	from frappe.permissions import setup_custom_perms

	changed = False
	for doctype, roles in HR_READ_ONLY.items():
		if not frappe.db.exists("DocType", doctype):
			continue
		for role in roles:
			for permlevel in sorted({p.permlevel for p in frappe.get_meta(doctype).permissions if p.role == role and not p.if_owner}):
				for ptype in READ_ONLY_PTYPES:
					kept = permission_overrides().get(doctype, {}).get(role, {}).get(str(permlevel), {}).get(ptype) == 1
					if kept or not _has_perm(doctype, role, ptype, permlevel):
						continue
					setup_custom_perms(doctype)
					update_permission_property(doctype, role, permlevel, ptype, 0)
					frappe.clear_cache(doctype=doctype)
					changed = True
	if changed:
		frappe.clear_cache()


# Rows that hold only on the documents the person created themselves (Custom DocPerm if_owner).
# Kept apart from the maps above because _grant resolves one row per role and permlevel and an
# owner-only row is a second, narrower row for the same role.
OWNER_PERMISSIONS = {
	"Material Request": {"Employee": ("read", "write", "create", "delete", "print")},
}


# Check fields a fresh Custom DocPerm comes with already ticked.
DEFAULT_ON_PTYPES = ("read", "export")


# Drivers check goods delivered: they record the goods receipt against the order, as the
# receiving officer (Stock User) does, without the rest of the stores role. These are the reads a
# receipt's save needs (ERPNext re-derives the party account, the warehouse and each line's item
# details), the order it is made from, and the receipt itself. Raising a requisition comes with
# Employee, which a driver holds as staff (OWNER_PERMISSIONS, PROCUREMENT_PERMISSIONS).
RECEIVING_PERMISSIONS = {
	"Purchase Receipt": {"Driver": ("read", "write", "create", "submit", "print")},
	"Purchase Order": {"Driver": ("read",)},
	**{doctype: {"Driver": ("read",)} for doctype in (
		"Supplier", "Item", "Item Group", "UOM", "Warehouse", "Company", "Fiscal Year", "Buying Settings", "Terms and Conditions",
	)},
	"Account": {"Driver": ("select",)},
}


# The activity chain prints from the Programs screens as Procurement's documents do: whoever reads
# a requisition, float, register or reimbursement list prints it, to file or to sign. Frappe's
# download_pdf already lets any reader have the PDF; the print right is what puts Print on the
# screen (spa.document's can_print), and an administrator can take it away per role in Settings.
# Expense Claim needs nothing: ERPNext gives it to All.
ACTIVITY_PRINT_PERMISSIONS = {
	"Activity Requisition": {role: ("print",) for role in ("Employee", "Head of Programs", "Head of Finance", "Accounts Manager", "System Manager")},
	"Activity Participant List": {
		role: ("print",) for role in ("Employee", "Head of Programs", "Finance Assistant", "Finance Officer", "Head of Finance", "System Manager")
	},
	"Participant Reimbursement List": {
		role: ("print",)
		for role in ("Employee", "Head of Programs", "Finance Assistant", "Finance Officer", "Head of Finance", "Executive Director", "System Manager")
	},
	# HRMS gives the float's print to the Employee and the Expense Approver, not to Finance, who
	# fund and retire it.
	"Employee Advance": {role: ("print",) for role in ("Finance Assistant", "Finance Officer", "Head of Finance", "Executive Director")},
}


def _maps():
	return (
		(RECEIVING_PERMISSIONS, 0),
		(ACTIVITY_PRINT_PERMISSIONS, 0),
		(WORKFLOW_PERMISSIONS, 0),
		(LINK_FIELD_PERMISSIONS, 0),
		(MASTER_DATA_PERMISSIONS, 0),
		(ADMIN_PERMISSIONS, 0),
		(PROCUREMENT_PERMISSIONS, 0),
		(HR_SETTINGS_PERMISSIONS, 0),
		(PERMLEVEL_1_PERMISSIONS, 1),
		(PERMLEVEL_2_PERMISSIONS, 2),
	)


def apply_role_permissions():
	"""Grant FoLT's custom roles the permissions their workflow steps need.

	Idempotent and safe to run on every migrate: a role that already has the permission is
	left alone, so this is a no-op once applied. A permission an administrator took away in the
	Settings module (the overrides store below) is not granted again.
	"""
	changed = False
	for perm_map, permlevel in _maps():
		for doctype, roles in perm_map.items():
			if not frappe.db.exists("DocType", doctype):
				continue
			for role, ptypes in roles.items():
				if not frappe.db.exists("Role", role):
					continue
				ptypes = [p for p in ptypes if not revoked(doctype, role, permlevel, p)]
				if ptypes and _grant(doctype, role, ptypes, permlevel):
					changed = True
	for doctype, roles in OWNER_PERMISSIONS.items():
		if not frappe.db.exists("DocType", doctype):
			continue
		for role, ptypes in roles.items():
			if frappe.db.exists("Role", role) and _grant_owner(doctype, role, [p for p in ptypes if not revoked(doctype, role, 0, p)]):
				changed = True
	if changed:
		frappe.clear_cache()


# --- an administrator's decisions, kept where migrate respects them ------------------------
#
# The Settings module edits Custom DocPerm through admin_portal. A grant made there stays (migrate
# never deletes Custom DocPerm rows), but a permission taken away that the maps above grant would
# come straight back on the next migrate. So every edit is also recorded here, and
# apply_role_permissions skips a cell recorded as 0. Same pattern as workspaces.folt_hidden_workspaces:
# a global in tabDefaultValue, which migrate does not touch, never a fixture -- the decision is the
# site's, not the repo's. Shape: {doctype: {role: {permlevel: {ptype: 0 | 1}}}}.
OVERRIDES_KEY = "folt_permission_overrides"


def permission_overrides():
	stored = frappe.db.get_global(OVERRIDES_KEY)
	return json.loads(stored) if stored else {}


def revoked(doctype, role, permlevel, ptype):
	return permission_overrides().get(doctype, {}).get(role, {}).get(str(permlevel), {}).get(ptype) == 0


def record_override(doctype, role, permlevel, ptype, value):
	store = permission_overrides()
	store.setdefault(doctype, {}).setdefault(role, {}).setdefault(str(permlevel), {})[ptype] = 1 if value else 0
	frappe.db.set_global(OVERRIDES_KEY, json.dumps(store, sort_keys=True))


def clear_overrides(doctype):
	store = permission_overrides()
	if store.pop(doctype, None) is not None:
		frappe.db.set_global(OVERRIDES_KEY, json.dumps(store, sort_keys=True))


def code_grants(doctype):
	"""{(role, permlevel): {ptypes}} that the maps above grant on doctype."""
	out = {}
	for perm_map, permlevel in _maps():
		for role, ptypes in perm_map.get(doctype, {}).items():
			out.setdefault((role, permlevel), set()).update(ptypes)
	return out


def _grant(doctype, role, ptypes, permlevel=0):
	"""Ensure `role` has `ptypes` on `doctype`. Return True if anything was written."""
	missing = [ptype for ptype in ptypes if not _has_perm(doctype, role, ptype, permlevel)]
	if not missing:
		return False

	new_row = not _perm_row(doctype, role, permlevel)
	if new_row:
		# Creates the Custom DocPerm row (after copying the standard perms across) with the
		# first missing permission already set.
		add_permission(doctype, role, permlevel, ptype=missing.pop(0))

	for ptype in missing:
		update_permission_property(doctype, role, permlevel, ptype, 1)

	if new_row:
		# Custom DocPerm ticks `read` and `export` by default, which would quietly turn a
		# select-only grant into list access. Only rows this function just created are
		# trimmed -- a permission that was already there, standard or not, is left alone.
		for ptype in DEFAULT_ON_PTYPES:
			if ptype not in ptypes and _has_perm(doctype, role, ptype, permlevel):
				update_permission_property(doctype, role, permlevel, ptype, 0)

	# get_meta caches per doctype; drop it so a later role in the same run sees the new rows.
	frappe.clear_cache(doctype=doctype)
	return True


def _grant_owner(doctype, role, ptypes):
	"""Ensure an if_owner row gives `role` `ptypes` on its own documents of `doctype`."""
	if not ptypes:
		return False
	from frappe.permissions import setup_custom_perms

	setup_custom_perms(doctype)
	name = frappe.db.get_value("Custom DocPerm", {"parent": doctype, "role": role, "permlevel": 0, "if_owner": 1})
	if name:
		row = frappe.get_doc("Custom DocPerm", name)
		missing = [p for p in ptypes if not row.get(p)]
		if not missing:
			return False
		for p in missing:
			row.set(p, 1)
		row.save(ignore_permissions=True)
	else:
		row = frappe.get_doc({"doctype": "Custom DocPerm", "parent": doctype, "parenttype": "DocType", "parentfield": "permissions",
		                      "role": role, "permlevel": 0, "if_owner": 1, **{p: 1 for p in ptypes}})
		for p in DEFAULT_ON_PTYPES:
			if p not in ptypes:
				row.set(p, 0)
		row.insert(ignore_permissions=True)
	frappe.clear_cache(doctype=doctype)
	return True


def _perm_row(doctype, role, permlevel=0):
	"""Return the resolved rule for `role` at `permlevel`, or None.

	Reads through Meta so it sees whichever set is actually in force -- Custom DocPerm when the
	doctype has any, the doctype's own DocPerms otherwise.
	"""
	for perm in frappe.get_meta(doctype).permissions:
		if perm.role == role and perm.permlevel == permlevel and not perm.if_owner:
			return perm


def _has_perm(doctype, role, ptype, permlevel=0):
	perm = _perm_row(doctype, role, permlevel)
	return bool(perm and perm.get(ptype))
