"""The live connection. BillCraft asks for changes, and the request waits here until there is one.

BillCraft opens it, so it also works where ERPNext cannot reach BillCraft. The changes come from changes.py, together
with what people in ERPNext ask BillCraft to do. A row gets its position only when it is sent, so a transaction that
commits late cannot end up behind a position that BillCraft has already confirmed.
"""

import threading
import time
from datetime import datetime, timezone

import frappe

from billcraft_connector import client, overview, unlinked, vendors
from billcraft_connector.errors import Refused

CONNECTION = "BillCraft Connection"
CHANGE = "BillCraft Change"
# Web servers commonly end a request after 30 seconds or more.
MAX_WAIT = 25
# A reader that asks again within this time keeps the list. Another BillCraft would take its changes away.
RESERVED = 60
# As long as BillCraft asks, ERPNext does not also send notifications.
ACTIVE = 300
ROWS = 500
# A file name can be long, and BillCraft limits the size of an answer.
REQUESTS = 100
# Transactions that began before the list store nothing in it. After this time, BillCraft reads everything once more.
OVERLAP = 300
# BillCraft reads everything again if it was away for longer, or if more has changed.
MAX_AGE = 7 * 24 * 3600
MAX_ROWS = 10_000
# After this many failures, a change is no longer sent as a notification.
ATTEMPTS = 5
NO_OVERVIEW = {"overview": None, "overview_at": 0, **unlinked.NOTHING, **vendors.NOTHING}


def state(company):
    return frappe.db.get_value(
        CONNECTION, {"company": company}, ["epoch", "handed", "confirmed", "reader", "accepts", "turn", "waiting_until", "seen", "again_at"],
        as_dict=True,
    )  # fmt: skip


def follows(company):
    """Whether BillCraft reads the list, so that changes must be stored."""
    return bool(frappe.db.get_value(CONNECTION, {"company": company}, "epoch"))


def is_active(company):
    found = state(company)
    return bool(found and found.epoch and time.time() - found.seen < ACTIVE)


def accepts(company, kind):
    found = state(company)
    return bool(found and kind in (found.accepts or "").split())


def describe_state(company):
    """For administrators, whether BillCraft reads the list."""
    found = state(company)
    return {
        "active": is_active(company),
        "seen": str(frappe.utils.convert_utc_to_system_timezone(
            datetime.fromtimestamp(found.seen, timezone.utc).replace(tzinfo=None)).replace(tzinfo=None, microsecond=0))
        if found and found.seen else None,
        "uploads": accepts(company, client.UPLOAD_REQUEST),
    }  # fmt: skip


def describe_page(company):
    """The connection and the open work, for everybody who can read the supplier invoices."""
    found = frappe.db.get_value(
        CONNECTION, {"company": company}, ["epoch", "seen", "overview", "overview_at"], as_dict=True) or frappe._dict()
    return {
        "connection": {
            "state": "active" if is_active(company) else "away" if found.seen else "never",
            "seen": overview.moment(found.seen),
            "uploads": takes_uploads(company),
        },
        "overview": overview.describe(found.overview, found.overview_at),
    }


def takes_uploads(company):
    """Whether a BillCraft fetches uploads. It can be away, because files also wait after its list has ended."""
    return accepts(company, client.UPLOAD_REQUEST)


def store_overview(company, reader, found):
    """Replace what is open in BillCraft. None deletes it."""
    if not lock(company) or state(company).reader != reader:
        raise Refused(409, "This BillCraft does not read the changes of this company.")
    try:
        content = None if found is None else overview.clean(found)
    except ValueError:
        raise Refused(400, "overview is invalid.")
    values = {"overview": content, "overview_at": time.time()}
    frappe.db.set_value(CONNECTION, {"company": company}, values, update_modified=False)


def ask(company, kind, reference):
    """Queue a request for BillCraft, unless it is already waiting."""
    values = {"company": company, "kind": kind, "reference": reference}
    if not frappe.db.exists(CHANGE, values):
        frappe.get_doc({"doctype": CHANGE, **values}).db_insert()


def withdraw(kind, reference):
    remove({"kind": kind, "reference": reference})


def give_up_links(company, reason):
    from billcraft_connector import links

    links.give_up(company, reason)


def give_up_suppliers(company, reason):
    from billcraft_connector import supplier_sync

    supplier_sync.give_up(company, reason)


def remove(filters):
    delete(frappe.get_all(CHANGE, filters, pluck="name"))


def delete(names):
    # One by one. Any other condition can also lock the rows that bookings are adding, or the gaps for them.
    for name in names:
        frappe.db.sql(f"delete from `tab{CHANGE}` where name = %s", name)


def update(names, **values):
    """Also one by one, see delete()."""
    for name in names:
        frappe.db.set_value(CHANGE, name, values, update_modified=False)


def lock(company):
    """Start a transaction with the lock. Returns whether the company has a connection.

    The lock comes first, because MariaDB hides what others commit after the first normal read.
    """
    frappe.db.rollback()
    return bool(frappe.db.sql(f"select name from `tab{CONNECTION}` where company = %s for update", company))


def waiting_limit():
    """How many requests may wait at the same time on this site. The others need free threads."""
    if (limit := frappe.conf.get("billcraft_waiting_requests")) is not None:
        return int(limit)
    # A worker without threads can serve nobody else meanwhile.
    return 1 if threading.current_thread() is threading.main_thread() else 2


def read(company, reader, position, wait, accepted, describe):
    """What is new after the position. `describe` has a function for each kind of request, which returns its input, or None if it is obsolete."""
    turn = frappe.generate_hash(length=20)
    if not start(company, reader, position, accepted, turn):
        found = state(company)
        return {"position": f"{found.epoch}:0", "reset": True, "bank_periods": [], "invoices": [], "requests": []}
    try:
        end = time.monotonic() + (wait if wait and may_wait(company, turn, wait) else 0)
        while True:
            # Every look is a transaction of its own. In between, nothing is open or locked.
            frappe.db.rollback()
            if batch := take(company, position, turn, accepted, describe):
                return batch
            frappe.db.rollback()
            left = end - time.monotonic()
            if left <= 0:
                return batch_of(position)
            time.sleep(min(1, left))
    finally:
        frappe.db.rollback()
        # A newer request of the same reader has another turn.
        frappe.db.sql(
            f"update `tab{CONNECTION}` set turn = null, waiting_until = 0, seen = %s where company = %s and turn = %s",
            (time.time(), company, turn),
        )
        frappe.db.commit()


def start(company, reader, position, accepted, turn):
    """Confirm the position and take the turn. Returns whether the position is known."""
    if not lock(company):
        frappe.db.rollback()
        frappe.get_doc({"doctype": CONNECTION, "company": company}).insert(ignore_permissions=True)
        frappe.db.commit()
        lock(company)
    found = state(company)
    if found.reader and found.reader != reader and time.time() - found.seen < RESERVED:
        raise Refused(409, "Another BillCraft reads the changes of this company.")
    epoch, _, number = (position or "").rpartition(":")
    number = int(number) if number.isascii() and number.isdigit() and len(number) < 10 else -1
    again = bool(found.again_at) and found.again_at <= time.time()
    known = bool(epoch) and epoch == found.epoch and found.confirmed <= number <= found.handed and not again
    values = {"reader": reader, "accepts": " ".join(accepted), "turn": turn, "waiting_until": 0, "seen": time.time()}
    if unlinked.FIND not in accepted:
        # An administrator of BillCraft does not allow it, or no longer.
        values.update(unlinked.NOTHING)
    if vendors.FIND not in accepted:
        values.update(vendors.NOTHING)
        # BillCraft reads all suppliers when the sync is turned on again.
        remove({"company": company, "vendor": ["is", "set"]})
        give_up_suppliers(company, "not_allowed")
    if unlinked.LINK not in accepted:
        give_up_links(company, "not_allowed")
    if known:
        values["confirmed"] = number
        remove([["company", "=", company], ["kind", "is", "not set"], ["position", ">", 0], ["position", "<=", number]])
        # BillCraft has not saved these, so they are sent again.
        lost = {"company": company, "position": [">", number]}
    else:
        # BillCraft reads everything after this answer, so the changes until now are no longer needed.
        values.update(epoch=frappe.generate_hash(length=12), handed=0, confirmed=0, turn=None)
        if found.reader != reader:
            # This can be another BillCraft. It sends its own open work, or cannot.
            values.update(NO_OVERVIEW)
        if not found.epoch:
            values["again_at"] = time.time() + OVERLAP
        elif again:
            values["again_at"] = 0
        remove({"company": company, "kind": ["is", "not set"]})
        lost = {"company": company, "position": [">", 0]}
    update(frappe.get_all(CHANGE, lost, pluck="name"), position=0)
    frappe.db.set_value(CONNECTION, {"company": company}, values, update_modified=False)
    frappe.db.commit()
    return known


def may_wait(company, turn, wait):
    """Reserve one of the waiting places, unless all are taken."""
    reserve = f"update `tab{CONNECTION}` set waiting_until = %s where company = %s and turn = %s"
    frappe.db.sql(reserve, (time.time() + wait + 5, company, turn))
    frappe.db.commit()
    # Counted after the own one is visible. So two at once can both give up, but never both go on.
    if frappe.db.count(CONNECTION, {"waiting_until": [">", time.time()]}) <= waiting_limit():
        return True
    frappe.db.rollback()
    frappe.db.sql(reserve, (0, company, turn))
    frappe.db.commit()
    return False


def new_rows(company, accepted):
    change = frappe.qb.DocType(CHANGE)
    wanted = change.kind.isnull() | (change.kind == "")
    if accepted:
        wanted |= change.kind.isin(accepted)
    return (
        frappe.qb.from_(change)
        .select(change.name, change.company, change.account, change.booking_date, change.invoice, change.vendor, change.kind, change.reference)
        .where((change.company == company) & (change.position == 0) & wanted)
        .orderby(change.creation, change.name)
        .limit(ROWS)
    )


def take(company, position, turn, accepted, describe):
    """The next batch, or None if there is nothing yet."""
    if state(company).turn != turn:
        # This BillCraft has asked again, so nobody waits for this answer.
        return batch_of(position)
    if not new_rows(company, accepted).limit(1).run():
        return None
    lock(company)
    found = state(company)
    if found.turn != turn:
        return batch_of(position)
    rows = new_rows(company, accepted).run(as_dict=True)
    if not rows:
        return None
    changes = [row for row in rows if not row.kind]
    rows = changes + [row for row in rows if row.kind][:REQUESTS]
    requests, obsolete = [], []
    for row in rows:
        if row.kind:
            input = describe[row.kind](row)
            if input is None:
                obsolete.append(row.name)
            else:
                requests.append({"id": row.name, "kind": row.kind, "input": input})
    delete(obsolete)
    handed = found.handed + 1
    update([row.name for row in rows if row.name not in obsolete], position=handed)
    frappe.db.set_value(CONNECTION, {"company": company}, "handed", handed, update_modified=False)
    frappe.db.commit()
    periods, invoices, _covered = client.combine(
        ((row.name, row.account, row.booking_date, row.invoice) for row in changes if not row.vendor), ROWS)
    suppliers = list(dict.fromkeys(row.vendor for row in changes if row.vendor))
    return batch_of(f"{found.epoch}:{handed}", periods, invoices, suppliers, requests)


def batch_of(position, periods=(), invoices=(), suppliers=(), requests=()):
    return {
        "position": position, "reset": False, "bank_periods": list(periods), "invoices": list(invoices), "requests": list(requests),
        # An earlier BillCraft, which does not sync vendors, does not know them.
        **({"vendors": list(suppliers)} if suppliers else {}),
    }  # fmt: skip


def finish(company, results, handlers):
    """Store the results of requests. A repeated result, or one of a request that is gone, changes nothing."""
    # First, like everywhere else, because a result can change what is stored with the connection.
    lock(company)
    for result in results:
        row = frappe.db.get_value(
            CHANGE, {"name": result["request"], "company": company, "kind": ["is", "set"]}, ["name", "kind", "reference"],
            as_dict=True, for_update=True,
        )  # fmt: skip
        if row:
            handlers[row.kind](row.reference, result)
            delete([row.name])


def tidy():
    """Stop storing changes for a BillCraft that stays away. If it returns, it reads everything again."""
    for company in frappe.get_all(CONNECTION, {"epoch": ["is", "set"]}, pluck="company"):
        lock(company)
        found = state(company)
        changes = {"company": company, "kind": ["is", "not set"]}
        if time.time() - found.seen > MAX_AGE or frappe.db.count(CHANGE, changes) > MAX_ROWS:
            if frappe.db.exists("BillCraft Routing", {"company": company, "notify": 1}):
                # The others are still sent as notifications.
                changes["attempts"] = [">=", ATTEMPTS]
            remove(changes)
            give_up_links(company, "unavailable")
            give_up_suppliers(company, "unavailable")
            frappe.db.set_value(
                CONNECTION, {"company": company}, {"epoch": None, **NO_OVERVIEW}, update_modified=False)
        frappe.db.commit()
