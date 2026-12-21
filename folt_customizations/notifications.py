import frappe
from frappe import _
from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification
from frappe.model.workflow import get_workflow
from frappe.utils import get_url_to_form
from frappe.utils.user import get_users_with_role

# The call to action belongs to the same lockup as the FoLT logo in the masthead above it,
# so the accent is the shared one -- see branding.EMAIL_ACCENT.
from folt_customizations.branding import EMAIL_ACCENT
from folt_customizations.procurement import COMMITTEE_REVIEW_STATE, EVALUATION_DOCTYPE
from folt_customizations.ui_links import folt_ui_link
from folt_customizations.workflow import is_own_todo, roles_the_owner_can_move

# FoLT runs nine approval workflows, and until now nobody was told when a document landed in
# their queue. Two things were switched off, and both gates have to be open for frappe to send
# anything: `send_email_alert` on the Workflow, AND `send_email` on the Workflow Document State
# the document has just entered. The fixtures set both everywhere bar one state, `Committee
# Reviewing`, which has a named audience of its own -- see notify_committee_members below.
#
# That covers email. This module covers the Desk bell, because the email path is gated on an
# outgoing Email Account -- `send_workflow_action_email` swallows the resulting
# OutgoingEmailError and logs it, so approvers would hear nothing on a site without one. A
# Notification Log entry needs no mail server at all, so the bell always lands.
#
# The bell does NOT double as email: type "Alert" is in frappe's `notification_skip_email_types`
# hook, so notification_log.after_insert deliberately skips mailing it. Anything that has to
# reach an inbox has to send its own -- see notify_committee_members below.


def notify_pending_approvers(doc, method=None):
    """Tell everyone who can act on a document that it is waiting for them.

    Hooked on Workflow Action.after_insert. Frappe writes exactly one Workflow Action per
    transition, carrying `permitted_roles` -- the roles allowed to make the *next* move -- so
    this is the single point that knows a task has just landed in somebody's queue. Hanging
    the notification here rather than on each document's `on_change` means every FoLT workflow
    is covered, including any added later, without this file naming a single doctype.
    """
    if doc.status != "Open":
        return

    roles = [row.role for row in (doc.permitted_roles or [])]
    if not roles:
        return

    # A Procurement Committee Evaluation names its own committee, and notify_committee_members
    # has already told exactly those people to go and score. Broadcasting to the whole
    # `Procurement Committee` role on top of that reaches the wrong people, twice over.
    if doc.reference_doctype == EVALUATION_DOCTYPE and doc.workflow_state == COMMITTEE_REVIEW_STATE:
        if frappe.db.exists(
            "Procurement Committee Member",
            {"parent": doc.reference_name, "parenttype": EVALUATION_DOCTYPE, "parentfield": "members"},
        ):
            return

    # Frappe writes a Workflow Action for the initial state too, where the pending action is
    # the author's own -- submitting their own draft. Notifying every holder of the author's
    # role about an unsubmitted document is pure noise: before this guard, one new Purchase
    # Order alerted every Purchase User on the site while it was still in Draft. The rule is
    # stated in workflow.is_own_todo, because the My Tasks page needs the same answer to sort a
    # document into Drafts rather than Awaiting.
    owner = frappe.db.get_value(doc.reference_doctype, doc.reference_name, "owner")
    owner_roles = roles_the_owner_can_move(get_workflow(doc.reference_doctype), doc.workflow_state)
    if frappe.session.user == owner and is_own_todo(owner, [r for r in roles if r in owner_roles]):
        return

    recipients = {user for role in roles for user in get_users_with_role(role)}
    # The person who just moved the document does not need telling they moved it. Worth doing
    # explicitly: `make_notification_logs` skips self-notification for every type EXCEPT
    # "Alert", which is the type used below.
    recipients.discard(frappe.session.user)
    if not recipients:
        return

    title = frappe.db.get_value(doc.reference_doctype, doc.reference_name, "name")
    enqueue_create_notification(
        sorted(recipients),
        {
            "type": "Alert",
            "subject": _("{0} {1} is awaiting your approval").format(
                _(doc.reference_doctype), doc.reference_name
            ),
            "email_content": _("{0} {1} moved to <b>{2}</b> and is waiting on {3}.").format(
                _(doc.reference_doctype),
                frappe.bold(title or doc.reference_name),
                _(doc.workflow_state or ""),
                ", ".join(_(role) for role in sorted(roles)),
            ),
            "document_type": doc.reference_doctype,
            "document_name": doc.reference_name,
            "from_user": frappe.session.user,
            "link": get_url_to_form(doc.reference_doctype, doc.reference_name),
        },
    )


# --- Procurement Committee Evaluation --------------------------------------------------------
# The role broadcast above answers "who can move this document"; a competitive bidding
# evaluation also has to answer "who was appointed to score this RFQ", and those are not the
# same people. FoLT's committee for a given RFQ is the `members` table on the document -- the
# `Procurement Committee` role is everyone who has ever sat on one.


def notify_committee_members(doc):
    """Ask the members named on an evaluation to go and score the quotations.

    Called from ProcurementCommitteeEvaluation.on_update when the document enters
    `Committee Reviewing`.

    Sends the bell notification AND an email, because in v16 those are two separate deliveries
    and neither is a substitute for the other. Notification type "Alert" is listed in frappe's
    `notification_skip_email_types` hook, so a Notification Log of that type never mails itself
    (notification_log.after_insert -> is_email_notifications_enabled_for_type). The bell needs no
    mail server and always lands; the email is sent explicitly here and is best-effort.

    The workflow's own role-wide email for this state is switched off in fixtures/workflow.json
    (`send_email: 0` on the `Committee Reviewing` Workflow Document State) so the two do not
    both land. Only the email is gated on that flag -- frappe still writes the Workflow Action
    records, so the pending-approver machinery above is unaffected.
    """
    recipients = _active_users(row.member for row in (doc.members or []) if row.member)
    # Whoever just sent the document to the committee does not need telling that they did. They
    # may well be on the committee themselves -- only `requested_by` is barred from it.
    recipients.discard(frappe.session.user)
    if not recipients:
        return

    quotations = len({row.supplier_quotation for row in (doc.quotation_scores or []) if row.supplier_quotation})
    link = get_url_to_form(doc.doctype, doc.name)
    subject = _("{0} is waiting for your committee score").format(doc.name)

    # The bell has a line of its own: it is read in a dropdown next to the document it points
    # at, so it needs the ask and nothing else. The email carries the same ask with the detail
    # a reader outside the Desk has no other way to get.
    enqueue_create_notification(
        sorted(recipients),
        {
            "type": "Alert",
            "subject": subject,
            "email_content": _(
                "{0} is with the Procurement Committee. Please score the supplier quotations and"
                " tick <b>Reviewed / Signed</b> on your row."
            ).format(frappe.bold(doc.name)),
            "document_type": doc.doctype,
            "document_name": doc.name,
            "from_user": frappe.session.user,
            "link": link,
        },
    )

    try:
        frappe.sendmail(
            recipients=sorted(recipients),
            subject=subject,
            # The bell is read in the Desk, so its link stays there; the email opens the FoLT app.
            message=_committee_email_body(doc, folt_ui_link(doc.doctype, doc.name), quotations),
            # `with_container` and `header` are what put the email in frappe's framed layout,
            # with the FoLT logo in the masthead (branding._apply_email_brand_logo) and a
            # coloured indicator beside the title. Without either, standard.html renders the
            # message full-width and unbranded -- see email_body.get_formatted_html.
            header=[_("Committee Evaluation"), "orange"],
            with_container=True,
            reference_doctype=doc.doctype,
            reference_name=doc.name,
        )
    except frappe.OutgoingEmailError:
        # A site with no default outgoing account still gets the bell. Losing the email is not
        # worth rolling back the workflow transition that triggered it.
        doc.log_error(_("Could not email the procurement committee"))


def _committee_email_body(doc, link, quotations):
    """The committee email as HTML, styled for a mail client rather than for the Desk.

    Two constraints shape this. Frappe inlines its own email stylesheet over the result
    (`inline_style_in_html` -> premailer), so `table`, `btn btn-primary` and `text-muted` are
    reused from there instead of restated -- the email then matches every other email the site
    sends. And a mail client is not a browser: the button is a bordered table cell with an
    inline background rather than a styled `<a>`, because Outlook drops padding and background
    on an anchor and would render the call to action as bare underlined text.

    The link opens the document in the FoLT app (`ui_links.folt_ui_link`, site config
    `folt_ui_url`); a site without that setting falls back to the Desk, built from `host_name`.
    """
    rows = [(_("Request for Quotation"), doc.request_for_quotation or _("Not linked"))]
    if doc.activity_requisition:
        rows.append((_("Activity Requisition"), doc.activity_requisition))
    rows.append((_("Quotations to score"), quotations or _("None received yet")))
    rows.append((_("Committee"), _("{0} member(s)").format(len(doc.members or []))))

    detail = "".join(
        f'<tr><td style="padding:6px 12px 6px 0;color:#6b7280;white-space:nowrap">{label}</td>'
        f'<td style="padding:6px 0"><b>{value}</b></td></tr>'
        for label, value in rows
    )

    return f"""
<p>{_("You have been appointed to the procurement committee for this evaluation.")}</p>
<p>{_("Please score each supplier quotation on the evaluation grid, then tick <b>Reviewed / Signed</b> on your own row. The award cannot be recommended until a quorum of members has signed off.")}</p>
<table role="presentation" cellpadding="0" cellspacing="0" border="0"
       style="margin:20px 0;font-size:14px">{detail}</table>
<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:24px 0">
    <tr><td align="center" bgcolor="{EMAIL_ACCENT}" style="border-radius:6px">
        <a href="{link}" class="btn btn-primary"
           style="display:inline-block;padding:11px 22px;background-color:{EMAIL_ACCENT};
                  border:1px solid {EMAIL_ACCENT};border-radius:6px;color:#ffffff;
                  font-size:14px;font-weight:600;text-decoration:none">{_("Score the quotations")}</a>
    </td></tr>
</table>
<p class="text-muted" style="font-size:12px">{_("Or open it directly:")} <a href="{link}">{link}</a></p>
"""


def _active_users(users) -> set[str]:
    """The enabled subset of `users` -- notifying a deactivated login is a dead end."""
    users = {user for user in users if user}
    if not users:
        return set()
    return set(frappe.get_all("User", filters={"name": ["in", list(users)], "enabled": 1}, pluck="name"))


# --- taking a notification off the bell ------------------------------------------------------
# Everything above puts things ON the bell. Frappe has nothing that takes one off:
# `get_notification_logs` returns the reader's newest twenty Notification Logs regardless of
# `read`, the dropdown offers only `mark_as_read` / `mark_all_as_read`, and the sole thing that
# ever deletes a row is `NotificationLog.clear_old_logs`, at 180 days.
#
# On a site that notifies nine approval workflows that is not a tidiness problem. Twenty slots
# is a fortnight of read alerts, after which the document somebody is actually waiting on is off
# the bottom of the dropdown -- so the bell stops being a list of what needs doing, which is the
# whole reason notify_pending_approvers writes to it. This is the missing half.


@frappe.whitelist()
def clear_read_notifications(name: str | None = None) -> int:
    """Delete the caller's read bell notifications -- one row if `name` is given, all of them if
    not -- and return how many went, which is what the Desk reports back to the reader.

    THE FILTER IS THE PERMISSION CHECK, and it is applied to the delete itself rather than
    checked beforehand: `for_user` is always the session user, so a name belonging to somebody
    else's bell matches nothing instead of being refused, and there is no path from this endpoint
    to another user's row. That is exactly how frappe's own `mark_all_as_read` is written.

    `read = 1` is part of the same filter, and not only for the obvious reason. An unread
    notification is a task nobody has looked at yet; it is also counted, and the Desk keeps that
    count by arithmetic (NotificationsView.update_count_badge starts from
    `frappe.boot.notification_unread_count` and adds and subtracts) rather than by asking. So
    deleting an unread row would leave the bell claiming work that no longer exists until the
    next reload. folt_notifications.js offers the control on read rows only, for the same reason.

    DELETE RATHER THAN A `dismissed` FLAG. A flag would have to be honoured by
    `get_notification_logs`, which is frappe's own whitelisted and http_cached method, so FoLT
    would have to ship a replacement for it and keep it in step forever. And nothing depends on
    these rows: the record of who was asked to approve what, and when, is the Workflow Action and
    the document's own timeline (workflow_access.record_rejection_reason), which is why frappe is
    content to delete them wholesale at 180 days. A notification is a nudge, not the audit trail.

    Notification Log grants role `All` nothing but `read`, so there is no Desk delete to fall
    back on and no permission to widen -- which is why this runs as a whitelisted method with an
    explicit filter rather than as `frappe.delete_doc`.
    """
    filters = {"for_user": frappe.session.user, "read": 1}
    if name:
        filters["name"] = str(name)

    # Counted before the delete because `frappe.db.delete` runs a bare DELETE and its return
    # value is the driver's, not a row count the caller can rely on.
    count = frappe.db.count("Notification Log", filters)
    if count:
        frappe.db.delete("Notification Log", filters)

    return count


# --- what the /folt bell reads ------------------------------------------------------------
# frappe has a whitelisted `get_notification_logs`, and the SPA deliberately does not call it.
# Three reasons, each sufficient on its own:
#
#  1. It is wrapped in @http_cache(max_age=60, stale_while_revalidate=3600). A bell that has just
#     rung would be served a list up to a minute old -- which is precisely the failure a live push
#     exists to prevent, arriving through the front door.
#  2. It returns no unread count. The Desk does not need one from the server: it takes
#     frappe.boot.notification_unread_count and maintains it by arithmetic thereafter (see
#     clear_read_notifications below, which is entirely about that). The SPA's boot payload has no
#     such key, and putting one there would bake a number into a server-rendered page that goes
#     stale the moment a colleague acts.
#  3. It selects fields=["*"]. The bell draws ten of them.


@frappe.whitelist()
def bell(limit: int = 20) -> dict:
    """The caller's newest notifications, and how many are unread.

    THE FILTER IS THE PERMISSION CHECK, the same way it is in clear_read_notifications: `for_user`
    is always the session user, so there is no path from this endpoint to anybody else's bell.
    """
    limit = frappe.utils.cint(limit) or 20

    logs = frappe.get_all(
        "Notification Log",
        filters={"for_user": frappe.session.user},
        fields=[
            "name",
            "subject",
            "email_content",
            "type",
            "document_type",
            "document_name",
            "from_user",
            "link",
            "read",
            "creation",
        ],
        order_by="creation desc",
        limit=limit,
    )

    senders = {log["from_user"] for log in logs if log["from_user"]}
    named = (
        {
            row.name: row.full_name or row.name
            for row in frappe.get_all(
                "User", filters={"name": ("in", list(senders))}, fields=["name", "full_name"]
            )
        }
        if senders
        else {}
    )
    for log in logs:
        log["from_user_name"] = named.get(log["from_user"])

    return {
        "unread": frappe.db.count("Notification Log", {"for_user": frappe.session.user, "read": 0}),
        "logs": logs,
    }


@frappe.whitelist()
def mark_notifications_read(name: str | None = None) -> int:
    """Mark the caller's notifications read -- one if `name` is given, all of them if not.

    The other half of clear_read_notifications, which deletes `read = 1` rows and therefore has
    nothing to work on until something sets the flag. In the Desk frappe's own `mark_as_read`
    does this; the SPA has no such handle, so it gets one here rather than reaching into
    frappe.desk for a method whose signature it does not control.

    Same filter-is-the-check shape: `for_user` is pinned to the session user, so a name belonging
    to somebody else's bell matches nothing rather than being refused.
    """
    filters = {"for_user": frappe.session.user, "read": 0}
    if name:
        filters["name"] = str(name)

    count = frappe.db.count("Notification Log", filters)
    if count:
        frappe.db.set_value("Notification Log", filters, "read", 1, update_modified=False)
    return count
