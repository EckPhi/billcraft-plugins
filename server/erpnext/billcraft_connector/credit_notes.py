"""Supplier credit notes on the BillCraft page. A person assigns them to invoices, and ERPNext books it with this person's rights."""

from collections import Counter, defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import escape_html, flt

from billcraft_connector import assignments, bank, page
from billcraft_connector.bank import BOOKING, INVOICE, LEDGER, amount
from billcraft_connector.bank_matching import exclusively, money, on_hold, start, supplier_ibans, text_date
from billcraft_connector.purchase_invoices import credited_by, kept

JOURNAL, TOOL = "Journal Entry", "Payment Reconciliation"
# ERPNext's type for the entries that assign a supplier credit note.
ASSIGNMENT = "Debit Note"
# How many credit notes the page gets at first, and at most.
NOTES, MAX_NOTES = 50, 500
MAX_INVOICES, MAX_BOOKINGS = 2000, 500
RECENT = 10
FIELDS = (
    "name", "company", "docstatus", "is_return", "supplier", "supplier_name", "bill_no", "bill_date", "posting_date", "due_date",
    "currency", "party_account_currency", "credit_to", "grand_total", "rounded_total", "outstanding_amount", "on_hold",
    "release_date", "return_against", "update_outstanding_for_self", "billcraft_reviewed", "creation",
)  # fmt: skip


def may_assign():
    # The Payment Reconciliation is only a form, and submits a journal entry.
    return all(frappe.has_permission(doctype, right) for doctype, right in (
        (TOOL, "write"), (JOURNAL, "create"), (JOURNAL, "submit")))  # fmt: skip


def may_undo():
    return bool(frappe.has_permission(JOURNAL, "cancel"))


@frappe.whitelist()
def state(company, limit=NOTES, recent=RECENT):
    """The open credit notes of a company with the invoices they may belong to, the drafts of BillCraft, and the last assignments."""
    page.check(company)
    limit, recent = (max(1, min(int(value), MAX_NOTES)) for value in (limit, recent))
    ours = {"company": company, "is_return": 1}
    posted = frappe.get_list(INVOICE, {**ours, "docstatus": 1, "outstanding_amount": ["<", 0]}, FIELDS,
                             order_by="posting_date desc, name desc", limit_page_length=limit + 1)  # fmt: skip
    drafts = frappe.get_list(INVOICE, {**ours, "docstatus": 0, "billcraft_document": ["is", "set"]}, FIELDS,
                             order_by="creation desc, name desc", limit_page_length=limit + 1)  # fmt: skip
    suppliers = {note.supplier for note in posted}
    invoices = frappe.get_list(
        INVOICE, {"company": company, "docstatus": 1, "is_return": 0, "outstanding_amount": [">", 0], "supplier": ["in", list(suppliers)]},
        FIELDS, order_by="due_date, name", limit_page_length=MAX_INVOICES + 1,
    ) if posted else []  # fmt: skip
    by_supplier = defaultdict(list)
    for invoice in invoices[:MAX_INVOICES]:
        by_supplier[invoice.supplier].append(invoice)
    notes = [describe_note(note) for note in posted[:limit]]
    returned, named = refunds(company, notes, suppliers), named_invoices(company, posted[:limit], notes)
    for row, note in zip(notes, posted):
        row.update(refunds=returned.get(note.name, []), payments=[])
        found = assignments.suggest(row, named(note, row), [describe_invoice(invoice, note) for invoice in by_supplier[note.supplier]])
        for candidate in found["candidates"]:
            candidate["open"] = money(candidate["open"], candidate.pop("currency"))
        row.update(found)
    done, more_done = assigned(company, recent)
    return {
        "state": "on", "allowed": may_assign(), "undo": may_undo(),
        "notes": [shown(row) for row in notes], "drafts": [shown(describe_note(note)) for note in drafts[:limit]],
        "more": max(len(posted), len(drafts)) > limit and limit < MAX_NOTES, "incomplete": len(invoices) > MAX_INVOICES,
        "assigned": done, "more_assigned": more_done and recent < MAX_NOTES,
    }  # fmt: skip


def shown(note):
    """Without what only this module needs."""
    hidden = ("currency", "vendor_name", "numbers", "references", "ibans", "held", "due")
    return {**{name: value for name, value in note.items() if name not in hidden}, "vendor": note["vendor_name"],
            "open": money(note["open"], note["currency"])}  # fmt: skip


def describe_note(note):
    """What a suggestion needs, and what the page shows of it. The amounts are positive."""
    reviewed = kept(note)
    draft = note.docstatus == 0
    total = -amount(note.rounded_total or note.grand_total)
    at_once = draft and note.return_against and not note.update_outstanding_for_self
    return {
        "id": note.name, "vendor": note.supplier, "vendor_name": note.supplier_name or note.supplier,
        "number": note.bill_no or note.name, "date": text_date(note.bill_date or note.posting_date),
        "credited": credited_by(note, reviewed.get("credited_invoice")),
        "currency": note.currency if draft else note.party_account_currency, "total": money(total, note.currency),
        "open": total if draft else -amount(note.outstanding_amount),
        # ERPNext takes it off the invoice as soon as somebody submits it.
        "at_once": at_once and (frappe.db.get_value(INVOICE, note.return_against, "bill_no") or note.return_against) or None,
        "numbers": [note.bill_no, note.name], "references": [(reviewed.get("payment") or {}).get("reference")], "ibans": [],
        "held": False, "due": None,
    }  # fmt: skip


def obstacle(invoice, note):
    """Why the page cannot assign the credit note to this invoice."""
    if len({row.get(name) for row in (invoice, note) for name in ("currency", "party_account_currency")}) > 1:
        # BillCraft could not tell the amount, and with another currency in the payable account, nobody knows the rate to use.
        return "currency"
    if invoice.credit_to != note.credit_to:
        return "account"
    # ERPNext leaves them out, too.
    return "held" if on_hold(invoice) else None


def describe_invoice(invoice, note):
    return {
        "id": invoice.name, "number": invoice.bill_no or invoice.name, "date": text_date(invoice.bill_date or invoice.posting_date),
        "due": text_date(invoice.due_date), "open": amount(invoice.outstanding_amount), "currency": invoice.party_account_currency,
        "obstacle": obstacle(invoice, note),
    }  # fmt: skip


def named_invoices(company, notes, rows):
    """Finds the posted invoices that a credit note names. This includes those that the person cannot see, so that no other one
    looks like the only one with this number."""
    numbers = {assignments.plain(row["credited"]) for row in rows} - {""}
    linked = {note.return_against for note in notes if note.return_against}
    if not numbers and not linked:
        return lambda note, row: []
    found = frappe.db.sql(
        f"""select name, supplier, bill_no, outstanding_amount from `tab{INVOICE}`
        where company = %(company)s and docstatus = 1 and is_return = 0 and supplier in %(suppliers)s
        and (name in %(linked)s or lower(trim(bill_no)) in %(numbers)s)""",
        {"company": company, "suppliers": tuple({note.supplier for note in notes}), "linked": tuple(linked) or ("",),
         "numbers": tuple(numbers) or ("",)}, as_dict=True,
    )  # fmt: skip

    def named(note, row):
        exact = [invoice for invoice in found if invoice.name == note.return_against]
        # MariaDB ignores more differences than the protocol, so compare again.
        number = assignments.plain(row["credited"])
        same = exact or [invoice for invoice in found if number and invoice.supplier == note.supplier
                         and assignments.plain(invoice.bill_no) == number]  # fmt: skip
        return [(invoice.name, amount(invoice.outstanding_amount)) for invoice in same]

    return named


def refunds(company, notes, suppliers):
    """The open incoming bookings that may be the refund of a credit note."""
    if not notes or not frappe.has_permission(BOOKING, "read"):
        return {}
    bookings = frappe.get_list(
        BOOKING, [["company", "=", company], ["docstatus", "=", 1], ["deposit", ">", 0], ["withdrawal", "=", 0],
                  ["unallocated_amount", ">", 0], ["bank_account", "is", "set"]],
        ["name", "date", "currency", "unallocated_amount", "description", "reference_number", "party_type", "party",
         "bank_party_name", "bank_party_iban"],
        order_by="date desc, name desc", limit_page_length=MAX_BOOKINGS,
    )  # fmt: skip
    ibans = supplier_ibans(suppliers) if bookings else {}
    found = assignments.refunds([{**note, "ibans": ibans.get(note["vendor"], [])} for note in notes], [{
        "id": booking.name, "date": text_date(booking.date),
        "text": " ".join(filter(None, (booking.description, booking.reference_number))),
        "vendor": booking.party if booking.party_type == "Supplier" else None, "counterparty": booking.bank_party_name,
        "iban": booking.bank_party_iban, "currency": booking.currency, "open": amount(booking.unallocated_amount),
    } for booking in bookings])  # fmt: skip
    return {id: [{"id": booking["id"], "date": booking["date"], "title": booking["counterparty"] or booking["vendor"] or booking["text"],
                  "open": money(booking["open"], booking["currency"])} for booking in rows[:3]] for id, rows in found.items()}  # fmt: skip


def readable(name, company, is_return):
    """The posted record as ERPNext holds it now, if the person can see it."""
    row = frappe.db.get_value(INVOICE, str(name), FIELDS, as_dict=True)
    if not row or (row.company, row.is_return) != (company, is_return):
        frappe.throw(_("The credit note is no longer there.") if is_return else _("The invoice is no longer there."))
    frappe.get_doc(INVOICE, row.name).check_permission("read")
    return row


def digits(note):
    return frappe.get_precision(INVOICE, "outstanding_amount", currency=note.party_account_currency) or 2


def plan(company, note, shares):
    """What an assignment would book. Raises an error with a text for people if it is not possible."""
    found = readable(note, company, 1)
    row = describe_note(found)
    if found.docstatus != 1 or row["open"] <= 0:
        frappe.throw(_("The credit note is no longer open."))
    try:
        amounts = assignments.shares(shares, digits(found))
    except ValueError:
        frappe.throw(_("Choose invoices, and enter an amount for each of them."))
    known = {}
    for name, share in amounts.items():
        invoice = readable(name, company, 0)
        number = escape_html(invoice.bill_no or name)
        if invoice.supplier != found.supplier:
            frappe.throw(_("Invoice {0} belongs to another supplier.").format(number))
        if invoice.docstatus != 1 or amount(invoice.outstanding_amount) <= 0:
            frappe.throw(_("Invoice {0} is no longer open.").format(number))
        reason = obstacle(invoice, found)
        if reason == "held":
            frappe.throw(_("Invoice {0} is on hold.").format(number))
        if reason:
            frappe.throw(_("Invoice {0} has another currency or payable account. Assign the credit note in ERPNext.").format(number))
        known[name] = describe_invoice(invoice, found)
        if share > known[name]["open"]:
            frappe.throw(_("Invoice {0} has a smaller open amount.").format(number))
    if sum(amounts.values()) > row["open"]:
        frappe.throw(_("The amounts are larger than the open amount of the credit note."))
    return assignments.plan(row, known, amounts), found, amounts


@frappe.whitelist()
def prepare(company, note, shares):
    """What the person confirms."""
    page.check(company)
    return plan(company, note, shares)[0]


@frappe.whitelist(methods=["POST"])
def assign(company, note, shares, token):
    """Run ERPNext's Payment Reconciliation for these amounts. It books one journal entry for each invoice, or nothing."""
    page.check(company)
    if not may_assign():
        frappe.throw(_("You need the rights to reconcile payments and to submit journal entries."), frappe.PermissionError)

    def book():
        given = frappe.parse_json(shares)
        names = {str(row.get("id")) for row in given if isinstance(row, dict)} if isinstance(given, list) else set()
        start((INVOICE, {str(note), *names}))
        shown, found, amounts = plan(company, note, given)
        if shown["token"] != token:
            frappe.throw(_("The credit note or an invoice has changed. Check the amounts again."))
        reconcile(found, amounts)
        for name, left in ((found.name, -amount(shown["rest"]["amount"])), *(
                (row["id"], amount(row["left"]["amount"])) for row in shown["invoices"])):  # fmt: skip
            if amount(frappe.db.get_value(INVOICE, name, "outstanding_amount")) != left:
                frappe.throw(_("ERPNext could not assign the credit note."))
        return {}

    return exclusively(book)


def reconcile(note, amounts):
    tool = frappe.get_doc({
        "doctype": TOOL, "company": note.company, "party_type": "Supplier", "party": note.supplier,
        "receivable_payable_account": note.credit_to, "payment_name": note.name, "payment_limit": 0, "invoice_limit": 0,
    })  # fmt: skip
    tool.get_nonreconciled_payment_entries()
    tool.get_invoice_entries(vouchers=[frappe._dict(voucher_type=INVOICE, voucher_no=name) for name in amounts])
    payments = [row.as_dict() for row in tool.payments if (row.reference_type, row.reference_name) == (INVOICE, note.name)]
    invoices = {row.invoice_number: row.as_dict() for row in tool.invoices if row.invoice_type == INVOICE}
    if len(payments) != 1 or not amounts.keys() <= invoices.keys():
        frappe.throw(_("ERPNext does not offer these records in its Payment Reconciliation. Look there for the reason."))
    # ERPNext assigns as much as an invoice has open, so tell it the part that the person wants.
    chosen = [frappe._dict(invoices[name], outstanding_amount=float(share)) for name, share in amounts.items()]
    tool.allocate_entries(frappe._dict(payments=payments, invoices=chosen))
    # ERPNext 16 subtracts without rounding, for example 100.10 - 33.40 = 66.69999999999999.
    for row in tool.allocation:
        row.amount, row.allocated_amount = (flt(value, digits(note)) for value in (row.amount, row.allocated_amount))
    if {row.invoice_number: amount(row.allocated_amount) for row in tool.allocation} != amounts:
        frappe.throw(_("ERPNext could not assign the credit note."))
    tool.reconcile()


def assigned(company, limit):
    """The last assignments, and whether there are more. Also those that somebody made in ERPNext itself."""
    found = []
    journals = frappe.get_list(
        JOURNAL, {"company": company, "docstatus": 1, "voucher_type": ASSIGNMENT}, ["name", "posting_date", "creation"],
        order_by="creation desc, name desc", limit_page_length=limit + 1,
    ) if frappe.has_permission(JOURNAL, "read") else []  # fmt: skip
    shares = journal_shares(company, [journal.name for journal in journals])
    for journal in journals:
        if share := shares.get(journal.name):
            found.append({"id": journal.name, "date": text_date(journal.posting_date), "at": journal.creation, **share})
    # ERPNext has taken these off their invoice on submission, without a journal entry.
    at_once = frappe.get_list(
        INVOICE, {"company": company, "docstatus": 1, "is_return": 1, "return_against": ["is", "set"], "update_outstanding_for_self": 0},
        FIELDS, order_by="creation desc, name desc", limit_page_length=limit + 1,
    )  # fmt: skip
    for note in at_once:
        if value := bank.assigned_amounts(note).get(note.return_against):
            found.append({"id": None, "date": text_date(note.posting_date), "at": note.creation, "note": note.name,
                          "invoice": note.return_against, "amount": money(value, note.currency)})  # fmt: skip
    found.sort(key=lambda row: row["at"], reverse=True)
    names = {name for row in found for name in (row["note"], row["invoice"])}
    known = {row.name: row for row in frappe.get_list(
        INVOICE, {"name": ["in", list(names)]}, ["name", "bill_no", "supplier", "supplier_name"], limit_page_length=0)} if names else {}  # fmt: skip
    rows = []
    for row in found:
        note, invoice = known.get(row["note"]), known.get(row["invoice"])
        if note and invoice:
            rows.append({
                "id": row["id"], "date": row["date"], "amount": row["amount"], "vendor": note.supplier_name or note.supplier,
                "note": {"id": note.name, "number": note.bill_no or note.name},
                "invoice": {"id": invoice.name, "number": invoice.bill_no or invoice.name},
            })  # fmt: skip
    return rows[:limit], len(rows) > limit or len(journals) > limit


def journal_shares(company, journals):
    """The credit note, the invoice and the amount of each entry that assigns one credit note to one invoice.

    The payment ledger tells it, because an entry can still name records after somebody has unreconciled it.
    """
    # A reversal has taken the assignment back.
    taken_back = frappe.get_all(JOURNAL, {"reversal_of": ["in", journals], "docstatus": 1}, pluck="reversal_of") if journals else []
    # The ledger only has the rows of suppliers. An entry that also books something else is no plain assignment.
    rows = Counter(frappe.get_all("Journal Entry Account", {"parenttype": JOURNAL, "parent": ["in", journals]}, pluck="parent",
                                  limit_page_length=0)) if journals else {}  # fmt: skip
    journals = [name for name in journals if name not in taken_back and rows[name] == 2]
    entries = defaultdict(list)
    for row in frappe.get_all(LEDGER, {
        "company": company, "voucher_type": JOURNAL, "voucher_no": ["in", journals], "delinked": 0,
    }, ["voucher_no", "against_voucher_type", "against_voucher_no", "account_currency", "amount_in_account_currency"],
            limit_page_length=0) if journals else ():  # fmt: skip
        entries[row.voucher_no].append(row)
    # An invoice becomes smaller, and the negative amount of a credit note as well.
    pairs = {name: sorted(rows, key=lambda row: row.amount_in_account_currency) for name, rows in entries.items()
             if len(rows) == 2 and {row.against_voucher_type for row in rows} == {INVOICE}}  # fmt: skip
    names = {row.against_voucher_no for rows in pairs.values() for row in rows}
    returns = dict(frappe.get_all(INVOICE, {"name": ["in", list(names)], "docstatus": 1}, ["name", "is_return"], as_list=True)) if names else {}
    return {
        name: {"note": note.against_voucher_no, "invoice": invoice.against_voucher_no,
               "amount": money(amount(note.amount_in_account_currency), note.account_currency)}
        for name, (invoice, note) in pairs.items()
        if (returns.get(note.against_voucher_no), returns.get(invoice.against_voucher_no)) == (1, 0)
        and amount(note.amount_in_account_currency) == -amount(invoice.amount_in_account_currency) > Decimal(0)
    }  # fmt: skip


@frappe.whitelist(methods=["POST"])
def undo(company, assignment):
    """Cancel the journal entry of an assignment. ERPNext then opens the credit note and the invoice again."""
    page.check(company)
    gone = _("The assignment is no longer there.")

    def find():
        if frappe.db.get_value(JOURNAL, str(assignment), ["company", "docstatus", "voucher_type"]) != (company, 1, ASSIGNMENT):
            return None
        return journal_shares(company, [str(assignment)]).get(str(assignment))

    def cancel():
        share = find()
        if not share:
            frappe.throw(gone)
        names = share["note"], share["invoice"]
        start((INVOICE, names), (JOURNAL, [str(assignment)]))
        # The first look was without a lock.
        if find() != share:
            frappe.throw(gone)
        for name, is_return in zip(names, (1, 0)):
            readable(name, company, is_return)
        before = [amount(frappe.db.get_value(INVOICE, name, "outstanding_amount")) for name in names]
        frappe.get_doc(JOURNAL, str(assignment)).cancel()
        after = [amount(frappe.db.get_value(INVOICE, name, "outstanding_amount")) for name in names]
        value = amount(share["amount"]["amount"])
        if after != [before[0] - value, before[1] + value]:
            frappe.throw(_("ERPNext could not undo the assignment."))
        return {}

    return exclusively(cancel)
