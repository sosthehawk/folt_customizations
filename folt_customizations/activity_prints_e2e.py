"""Check that the activity chain's three FoLT print formats are installed and render.

  installed    FoLT Activity Requisition, FoLT Float Request Form and FoLT Reimbursement List
               exist as custom Jinja formats (custom_format=1, else frappe silently ignores the
               template) and are each doctype's default print format
  rendered     each one renders the newest live document of its doctype, with its own sign-off
               block, and the document's number on the page
  private      the reimbursement list never prints a payee's ID number: the sheet goes round a
               room of participants to be signed
  cancelled    a cancelled document prints, stamped CANCELLED (Print Settings'
               allow_print_for_cancelled, set by apply_print_formats), and spa's can_print follows
               that setting rather than offering a Print that frappe would refuse with a 403

Renders HTML only (no PDF), so it needs no wkhtmltopdf and no reachable host_name. Creates
nothing; the one change, turning allow_print_for_cancelled off for a moment, is put back in a
finally. Run with:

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

	cancelled_prints()

	print(f"\n{'=' * 60}\nRESULT: {len(ape.PASS)} passed, {len(ape.FAIL)} failed")
	if ape.FAIL:
		for label in ape.FAIL:
			print(f"  FAILED: {label}")
		raise SystemExit(1)


def cancelled_prints():
	from frappe.www.printview import validate_print_for_docstatus

	from folt_customizations import spa

	print("\n--- cancelled documents ---")
	allowed = frappe.db.get_single_value("Print Settings", "allow_print_for_cancelled")
	check("Print Settings allow a cancelled document to print", bool(allowed))

	found = None
	for doctype, (fmt, _markers) in PRINTS.items():
		name = frappe.db.get_value(doctype, {"docstatus": 2}, "name", order_by="creation desc")
		if name:
			found = (doctype, name, fmt)
			break
	if not found:
		print("  SKIP  no cancelled activity document on this site to print")
		return
	doctype, name, fmt = found
	doc = frappe.get_doc(doctype, name)
	try:
		validate_print_for_docstatus(doc)
		passed = True
	except frappe.PermissionError:
		passed = False
	check(f"frappe lets cancelled {name} print", passed)
	html = frappe.get_print(doctype, name, print_format=fmt)
	check("and the print is stamped CANCELLED", 'document-status="cancelled"' in html)
	check("spa offers Print on it", spa._printable_status(doc))

	# Turned off by an administrator, the screen hides Print instead of offering a 403.
	try:
		frappe.db.set_single_value("Print Settings", "allow_print_for_cancelled", 0)
		frappe.clear_document_cache("Print Settings", "Print Settings")
		check("with the setting off, spa hides Print on a cancelled document", not spa._printable_status(doc))
	finally:
		frappe.db.set_single_value("Print Settings", "allow_print_for_cancelled", allowed)
		frappe.clear_document_cache("Print Settings", "Print Settings")
		frappe.db.commit()
