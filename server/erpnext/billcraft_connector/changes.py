"""Tells BillCraft that something changed in ERPNext, so that it does not wait for its next scheduled read.

A change is stored in the same transaction as what it describes, so a rolled back change is never reported.
BillCraft either fetches it, see live.py, or a background job sends it. BillCraft then reads the data itself through the endpoints of api.py.
"""

import frappe
from frappe.utils import add_to_date, get_datetime, now, now_datetime

from billcraft_connector import bank, client, live, mapped_records
from billcraft_connector.routing import FROM_BILLCRAFT, ROUTING

CHANGE = live.CHANGE
# After this many failures, BillCraft's own scheduled read finds the change.
ATTEMPTS = live.ATTEMPTS
# The scheduler tries again every five minutes. Until then, a new change does not cause another attempt.
PAUSE = 4
ROWS = 1000


def record(company, *, booking=None, invoice=None):
    """Note a bank booking or an invoice of the company, if it reports its changes."""
    notify = frappe.db.get_value(ROUTING, {"company": company, "notify": 1})
    if not notify and not live.follows(company):
        return
    values = {"company": company, "account": None, "booking_date": None, "invoice": None}
    if booking:
        if not booking.bank_account or not booking.date:
            return
        values.update(account=mapped_records.record_id(bank.ACCOUNT, booking.bank_account), booking_date=booking.date)
    else:
        values["invoice"] = invoice
    # Always a new row. Updating a shared one would make simultaneous bookings wait for each other.
    frappe.get_doc({"doctype": CHANGE, **values}).db_insert()
    if notify:
        announce(company)


def announce(company):
    """Start one background job for each company after the transaction."""
    companies = getattr(frappe.local, "billcraft_changed", None)
    if companies is None:
        companies = frappe.local.billcraft_changed = set()
        frappe.db.after_commit.add(start)
        frappe.db.after_rollback.add(forget)
    companies.add(company)


def forget():
    frappe.local.billcraft_changed = None


def start():
    companies = frappe.local.billcraft_changed or ()
    forget()
    for company in companies:
        try:
            wake(company)
        except Exception:
            # The change in ERPNext is already saved. The scheduler sends the notification later.
            frappe.logger("billcraft").warning("Could not start the notification of BillCraft", exc_info=True)


def wake(company):
    """Start the job of the company, unless it already waits or runs. Two at once would send the same changes."""
    frappe.enqueue(deliver, queue="short", job_id=f"billcraft-changes-{company}", deduplicate=True, company=company)


def deliver_waiting():
    """The scheduler sends what is left, for example after a failure."""
    live.tidy()
    for company in set(frappe.get_all(CHANGE, {"kind": ["is", "not set"]}, pluck="company")):
        wake(company)


def deliver(company):
    while True:
        # Start a new transaction, to see the latest changes and settings.
        frappe.db.commit()
        settings = frappe.db.exists(ROUTING, {"company": company, "notify": 1})
        if live.is_active(company):
            # BillCraft fetches the changes itself.
            return
        # BillCraft can still come back for them.
        kept = live.follows(company)
        if not settings:
            if not kept:
                live.remove({"company": company, "kind": ["is", "not set"]})
                frappe.db.commit()
            return
        settings = frappe.get_doc(ROUTING, settings)
        if settings.notify_result in client.TEMPORARY and get_datetime(settings.notified_at) > add_to_date(
            now_datetime(), minutes=-PAUSE
        ):
            return
        rows = frappe.get_all(
            CHANGE, {"company": company, "kind": ["is", "not set"], "attempts": ["<", ATTEMPTS]}, ["name", "account", "booking_date", "invoice", "attempts"],
            order_by="creation, name", limit_page_length=ROWS,
        )  # fmt: skip
        if not rows:
            return
        periods, invoices, covered = client.combine(
            (row.name, row.account, row.booking_date, row.invoice) for row in rows)
        credential = settings.get_password("credential", raise_exception=False)
        # Hold no locks while waiting for BillCraft.
        frappe.db.commit()
        try:
            reason = client.notify(settings.address, credential, company, periods, invoices)
        except ValueError:
            reason = client.CREDENTIAL
        # The lock keeps the settings as they are until this result is stored.
        if frappe.db.get_value(ROUTING, settings.name, "modified", for_update=True) != settings.modified:
            # An administrator has changed the settings meanwhile. This result says nothing about the new ones.
            continue
        if reason in client.TEMPORARY:
            attempts = {row.name: row.attempts + 1 for row in rows}
            for name in covered:
                live.update([name], attempts=attempts[name])
            if not kept:
                live.remove({"company": company, "attempts": [">=", ATTEMPTS]})
        elif kept:
            # Sent, but maybe to another BillCraft than the one that reads the list.
            live.update(covered, attempts=ATTEMPTS)
        else:
            # Another attempt cannot help until an administrator changes the settings.
            live.delete(covered)
        frappe.db.set_value(
            ROUTING, settings.name, {"notify_result": reason or "", "notified_at": now()}, update_modified=False)
        frappe.db.commit()
        if reason:
            return


# Events


def invoice_changed(invoice, method=None):
    if method == "on_update" and not invoice.get_doc_before_save():
        # BillCraft cannot know a new invoice yet.
        return
    if invoice.flags.billcraft is not FROM_BILLCRAFT:
        record(invoice.company, invoice=invoice.billcraft_id)
    # ERPNext can undo the payments of a cancelled invoice. bank.py has found their bookings before.
    record_bookings(invoice.company, invoice.flags.get("billcraft_before", {}))
    if method == "on_cancel":
        for name in invoice.flags.get("billcraft_assigned", ()):
            invoice_settled(invoice.company, name)


def booking_changed(booking, method=None):
    record(booking.company, booking=booking)
    before = booking.get_doc_before_save()
    if before and before.docstatus == 1 and (before.bank_account, before.date) != (booking.bank_account, booking.date):
        # A customized site can allow another date for a submitted booking.
        record(before.company, booking=before)
    # The state of a booking that offsets another one depends on both.
    rows = [*booking.payment_entries, *(before.payment_entries if before else ())]
    record_bookings(booking.company, {row.payment_entry for row in rows if row.payment_document == bank.BOOKING})


def ledger_changed(entry, method=None):
    """Every payment, credit note and journal entry of an invoice adds to the payment ledger, also when it is undone."""
    if entry.against_voucher_type == bank.INVOICE:
        invoice_settled(entry.company, entry.against_voucher_no)
        if entry.voucher_type == bank.PAYMENT:
            record_bookings(entry.company, booked_with(entry.voucher_no))


def payment_changed(payment, method=None):
    # The match can already be gone, so also use what bank.py has found before.
    record_bookings(payment.company, {*booked_with(payment.name), *payment.flags.get("billcraft_before", {})})
    before = payment.get_doc_before_save()
    rows = [*payment.references, *(before.references if before else ())]
    for name in {row.reference_name for row in rows if row.reference_doctype == bank.INVOICE}:
        invoice_settled(payment.company, name)


def payment_unreconciled(doc, method=None):
    record_bookings(doc.company, doc.flags.get("billcraft_before", {}))
    names = {row.reference_name for row in doc.allocations if row.reference_doctype == bank.INVOICE}
    if doc.voucher_type == "Journal Entry":
        # The entry no longer assigns anything to the records that it still names.
        names.update(frappe.get_all("Journal Entry Account", {
            "parenttype": "Journal Entry", "parent": doc.voucher_no, "reference_type": bank.INVOICE,
        }, pluck="reference_name"))
    for name in names:
        invoice_settled(doc.company, name)


def invoice_settled(company, name):
    if id := frappe.db.get_value(bank.INVOICE, name, "billcraft_id"):
        record(company, invoice=id)


def booked_with(payment):
    return frappe.get_all(
        "Bank Transaction Payments",
        {"parenttype": bank.BOOKING, "payment_document": bank.PAYMENT, "payment_entry": payment}, pluck="parent",
    )  # fmt: skip


def record_bookings(company, names):
    for name in names:
        booking = frappe.db.get_value(
            bank.BOOKING, {"name": name, "docstatus": 1}, ["company", "bank_account", "date"], as_dict=True)
        if booking and booking.company == company:
            record(company, booking=booking)
