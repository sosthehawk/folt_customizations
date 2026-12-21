"""Links in FoLT's emails open the FoLT app, not the Desk.

People work in the FoLT app (the React UI, folt-workflow-ui), which is served from its own host,
yet every emailed link was built with `get_url_to_form` -- the site's `host_name` plus
`/desk/<doctype>/<name>` -- so "REQ-2026-00367 is waiting for you" dropped the reader into the
Desk. Frappe has a single "where am I" setting and it belongs to the ERP, so the app's address
is a setting of its own:

    bench --site <site> set-config folt_ui_url https://<the app's public URL>

Locally that is http://localhost:8090. A site without it keeps the Desk links it always had,
so nothing breaks before the setting is made.

WHICH PAGE. The app owns its routes -- workflow documents under /d/, the Finance vouchers,
Procurement records and Programs master data each in their own module -- and restating that
table here would drift. So a link is `<app>/open/<desk slug>/<name>`: the Desk's own URL shape
on the app's host. The app's /open route (src/pages/Open.tsx, lib/whereOpens.openPathFromDesk)
sends it to the document's screen, or on to the Desk for a doctype it has no screen for.

Used by the workflow-action email (Email Template "FoLT Workflow Action", which every FoLT
workflow state names as its next_action_email_template), the committee email and the leave
emails. Registered as a Jinja method so the Email Template can call it.

THE EMAIL'S BUTTONS. Frappe's workflow email also carries one button per action (Approve,
Reject, Submit...), each a signed GET to `apply_action` on the ERP host that moves the document
there and then, unseen. templates/emails/workflow_action.html (this app's copy, which frappe's
template loader prefers over frappe's own) sends each to `<app>/open/...?action=<action>`
instead -- folt_ui_action_link -- where the document opens with that action's confirm dialog, so
the step is taken signed in, signed (approval signatures) and with a reason where one is due.
"""

from urllib.parse import parse_qs, quote, urlsplit

import frappe
from frappe.utils import get_url_to_form


def folt_ui_url(path: str = "") -> str | None:
    """`folt_ui_url` from site config with `path` appended, or None when the site has none."""
    base = (frappe.conf.get("folt_ui_url") or "").strip().rstrip("/")
    if not base:
        return None
    return base + ("/" + path.lstrip("/") if path else "")


def folt_ui_link(doctype: str, name: str) -> str:
    """Where an email should send someone to open a document: the FoLT app, else the Desk."""
    slug = doctype.lower().replace(" ", "-")
    # Slashes stay: a Salary Slip is "Sal Slip/HR-EMP-00002/00002" and the app's route is a splat
    # that encodes each segment on its own. Everything else is escaped, so a # or ? in a name
    # cannot turn into a fragment or a query.
    return folt_ui_url(f"open/{quote(slug)}/{quote(str(name), safe='/')}") or get_url_to_form(doctype, name)


def folt_ui_page(path: str, doctype: str, name: str) -> str:
    """A fixed page of the app (e.g. /hr/leave), falling back to the document in the Desk."""
    return folt_ui_url(path) or get_url_to_form(doctype, name)


def folt_ui_action_link(action_link: str) -> str:
    """An approval email's button, re-pointed from frappe's signed apply_action URL to the app.

    The doctype, name and action are read back off frappe's own link (apply_action and
    confirm_action both carry them), so the email keeps frappe's choice of who gets which
    buttons. Without folt_ui_url, or for a link that does not carry them, the button is left as
    frappe made it.
    """
    query = parse_qs(urlsplit(action_link or "").query)
    doctype, name, action = (query.get(key, [None])[0] for key in ("doctype", "docname", "action"))
    if not (doctype and name and action and folt_ui_url()):
        return action_link
    return f"{folt_ui_link(doctype, name)}?action={quote(action)}"
