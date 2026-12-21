"""Check that the activity chain's three FoLT print formats are installed and render.

  installed    FoLT Activity Requisition, FoLT Float Request Form and FoLT Reimbursement List
               exist as custom Jinja formats (custom_format=1, else frappe silently ignores the
               template) and are each doctype's default print format
  rendered     each one renders the newest live document of its doctype, with its own sign-off
               block, and the document's number on the page
  private      the reimbursement list never prints a payee's ID number: the sheet goes round a
               room of participants to be signed

Renders HTML only (no PDF), so it needs no wkhtmltopdf and no reachable host_name. Creates and
changes nothing, so there is no teardown. Run with:

    bench --site <site> execute folt_customizations.activity_prints_e2e.run
"""

import frappe

from folt_customizations import activity_planning_e2e as ape

check = ape.check

PRINTS = {
	"Activity Requisition": ("FoLT Activity Requisition", ["Approved for Programs", "Approved for Finance"]),
	"Employee Advance": ("FoLT Float Request Form", ["Checked By", "Received By"]),
	"Participant Reimbursement List": ("FoLT Reimbursement List", ["Thumbprint", "Prepared By"]),
}


def run():
	frappe.set_user("Administrator")
	ape.PASS.clear()
	ape.FAIL.clear()

	for doctype, (fmt, markers) in PRINTS.items():
		print(f"\n--- {fmt} ---")
		row = frappe.db.get_value("Print Format", fmt, ["doc_type", "custom_format", "disabled"], as_dict=True)
		check(f"{fmt} exists for {doctype}", bool(row) and row.doc_type == doctype, str(row))
		if not row:
			continue
		check(f"{fmt} is a custom Jinja format and enabled", row.custom_format == 1 and not row.disabled)
		default = frappe.get_meta(doctype).default_print_format
		check(f"{fmt} is the default for {doctype}", default == fmt, str(default))

		name = frappe.db.get_value(doctype, {"docstatus": ["<", 2]}, "name", order_by="creation desc")
		if not name:
			print(f"  SKIP  no {doctype} on this site to render")
			continue
		html = frappe.get_print(doctype, name, print_format=fmt)
		check(f"{fmt} renders {name}", name in html and "folt-form" in html)
		missing = [m for m in markers if m not in html]
		check(f"and carries its sign-off block", not missing, f"missing {missing}" if missing else "")

		if doctype == "Participant Reimbursement List":
			# Plant a recognisable ID on every row of an in-memory copy (never saved), so the
			# check means something on a site whose lists carry no IDs.
			doc = frappe.get_doc(doctype, name)
			if not doc.get("participants"):
				print("  SKIP  the list has no payees to plant an ID on")
				continue
			for i, r in enumerate(doc.participants):
				r.id_number = f"E2EID{i:04d}77"
			html = frappe.get_print(doctype, name, print_format=fmt, doc=doc)
			leaked = [r.id_number for r in doc.participants if r.id_number in html]
			check(
				"no payee ID number is printed",
				not leaked and doc.participants[0].participant_name in html,
				f"{len(doc.participants)} planted" + (f", {len(leaked)} printed" if leaked else ""),
			)

	print(f"\n{'=' * 60}\nRESULT: {len(ape.PASS)} passed, {len(ape.FAIL)} failed")
	if ape.FAIL:
		for label in ape.FAIL:
			print(f"  FAILED: {label}")
		raise SystemExit(1)
