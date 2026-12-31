"""Links between invoices that BillCraft and ERPNext both have already, on the BillCraft page.

BillCraft lists its invoices without a record, and searches ERPNext for each of them. A person compares both sides and
confirms one link. BillCraft checks it once more and saves it. Nothing changes in the invoice in ERPNext.
"""

import time

import frappe
from frappe import _
from frappe.utils import get_fullname

from billcraft_connector import live, page, purchase_invoices, routing, unlinked

INVOICE, LINK = routing.INVOICE, "BillCraft Link"
STATUS = {unlinked.WAITING: "Waiting", unlinked.LINKED: "Linked", unlinked.FAILED: "Failed"}
STATES = {status: state for state, status in STATUS.items()}
RECENT = 5
STORED = ["unlinked", "unlinked_at", "unlinked_problem"]


def stored(company):
    return frappe.db.get_value(live.CONNECTION, {"company": company}, STORED, as_dict=True) or frappe._dict()


def save(company, values):
    frappe.db.set_value(live.CONNECTION, {"company": company}, values, update_modified=False)


def rows(company):
    """The links that somebody asked for on this page, latest first."""
    found = frappe.get_all(
        LINK, {"company": company}, ["name", "document", "title", "record", "person", "status", "reason", "changed_at as at"],
        order_by="changed_at desc, name", limit_page_length=unlinked.MAX_RECORDS,
    )  # fmt: skip
    for row in found:
        row.state = STATES[row.status]
    return found


@frappe.whitelist()
def state(company):
    """BillCraft's invoices without a record with their possible matches, and ERPNext's invoices without a document."""
    page.check(company)
    if not live.accepts(company, unlinked.FIND):
        return {"state": "off" if live.describe_page(company)["connection"]["state"] != "never" else "hidden"}
    if not page.reads_all_invoices():
        return {"state": "limited"}
    connection, links = stored(company), rows(company)
    waiting = bool(frappe.db.exists(live.CHANGE, {"company": company, "kind": unlinked.FIND}))
    found = unlinked.describe(
        connection.unlinked, connection.unlinked_problem, connection.unlinked_at, waiting, live.is_active(company), links,
        lambda ids: read(company, ids))  # fmt: skip
    found.update(allowed=may_link(company), links=recent(company, links), missing=None)
    if connection.unlinked:
        found["missing"] = missing(company, connection.unlinked, links)
    return found


def may_link(company):
    return live.accepts(company, unlinked.LINK) and bool(frappe.has_permission(INVOICE, "write"))


def read(company, ids):
    """The values of the invoices with these IDs that the person can see, and the IDs of the others."""
    names = frappe.get_all(
        INVOICE, {"company": company, "billcraft_id": ["in", list(ids) or [""]], "docstatus": ["<", 2]}, ["name", "billcraft_id"])  # fmt: skip
    records, hidden = {}, set()
    for row in names:
        invoice = frappe.get_doc(INVOICE, row.name)
        if invoice.has_permission("read"):
            records[row.billcraft_id] = values(invoice)
        else:
            hidden.add(row.billcraft_id)
    return records, hidden


def values(invoice):
    return unlinked.record_of(purchase_invoices.content(invoice), invoice.name, invoice.supplier_name or invoice.supplier)


def recent(company, links):
    """The last links with the names of their invoices, if the person can see them."""
    shown = []
    for row in links:
        name = frappe.db.get_value(INVOICE, {"billcraft_id": row.record, "company": company})
        if name and frappe.has_permission(INVOICE, "read", name):
            shown.append({"id": row.name, "title": row.title, "record": name, "name": name, "state": row.state, "reason": row.reason,
                          "person": get_fullname(row.person), "at": page.overview.moment(row.at)})  # fmt: skip
        if len(shown) == RECENT:
            break
    return shown


def without_document(company, get=frappe.get_list):
    """The newest invoices that did not come from BillCraft. Opening balances have no document."""
    return get(
        INVOICE, {"company": company, "docstatus": ["<", 2], "billcraft_document": ["is", "not set"], "billcraft_id": ["is", "set"],
                  "is_opening": ["!=", "Yes"]},
        ["name", "billcraft_id", "supplier", "supplier_name", "bill_no", "bill_date", "posting_date", "currency", "grand_total",
         "rounded_total", "is_return"],
        order_by="posting_date desc, name desc", limit_page_length=unlinked.MAX_RECORDS,
    )  # fmt: skip


def missing(company, found, links):
    """The invoices of ERPNext that BillCraft does not have as far as it said."""
    invoices = {row.billcraft_id: row for row in without_document(company)}
    left = [invoices[id] for id in unlinked.unlinked_records(found, links, invoices)]
    return {
        "count": len(left), "more": len(invoices) == unlinked.MAX_RECORDS,
        "invoices": [
            {"record": row.name, "name": row.name, "vendor": row.supplier_name or row.supplier, "invoice_number": row.bill_no or None,
             "invoice_date": str(row.bill_date or row.posting_date),
             "total": {"amount": str(abs(row.rounded_total or row.grand_total)), "currency": row.currency}}
            for row in left[: unlinked.SHOWN]
        ],
    }  # fmt: skip


def check(company, kind):
    """For what changes something: the list is only for people who can see all supplier invoices."""
    page.check(company)
    if not page.reads_all_invoices():
        frappe.throw(_("You can only see some supplier invoices."), frappe.PermissionError)
    # The lock comes first in a new transaction, because BillCraft can be sending a result right now.
    live.lock(company)
    if not live.accepts(company, kind):
        frappe.throw(_("BillCraft does not allow links from ERPNext. An administrator can allow them on the page of the ERPNext plugin in BillCraft."))


@frappe.whitelist(methods=["POST"])
def search(company, skip=0):
    """Ask BillCraft for its invoices without a record, after the first ones."""
    check(company, unlinked.FIND)
    ask(company, max(0, int(skip)))
    return {}


def ask(company, skip):
    """One search at a time. The latest wish counts."""
    live.remove({"company": company, "kind": unlinked.FIND, "position": 0})
    live.ask(company, unlinked.FIND, str(skip))


def describe_search(request):
    ids = [row.billcraft_id for row in without_document(request.company, frappe.get_all)]
    return {"skip": int(request.reference), "records": ids}


def searched(company, _reference, result):
    if live.accepts(company, unlinked.FIND):
        save(company, unlinked.received(result))


@frappe.whitelist(methods=["POST"])
def link(company, document, version, record, revision):
    """Ask BillCraft to link what the person has compared. Returns whether anything has changed since."""
    check(company, unlinked.LINK)
    name = frappe.db.get_value(INVOICE, {"billcraft_id": str(record), "company": company})
    if not name:
        return {"changed": True}
    # Both rights, because the link makes BillCraft follow this invoice.
    for right in ("read", "write"):
        frappe.has_permission(INVOICE, right, name, throw=True)
    invoice = frappe.get_doc(INVOICE, name)
    entry = unlinked.chosen(stored(company).unlinked, document, version, record)
    if not entry or invoice.docstatus == 2 or purchase_invoices.content(invoice)["revision"] != revision:
        return {"changed": True}
    waiting = {"company": company, "status": STATUS[unlinked.WAITING]}
    if frappe.db.exists(LINK, {**waiting, "document": document}) or frappe.db.exists(LINK, {**waiting, "record": record}):
        frappe.throw(_("Somebody else is already linking this invoice."))
    doc = frappe.get_doc({
        "doctype": LINK, **waiting, "document": document, "version": version, "record": record, "revision": revision,
        "title": (entry["invoice_number"] or entry["vendor"] or "")[:140], "person": frappe.session.user, "changed_at": time.time(),
    }).insert(ignore_permissions=True)  # fmt: skip
    live.ask(company, unlinked.LINK, doc.name)
    return {"changed": False}


def describe(request):
    """What BillCraft needs to know about a link, or None if it is no longer wanted."""
    row = frappe.db.get_value(
        LINK, request.reference, ["document", "version", "record", "revision", "person", "status"], as_dict=True)  # fmt: skip
    if not row or row.pop("status") != STATUS[unlinked.WAITING]:
        return None
    # The request can have waited for long.
    name = frappe.db.get_value(INVOICE, {"billcraft_id": row.record, "company": request.company})
    if not frappe.db.get_value("User", row.person, "enabled") or name and not all(
            frappe.has_permission(INVOICE, right, name, user=row.person) for right in ("read", "write")):  # fmt: skip
        fail(request.reference, unlinked.NO_RIGHT)
        return None
    return {**row, "person": get_fullname(row.person)}


def fail(name, reason):
    frappe.db.set_value(LINK, name, {"status": STATUS[unlinked.FAILED], "reason": reason, "changed_at": time.time()})


def give_up(company, reason):
    """Ends the links that still wait, so that nobody is surprised by them later."""
    for name in frappe.get_all(LINK, {"company": company, "status": STATUS[unlinked.WAITING]}, pluck="name"):
        fail(name, reason)
    live.remove({"company": company, "kind": unlinked.LINK})


def answered(name, result):
    """BillCraft's result for a link."""
    row = frappe.db.get_value(LINK, name, ["company", "document", "status"], as_dict=True, for_update=True)
    if not row or row.status != STATUS[unlinked.WAITING]:
        return
    state, reason = unlinked.outcome(result)
    frappe.db.set_value(LINK, name, {"status": STATUS[state], "reason": reason, "changed_at": time.time()})
    found = stored(row.company)
    if state == unlinked.LINKED:
        save(row.company, {"unlinked": unlinked.without(found.unlinked, row.document)})
    elif found.unlinked:
        # Something differs from what the person saw, so BillCraft lists it again.
        ask(row.company, frappe.parse_json(found.unlinked)["skip"])
