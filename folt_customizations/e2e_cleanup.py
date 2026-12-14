"""How an e2e script removes the documents it made, without rewriting the site's history.

The rule: a DRAFT may be deleted; anything that was ever SUBMITTED is cancelled and kept.

Deleting a submitted-then-cancelled document is not a clean undo, and the e2e scripts did it
for months (the Deleted Document log held 37 purchase invoices, 82 journal entries, 85 receipts,
65 orders...). Two things go wrong:

* its ledger rows stay. Cancelling posts reversing GL / stock ledger rows and marks them
  cancelled; deleting the voucher with force=True skips the link check that would have refused
  it, so the rows survive with a voucher_no that points at nothing.
* its NUMBER goes back into the series. Frappe rolls a naming series back when the newest
  document in it is deleted (revert_series_if_last), so the next real document is given the
  same number. On 2026-12-14 a live draft invoice, ACC-PINV-2026-00091, could not be deleted
  because a deleted e2e invoice of that number had left cancelled GL rows behind, and the live
  purchase order PUR-ORD-2026-00074 had inherited the number of a deleted e2e order.

A cancelled document is how an accounting system records a mistake: it stays, readable,
reversed, and holds its number. A draft never posted anything, so deleting it is harmless.

Teardowns therefore select by their own markers as before and hand each document to
`discard`, in dependants-first order (payment before invoice before receipt before order):
cancelling a document that a still-submitted one links to is refused, just as deleting was.
Selectors may still return documents an earlier run already cancelled; `discard` leaves those.
"""

import frappe


def discard(doctype: str, name: str) -> str:
	"""Remove a test document the way the books allow. Returns what was done."""
	docstatus = frappe.db.get_value(doctype, name, "docstatus")
	if docstatus is None:
		return "gone"
	if docstatus == 0:
		frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
		return "deleted"
	if docstatus == 1:
		doc = frappe.get_doc(doctype, name)
		doc.flags.ignore_permissions = True
		doc.cancel()
		return "cancelled"
	return "kept"
