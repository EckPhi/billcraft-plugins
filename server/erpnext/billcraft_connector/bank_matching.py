"""Bank bookings on the BillCraft page. A person confirms each match, and ERPNext books it with this person's rights."""

import json
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_days, escape_html, getdate, nowdate

from billcraft_connector import page, suggestions
from billcraft_connector.bank import ACCOUNT, BOOKING, INVOICE, PAYMENT, amount
from billcraft_connector.purchase_invoices import kept

# How many bookings the page gets at first, and at most.
BOOKINGS, MAX_BOOKINGS = 50, 500
MAX_INVOICES = 2000
RECENT = 10
# A payment and its booking are rarely further apart.
PAYMENT_DAYS = 45
BOOKING_FIELDS = (
    "name", "company", "docstatus", "date", "bank_account", "currency", "deposit", "withdrawal", "unallocated_amount", "description",
    "reference_number", "party_type", "party", "bank_party_name", "bank_party_iban",
)  # fmt: skip
INVOICE_FIELDS = (
    "name", "company", "docstatus", "is_return", "supplier", "supplier_name", "bill_no", "bill_date", "posting_date", "due_date",
    "currency", "party_account_currency", "credit_to", "outstanding_amount", "on_hold", "release_date", "billcraft_reviewed",
)  # fmt: skip
LINK = "Bank Transaction Payments"


def money(value, currency):
    return {"amount": str(value), "currency": currency}


def text_date(value):
    return str(value) if value else None


def may_match():
    return all(frappe.has_permission(doctype, right) for doctype, right in (
        (BOOKING, "write"), (PAYMENT, "create"), (PAYMENT, "write"), (PAYMENT, "submit")))  # fmt: skip


def may_undo():
    return bool(frappe.has_permission(BOOKING, "write") and frappe.has_permission(PAYMENT, "cancel"))


@frappe.whitelist()
def state(company, limit=BOOKINGS):
    """The open outgoing bookings of a company with the invoices they may pay, and the last matches of this page."""
    page.check(company)
    if not frappe.has_permission(BOOKING, "read"):
        return {"state": "hidden"}
    limit = max(1, min(int(limit), MAX_BOOKINGS))
    bookings = frappe.get_list(
        BOOKING, [["company", "=", company], ["docstatus", "=", 1], ["withdrawal", ">", 0], ["deposit", "=", 0],
                  ["unallocated_amount", ">", 0], ["bank_account", "is", "set"]],
        BOOKING_FIELDS, order_by="date desc, name desc", limit_page_length=limit + 1,
    )  # fmt: skip
    invoices = frappe.get_list(
        INVOICE, {"company": company, "docstatus": 1, "is_return": 0, "outstanding_amount": [">", 0]}, INVOICE_FIELDS,
        order_by="due_date desc, name desc", limit_page_length=MAX_INVOICES + 1,
    ) if bookings else []  # fmt: skip
    ibans = supplier_ibans({invoice.supplier for invoice in invoices})
    known = {invoice.name: describe_invoice(invoice, ibans) for invoice in invoices[:MAX_INVOICES]}
    prepared = suggestions.Invoices(known.values())
    waiting = open_payments(company, bookings[:limit])
    return {
        "state": "on", "allowed": may_match(), "undo": may_undo(),
        "bookings": [describe_booking(booking, prepared, known, waiting) for booking in bookings[:limit]],
        "more": len(bookings) > limit and limit < MAX_BOOKINGS, "incomplete": len(invoices) > MAX_INVOICES,
        "matched": matched(company),
    }  # fmt: skip


def supplier_ibans(suppliers):
    found = {}
    if suppliers and frappe.has_permission(ACCOUNT, "read"):
        for row in frappe.get_list(
            ACCOUNT, {"party_type": "Supplier", "party": ["in", list(suppliers)], "disabled": 0}, ["party", "iban"],
            limit_page_length=0,
        ):  # fmt: skip
            found.setdefault(row.party, []).append(row.iban)
    return found


def open_payments(company, bookings):
    """Payments that somebody already entered, but that have no bank booking yet, by the ledger account and the amount."""
    if not bookings or not frappe.has_permission(PAYMENT, "read"):
        return {}
    accounts = dict(frappe.get_all(ACCOUNT, {"name": ["in", list({booking.bank_account for booking in bookings})]},
                                   ["account", "name"], as_list=True))  # fmt: skip
    dates = [booking.date for booking in bookings]
    found = {}
    for payment in frappe.get_list(
        PAYMENT, [["company", "=", company], ["docstatus", "=", 1], ["payment_type", "=", "Pay"], ["clearance_date", "is", "not set"],
                  ["paid_from", "in", list(accounts)],
                  ["posting_date", "between", [add_days(min(dates), -PAYMENT_DAYS), add_days(max(dates), PAYMENT_DAYS)]]],
        ["name", "paid_from", "paid_amount", "posting_date"], order_by="posting_date, name", limit_page_length=MAX_INVOICES,
    ):  # fmt: skip
        found.setdefault((accounts[payment.paid_from], amount(payment.paid_amount)), []).append(payment)
    return found


def on_hold(invoice):
    return bool(invoice.on_hold and (not invoice.release_date or getdate(invoice.release_date) > getdate(nowdate())))


def describe_invoice(invoice, ibans):
    """What a suggestion needs, and what the page shows of it."""
    payment = kept(invoice).get("payment") or {}
    return {
        "id": invoice.name, "vendor": invoice.supplier, "vendor_name": invoice.supplier_name or invoice.supplier,
        "numbers": [invoice.bill_no, invoice.name], "references": [payment.get("reference")],
        "ibans": [*ibans.get(invoice.supplier, []), payment.get("iban")],
        # With another currency in the payable account, BillCraft could not tell what the payment covers.
        "currency": invoice.currency if invoice.currency == invoice.party_account_currency else None,
        "shown_currency": invoice.party_account_currency, "open": amount(invoice.outstanding_amount),
        "held": on_hold(invoice), "due": text_date(invoice.due_date), "number": invoice.bill_no or invoice.name,
        "date": text_date(invoice.bill_date or invoice.posting_date),
    }  # fmt: skip


def describe_booking(booking, prepared, known, waiting):
    found = prepared.suggest({
        "date": text_date(booking.date),
        "text": " ".join(filter(None, (booking.description, booking.reference_number))),
        "vendor": booking.party if booking.party_type == "Supplier" else None,
        "counterparty": booking.bank_party_name, "iban": booking.bank_party_iban, "currency": booking.currency,
        "open": amount(booking.unallocated_amount),
    })  # fmt: skip
    for row in found["candidates"]:
        invoice = known[row["id"]]
        row.update(vendor=invoice["vendor_name"], number=invoice["number"], date=invoice["date"], due=invoice["due"],
                   open=money(invoice["open"], invoice["shown_currency"]))  # fmt: skip
    payments = [payment.name for payment in waiting.get((booking.bank_account, amount(booking.unallocated_amount)), [])
                if abs((payment.posting_date - booking.date).days) <= PAYMENT_DAYS]  # fmt: skip
    if payments:
        # The booking probably belongs to it, and another payment would count the money twice.
        found["chosen"] = []
    return {
        **found, "payments": payments[:3], "id": booking.name, "date": text_date(booking.date), "account": booking.bank_account,
        "title": booking.bank_party_name or booking.party, "text": booking.description or booking.reference_number,
        "amount": money(amount(booking.withdrawal), booking.currency),
        "open": money(amount(booking.unallocated_amount), booking.currency),
    }  # fmt: skip


def plan(company, booking, invoices):
    """What a match would book. Raises an error with a text for people if it is not possible."""
    names = sorted({str(name) for name in (json.loads(invoices) if isinstance(invoices, str) else invoices)})
    found = frappe.db.get_value(BOOKING, str(booking), BOOKING_FIELDS, as_dict=True)
    if not found or found.company != company or not found.bank_account:
        frappe.throw(_("The bank booking is no longer there."))
    frappe.get_doc(BOOKING, found.name).check_permission("read")
    left = amount(found.unallocated_amount)
    if found.docstatus != 1 or not amount(found.withdrawal) or amount(found.deposit) or left <= 0:
        frappe.throw(_("The bank booking is already matched."))
    if not names or len(names) > suggestions.MAX_CANDIDATES:
        frappe.throw(_("Choose the invoices that the booking pays."))
    rows = []
    for name in names:
        invoice = frappe.db.get_value(INVOICE, name, INVOICE_FIELDS, as_dict=True)
        if not invoice or invoice.company != company or invoice.is_return:
            frappe.throw(_("The invoice is no longer there."))
        frappe.get_doc(INVOICE, name).check_permission("read")
        if invoice.docstatus != 1 or amount(invoice.outstanding_amount) <= 0:
            frappe.throw(_("Invoice {0} is no longer open.").format(escape_html(invoice.bill_no or name)))
        if on_hold(invoice):
            frappe.throw(_("Invoice {0} is on hold.").format(escape_html(invoice.bill_no or name)))
        rows.append((invoice, describe_invoice(invoice, {})))
    if any(row["currency"] != found.currency for _invoice, row in rows):
        frappe.throw(_("The booking and the invoice have different currencies. Match them in ERPNext."))
    if len({(invoice.supplier, invoice.credit_to) for invoice, _row in rows}) > 1:
        frappe.throw(_("One booking can only pay invoices of the same supplier and payable account."))
    shares = suggestions.distribute(left, [row for _invoice, row in rows])
    if not shares:
        frappe.throw(_("The booking is too small to pay all of these invoices."))
    known = {row["id"]: row for _invoice, row in rows}
    paid = sum(share for _name, share in shares)
    shown = {
        "booking": found.name, "date": text_date(found.date), "vendor": rows[0][1]["vendor_name"],
        "paid": money(paid, found.currency), "rest": money(left - paid, found.currency),
        "invoices": [{"id": name, "number": known[name]["number"], "paid": money(share, found.currency),
                      "left": money(known[name]["open"] - share, found.currency)} for name, share in shares],
    }  # fmt: skip
    return {**shown, "token": suggestions.token(shown)}, found, shares


@frappe.whitelist()
def prepare(company, booking, invoices):
    """What the person confirms."""
    page.check(company)
    return plan(company, booking, invoices)[0]


def start(*rows):
    """Start a transaction with locks on these records, so that two people cannot book the same money.

    The locks come first, because MariaDB hides what others commit after the first normal read.
    """
    frappe.db.rollback()
    for doctype, names in rows:
        for name in sorted(names):
            frappe.db.sql(f"select name from `tab{doctype}` where name = %s for update", name)


def exclusively(action):
    """Nothing of a failed match may stay, and also not if somebody else changes the same records."""
    try:
        return action()
    except (frappe.QueryDeadlockError, frappe.QueryTimeoutError, frappe.TimestampMismatchError):
        frappe.db.rollback()
        frappe.clear_messages()
        frappe.throw(_("Somebody else is changing the same booking or invoice. Try again."))
    except Exception:
        frappe.db.rollback()
        raise


@frappe.whitelist(methods=["POST"])
def match(company, booking, invoices, token):
    """Create one payment entry for the booking and match it. Both happen, or nothing."""
    page.check(company)
    if not may_match():
        frappe.throw(_("You need the rights to submit payment entries and to change bank transactions."), frappe.PermissionError)

    def book():
        names = json.loads(invoices) if isinstance(invoices, str) else invoices
        start((BOOKING, [str(booking)]), (INVOICE, {str(name) for name in names}))
        shown, found, shares = plan(company, booking, names)
        if shown["token"] != token:
            frappe.throw(_("The booking or an invoice has changed. Check the amounts again."))
        payment = payment_for(found, shares)
        payment.insert()
        payment.submit()
        reconcile(found.name, payment.name, amount(shown["paid"]["amount"]))
        return {"payment": payment.name}

    return exclusively(book)


def payment_for(booking, shares):
    first = frappe.get_doc(INVOICE, shares[0][0])
    total = float(sum(share for _name, share in shares))
    payment = frappe.new_doc(PAYMENT)
    payment.update({
        "payment_type": "Pay", "company": booking.company, "posting_date": booking.date, "party_type": "Supplier",
        "party": first.supplier, "bank_account": booking.bank_account,
        "paid_from": frappe.db.get_value(ACCOUNT, booking.bank_account, "account"), "paid_to": first.credit_to,
        "paid_from_account_currency": booking.currency, "paid_to_account_currency": booking.currency,
        "paid_amount": total, "received_amount": total, "cost_center": first.cost_center, "project": first.project,
        # ERPNext requires both for a bank account. The field has 140 characters.
        "reference_no": (booking.reference_number or booking.name)[:140], "reference_date": booking.date,
        "billcraft_booking": booking.name,
    })  # fmt: skip
    for name, share in shares:
        for row in references(frappe.get_doc(INVOICE, name), share):
            payment.append("references", row)
    return payment


def references(invoice, share):
    """One row for the invoice, or one for each payment term if ERPNext keeps them apart."""
    from erpnext.accounts.doctype.payment_entry.payment_entry import get_reference_as_per_payment_terms

    row = {"reference_doctype": INVOICE, "reference_name": invoice.name, "bill_no": invoice.bill_no, "due_date": invoice.due_date}
    if not (invoice.payment_terms_template and frappe.db.get_value(
            "Payment Terms Template", invoice.payment_terms_template, "allocate_payment_based_on_payment_terms")):  # fmt: skip
        return [{**row, "allocated_amount": float(share)}]
    found = []
    for term in get_reference_as_per_payment_terms(
        invoice.payment_schedule, INVOICE, invoice.name, invoice, invoice.grand_total, invoice.outstanding_amount,
        invoice.party_account_currency,
    ):  # fmt: skip
        part = min(share, amount(term["allocated_amount"]))
        if part > 0:
            found.append({**term, "allocated_amount": float(part)})
            share -= part
    if share:
        frappe.throw(_("The payment terms of invoice {0} do not add up. Match it in ERPNext.").format(escape_html(invoice.name)))
    return found


def reconcile(booking, payment, paid):
    from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import reconcile_vouchers

    # From version 16, ERPNext notes who made the payment, so that its own tool also cancels it when somebody undoes the match.
    noted = {"is_new_voucher": True} if frappe.get_meta(LINK).has_field("reconciliation_type") else {}
    reconcile_vouchers(booking, json.dumps([{"payment_doctype": PAYMENT, "payment_name": payment}]), **noted)
    if amount(allocated(booking, payment)) != paid:
        frappe.throw(_("ERPNext could not match the payment with the booking."))


def allocated(booking, payment):
    return frappe.db.get_value(
        LINK, {"parenttype": BOOKING, "parent": booking, "payment_document": PAYMENT, "payment_entry": payment}, "allocated_amount")


def matched(company):
    """The last matches that somebody made on this page and that still exist."""
    if not frappe.has_permission(PAYMENT, "read"):
        return []
    payments = frappe.get_list(
        PAYMENT, {"company": company, "docstatus": 1, "billcraft_booking": ["is", "set"]},
        ["name", "billcraft_booking", "party_name", "party", "posting_date", "paid_amount", "paid_from_account_currency", "creation"],
        order_by="creation desc", limit_page_length=RECENT,
    )  # fmt: skip
    return [
        {"id": row.name, "date": text_date(row.posting_date), "title": row.party_name or row.party, "at": page.moment(row.creation),
         "amount": money(amount(row.paid_amount), row.paid_from_account_currency), "invoices": paid_numbers(row.name)}
        for row in payments if allocated(row.billcraft_booking, row.name)
    ]  # fmt: skip


def paid_numbers(payment):
    names = frappe.get_all("Payment Entry Reference", {"parenttype": PAYMENT, "parent": payment, "reference_doctype": INVOICE},
                           pluck="reference_name", order_by="idx")  # fmt: skip
    return [frappe.db.get_value(INVOICE, name, "bill_no") or name for name in dict.fromkeys(names)]


@frappe.whitelist(methods=["POST"])
def undo(company, match):
    """Cancel a payment entry of this page. ERPNext then removes it from the booking and opens the invoices again."""
    page.check(company)
    booking = frappe.db.get_value(PAYMENT, {"name": str(match), "company": company}, "billcraft_booking")
    if not booking:
        frappe.throw(_("The match is no longer there."))

    def cancel():
        start((BOOKING, [booking]), (PAYMENT, [str(match)]))
        payment = frappe.get_doc(PAYMENT, str(match))
        if payment.docstatus != 1 or not allocated(booking, payment.name):
            frappe.throw(_("The match is no longer there."))
        payment.cancel()
        if allocated(booking, payment.name):
            frappe.throw(_("ERPNext could not undo the match."))
        return {}

    return exclusively(cancel)
