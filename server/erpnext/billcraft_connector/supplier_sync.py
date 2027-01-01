"""The vendor sync on the BillCraft page. BillCraft compares and decides, and people here answer its questions.

A value of BillCraft is saved in ERPNext with the rights of the person. Everything else is a request to BillCraft, which
checks it once more against what the person saw.
"""

import json
import time

import frappe
from frappe import _
from frappe.permissions import get_role_permissions, get_user_permissions
from frappe.utils import get_fullname

from billcraft_connector import live, overview, page, suppliers, vendors
from billcraft_connector.errors import Refused

REQUEST = "BillCraft Vendor Request"
STATUS = {vendors.WAITING: "Waiting", vendors.DONE: "Done", vendors.FAILED: "Failed"}
STATES = {status: state for state, status in STATUS.items()}
STORED = ["vendors", "vendors_at", "vendors_problem"]
SUPPLIER, ACCOUNT = suppliers.SUPPLIER, suppliers.ACCOUNT


def stored(company):
    return frappe.db.get_value(live.CONNECTION, {"company": company}, STORED, as_dict=True) or frappe._dict()


def save_list(company, values):
    frappe.db.set_value(live.CONNECTION, {"company": company}, values, update_modified=False)


def rows(company):
    """What people asked BillCraft for, latest first."""
    found = frappe.get_all(
        REQUEST, {"company": company}, ["name", "kind", "title", "input", "person", "status", "reason", "changed_at as at"],
        order_by="changed_at desc, name", limit_page_length=500,
    )  # fmt: skip
    for row in found:
        row.state = STATES[row.status]
    return found


def changes_all_suppliers(person=None):
    """The list has the bank details of all suppliers. ERPNext can limit a person to some of them."""
    person = person or frappe.session.user
    rights = get_role_permissions(frappe.get_meta(SUPPLIER), user=person)
    if not (rights.get("read") and rights.get("write")) or {"read", "write"} & set(rights.get("if_owner") or {}):
        return False
    return not any(
        doctype != "Company" and rule.get("applicable_for") in (None, "", SUPPLIER)
        for doctype, rules in get_user_permissions(person).items() if doctype in limits()
        for rule in rules
    )  # fmt: skip


def limits():
    return {field.options for field in frappe.get_meta(SUPPLIER).get_link_fields()} | {SUPPLIER}


def may_change_accounts():
    return bool(frappe.has_permission(ACCOUNT, "write") and frappe.has_permission(ACCOUNT, "create"))


@frappe.whitelist()
def state(company):
    """What needs a person, and what only one side has."""
    page.check(company)
    if not live.accepts(company, vendors.FIND):
        return {"state": "off" if live.describe_page(company)["connection"]["state"] != "never" else "hidden"}
    if not changes_all_suppliers():
        return {"state": "limited"}
    connection, asked = stored(company), rows(company)
    waiting = is_waiting(company)
    found = vendors.describe(
        connection.vendors, connection.vendors_problem, connection.vendors_at, waiting, live.is_active(company), asked,
        lambda ids: read(company, ids))  # fmt: skip
    found.update(
        bank=may_change_accounts(), create=bool(frappe.has_permission(SUPPLIER, "create")), without=None,
        requests=[
            {"id": row.name, "kind": row.kind, "title": row.title, "state": row.state, "reason": row.reason, "person": get_fullname(row.person),
             "at": overview.moment(row.at)}
            for row in vendors.recent(asked)
        ],
    )  # fmt: skip
    if connection.vendors:
        found["without"] = without_vendor(company, connection.vendors, asked)
    return found


def is_waiting(company):
    """Whether BillCraft still has to send its list."""
    return bool(frappe.db.exists(live.CHANGE, {"company": company, "kind": vendors.FIND}))


def read(company, ids):
    found = {}
    for id in ids:
        if name := suppliers.find(company, id):
            snapshot = suppliers.snapshot(name)
            found[id] = {"id": id, "record": name, "name": snapshot["values"]["name"], "values": snapshot["values"]}
    return found


def without_vendor(company, found, asked):
    """The suppliers of ERPNext that BillCraft does not have as far as it said, the newest first."""
    names = {row.billcraft_id: row.name for row in frappe.get_list(
        SUPPLIER, suppliers.mapped_records.usable(SUPPLIER, company) + [["billcraft_id", "is", "set"]], ["name", "billcraft_id"],
        order_by="creation desc, name", limit_page_length=0)}  # fmt: skip
    left, similar = vendors.without_vendor(found, asked, names)
    shown = []
    pending = vendors.pending(asked)
    for id in left[: vendors.SHOWN]:
        snapshot = suppliers.snapshot(names[id])
        shown.append({"id": id, "record": names[id], "name": snapshot["values"]["name"], "version": snapshot["revision"], "asked": id in pending,
                      "details": [[field, vendors.value(field, snapshot["values"])] for field in ("vat_id", "postal_address")],
                      "matches": similar.get(id, [])})  # fmt: skip
    return {"count": len(left), "suppliers": shown}


# What people do


def check(company, kind=vendors.FIND):
    page.check(company)
    if not changes_all_suppliers():
        frappe.throw(_("You need the right to change all suppliers."), frappe.PermissionError)
    # The lock comes first in a new transaction, because BillCraft can be sending a result right now.
    live.lock(company)
    if not live.accepts(company, kind):
        frappe.throw(_("The vendor sync is off. An administrator can turn it on in BillCraft, on the page of the ERPNext plugin."))


@frappe.whitelist(methods=["POST"])
def search(company, waiting=0, billcraft=0):
    """Ask BillCraft for its list, after the first entries of both parts."""
    check(company)
    ask_for_list(company, vendors.reference(waiting, billcraft))
    return {}


def ask_for_list(company, reference):
    """One list at a time. The latest wish counts."""
    live.remove({"company": company, "kind": vendors.FIND, "position": 0})
    # Not live.ask(). BillCraft can already be answering the same question with what was there before.
    frappe.get_doc({"doctype": live.CHANGE, "company": company, "kind": vendors.FIND, "reference": reference}).db_insert()


def ask_again(company):
    """What the page shows is no longer up to date."""
    found = stored(company).vendors
    skipped = json.loads(found)["skipped"] if found else {"waiting": 0, "billcraft": 0}
    ask_for_list(company, vendors.reference(**skipped))


def ask(company, kind, title, **input):
    """Queue an action for BillCraft, unless it is working on the same vendor or supplier."""
    if vendors.subjects(kind, input) & vendors.pending(rows(company)):
        frappe.throw(_("BillCraft is still working on this supplier."))
    forget(company)
    doc = frappe.get_doc({
        "doctype": REQUEST, "company": company, "kind": kind, "title": title[:140], "input": json.dumps(input), "person": frappe.session.user,
        "status": STATUS[vendors.WAITING], "changed_at": time.time(),
    }).insert(ignore_permissions=True)  # fmt: skip
    live.ask(company, kind, doc.name)
    return {"changed": False}


@frappe.whitelist(methods=["POST"])
def start(company, chosen):
    """Start the sync of vendors whose differences the person has seen."""
    check(company, vendors.START)
    found = stored(company).vendors
    chosen = [vendors.chosen_entry(found, item.get("vendor"), item.get("version")) for item in frappe.parse_json(chosen)]
    if not chosen or any(item is None or item["condition"] != "start" for item in chosen):
        return {"changed": True}
    title = chosen[0]["name"] if len(chosen) == 1 else _("{0} suppliers").format(len(chosen))
    return ask(company, vendors.START, title, vendors=[{"vendor": item["vendor"], "version": item["version"]} for item in chosen])


@frappe.whitelist(methods=["POST"])
def keep(company, vendor, field, billcraft, erp):
    """BillCraft takes the value of ERPNext."""
    check(company, vendors.KEEP)
    found = vendors.chosen_detail(stored(company).vendors, vendor, field, billcraft, erp)
    if not found or current(company, found[0], field) != erp:
        return {"changed": True}
    return ask(company, vendors.KEEP, found[0]["name"], vendor=vendor, field=field, billcraft=billcraft, erp=erp)


def current(company, entry, field):
    """The value in ERPNext now, or None if the supplier is gone."""
    name = suppliers.find(company, entry["record"])
    return vendors.value(field, suppliers.snapshot(name)["values"]) if name else None


@frappe.whitelist(methods=["POST"])
def save(company, vendor, field, billcraft, erp):
    """Save the value of BillCraft in ERPNext. This is also how a person confirms another bank account."""
    check(company)
    found = vendors.chosen_detail(stored(company).vendors, vendor, field, billcraft, erp)
    name = found and suppliers.find(company, found[0]["record"])
    if not name:
        return {"changed": True}
    entry, detail = found
    values = vendors.update_of(detail)
    if entry["condition"] not in ("decide", "waiting") or detail["step"] not in ("conflict", "to_erp") or values is None:
        frappe.throw(_("Enter this value in ERPNext."))
    if vendors.changes_accounts(values) and not may_change_accounts():
        frappe.throw(_("You need the right to change bank accounts."), frappe.PermissionError)
    # Both locks come first in a new transaction. The list can be another one since.
    live.lock(company)
    suppliers.lock(name)
    connection = stored(company)
    if vendors.changes_accounts(values) and not vendors.is_current(connection.vendors, is_waiting(company), live.is_active(company)):
        frappe.throw(_("BillCraft has to compare the supplier again before you can confirm its bank account. Select Check again."))
    if not vendors.chosen_detail(connection.vendors, vendor, field, billcraft, erp) or current(company, entry, field) != erp:
        return {"changed": True}
    with_text(suppliers.save, name, values)
    ask_again(company)
    return {"changed": False}


def with_text(action, *args):
    try:
        return action(*args)
    except Refused as error:
        frappe.throw(str(error))


@frappe.whitelist(methods=["POST"])
def link(company, vendor, version, record):
    """Link a vendor of BillCraft with a supplier. BillCraft then compares them, and nothing changes before the start."""
    check(company, vendors.LINK)
    found = vendors.chosen_vendor(stored(company).vendors, vendor, version, rows(company))
    if not found or not suppliers.find(company, record):
        return {"changed": True}
    return ask(company, vendors.LINK, found["name"], vendor=vendor, version=version, record=record)


@frappe.whitelist(methods=["POST"])
def create_supplier(company, vendor, version):
    """Create a supplier from a vendor of BillCraft with the rights of the person, and link both."""
    check(company, vendors.LINK)
    found = vendors.chosen_vendor(stored(company).vendors, vendor, version, rows(company))
    if not found:
        return {"changed": True}
    if vendor in vendors.pending(rows(company)):
        frappe.throw(_("BillCraft is still working on this supplier."))
    values, left = vendors.new_supplier(found)
    name = with_text(suppliers.create, values)
    record = frappe.db.get_value(SUPPLIER, name, "billcraft_id")
    return {**ask(company, vendors.LINK, found["name"], vendor=vendor, version=version, record=record), "record": name, "left": left}


@frappe.whitelist(methods=["POST"])
def create_vendor(company, record, version):
    """Create a vendor in BillCraft from a supplier."""
    check(company, vendors.CREATE)
    name = suppliers.find(company, record)
    if not name or suppliers.snapshot(name)["revision"] != version:
        return {"changed": True}
    return ask(company, vendors.CREATE, frappe.db.get_value(SUPPLIER, name, "supplier_name"), record=record, version=version)


# BillCraft's side


def describe_search(request):
    skipped = vendors.skips(request.reference)
    return {"skip_waiting": skipped["waiting"], "skip_billcraft": skipped["billcraft"]}


def searched(company, reference, result):
    if live.accepts(company, vendors.FIND):
        save_list(company, vendors.received(reference, result))


def describe(request):
    """The input of an action, or None if it is no longer wanted."""
    row = frappe.db.get_value(REQUEST, request.reference, ["input", "person", "status"], as_dict=True)
    if not row or row.status != STATUS[vendors.WAITING]:
        return None
    # The request can have waited for long.
    if not frappe.db.get_value("User", row.person, "enabled") or not changes_all_suppliers(row.person):
        settle(request.reference, vendors.FAILED, vendors.NO_RIGHT)
        return None
    return json.loads(row.input)


def settle(name, state, reason):
    frappe.db.set_value(REQUEST, name, {"status": STATUS[state], "reason": reason, "changed_at": time.time()})


def give_up(company, reason):
    """Ends the requests that still wait, so that nobody is surprised by them later."""
    for name in frappe.get_all(REQUEST, {"company": company, "status": STATUS[vendors.WAITING]}, pluck="name"):
        settle(name, vendors.FAILED, reason)
    live.remove({"company": company, "kind": ["in", vendors.ACTIONS]})
    forget(company)


def forget(company):
    frappe.db.delete(REQUEST, {
        "company": company, "status": ["!=", STATUS[vendors.WAITING]], "changed_at": ["<", time.time() - vendors.KEEP_REQUESTS]})


def answered(name, result):
    row = frappe.db.get_value(REQUEST, name, ["company", "status"], as_dict=True, for_update=True)
    if not row or row.status != STATUS[vendors.WAITING]:
        return
    settle(name, *vendors.outcome(result))
    ask_again(row.company)
