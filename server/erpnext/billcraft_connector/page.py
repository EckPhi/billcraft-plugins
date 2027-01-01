"""What the BillCraft page shows. The browser only talks to ERPNext, so it never gets a credential."""

from datetime import timezone
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.permissions import get_role_permissions, get_user_permissions
from frappe.utils import get_datetime, get_system_timezone

from billcraft_connector import live, overview, routing, uploads

RECENT = 10
STATES = {"Not Sent": "waiting", "Accepted": "accepted", "Already in BillCraft": "duplicate", "Failed": "failed"}


@frappe.whitelist()
def state(company=None):
    """Everything on the page, for one company that the person can use."""
    companies = check(company)
    preferred = frappe.defaults.get_user_default("Company")
    company = company or (preferred if preferred in companies else companies[0] if companies else None)
    found = {"companies": [{"id": name, "name": name} for name in companies], "company": company}
    if not company:
        return found
    found.update(live.describe_page(company))
    if found["overview"]["state"] == "on" and not reads_all_invoices():
        found["overview"].update(state="limited", sections=[])
    settings = frappe.db.get_value(
        routing.ROUTING, {"company": company}, ["enabled", "address", "notify", "notify_result"], as_dict=True) or frappe._dict()
    found["connection"]["problem"] = settings.notify and settings.notify_result or None
    found["inbox"] = routing.inbox(settings.address) if settings.enabled else None
    found["uploads"] = {
        "allowed": bool(frappe.has_permission(routing.INVOICE, "create")),
        "possible": uploads.is_possible(company),
        "recent": recent(company),
    }
    return found


def is_offered():
    """Whether the start page of ERPNext 16 shows BillCraft: to people who can open the page and read supplier invoices."""
    from frappe.desk.desk_views import DeskViews

    # The list that the menus use. It follows the roles set by an administrator, and the page may not exist before a migration.
    return "billcraft" in DeskViews.get_allowed_pages(cache=True) and bool(
        get_role_permissions(frappe.get_meta(routing.INVOICE)).get("read"))


def check(company=None):
    """Only for people who can read the supplier invoices of the company. Returns the companies they can use."""
    # Not frappe.has_permission, because one shared invoice is enough for that.
    if not get_role_permissions(frappe.get_meta(routing.INVOICE)).get("read"):
        frappe.throw(_("You cannot see supplier invoices."), frappe.PermissionError)
    companies = routing.usable_companies()
    if company and company not in companies:
        frappe.throw(_("You cannot use this company."), frappe.PermissionError)
    return companies


def reads_all_invoices():
    """BillCraft's list has the invoices of all suppliers. ERPNext can limit a person to some of them."""
    meta = frappe.get_meta(routing.INVOICE)
    if "read" in (get_role_permissions(meta).get("if_owner") or {}):
        return False
    linked = {field.options for field in meta.get_link_fields()} | {routing.INVOICE}
    return not any(
        doctype != "Company" and doctype in linked and rule.get("applicable_for") in (None, "", routing.INVOICE)
        for doctype, rules in get_user_permissions(frappe.session.user).items()
        for rule in rules
    )


def recent(company):
    if not frappe.has_permission(uploads.UPLOAD, "read"):
        return []
    rows = frappe.get_list(
        uploads.UPLOAD, {"company": company}, ["name", "file_name", "status", "reason", "sent_at", "creation"],
        order_by="creation desc", limit_page_length=RECENT,
    )  # fmt: skip
    return [
        {"id": row.name, "file_name": row.file_name, "state": STATES[row.status], "text": uploads.shown(row.reason),
         "at": moment(row.sent_at or row.creation)}
        for row in rows
    ]  # fmt: skip


def moment(value):
    """A time in ERPNext's time zone for the browser."""
    local = get_datetime(value).replace(tzinfo=ZoneInfo(get_system_timezone()))
    return overview.moment(local.astimezone(timezone.utc).timestamp())
