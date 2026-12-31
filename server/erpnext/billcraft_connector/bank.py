"""Read submitted bank records and explicit voucher allocations."""

import json
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

import frappe

from billcraft_connector import mapped_records, purchase_invoices
from billcraft_connector.errors import Refused

BOOKING = "Bank Transaction"
PAYMENT = "Payment Entry"
INVOICE = "Purchase Invoice"
ACCOUNT = "Bank Account"
LEDGER = "Payment Ledger Entry"
RETRACTION = "BillCraft Bank Retraction"
PAGE_SIZE = 50


def account_for(company, id):
    name = mapped_records.name_of(company, "bank_account", id)
    if not name:
        raise Refused(403, "The account cannot read this bank account.")
    return name


def window(args):
    try:
        start, end = (date.fromisoformat(args.get(key, "")) for key in ("from", "through"))
    except ValueError:
        raise Refused(400, "The dates are invalid.") from None
    if start > end:
        raise Refused(400, "The dates are invalid.")
    return start, end


def observed():
    return datetime.now(timezone.utc).isoformat()


def money(value, currency, scale):
    return {"amount": f"{value:.{scale}f}", "currency": currency, "scale": scale}


def amount(value):
    return Decimal(str(value or 0))


def fact(id, booking, state, source, **fields):
    value = {"id": id, "booking_date": str(booking.date), "status": state, **fields}
    provenance = {"provider_status": source, "observed_at": observed()}
    return {**value, "revision": purchase_invoices.digest(value), "provenance": provenance}


def live_booking_keys(company, account, start, end, position):
    """Fetch bounded live keys through Frappe's permission-filtered list API."""
    filters = [["company", "=", company], ["bank_account", "=", account], ["docstatus", "=", 1]]
    rows = []

    def read(extra):
        rows.extend(frappe.get_list(
            BOOKING, filters=[*filters, *extra], fields=["name", "date", "billcraft_id"],
            order_by="date asc, billcraft_id asc", limit_page_length=PAGE_SIZE + 1 - len(rows),
        ))

    if position:
        day, booking, fact = position
        read([["date", "=", day], ["billcraft_id", ">=" if fact else ">", booking]])
        if len(rows) <= PAGE_SIZE:
            read([["date", ">", day], ["date", "<=", end]])
    else:
        read([["date", "between", [start, end]]])
    return {(str(row.date), row.billcraft_id): row.name for row in rows}


def saved_booking_keys(company, account, kind, start, end, position):
    filters = ["company = %s", "account = %s", "kind = %s", "booking_date between %s and %s"]
    values = [company, account, kind, start, end]
    if position:
        day, booking, fact = position
        comparator = ">=" if fact else ">"
        filters.append(f"(booking_date > %s or (booking_date = %s and booking_id {comparator} %s))")
        values.extend([day, day, booking])
    rows = frappe.db.sql(
        f"""select distinct booking_date, booking_id from `tabBillCraft Bank Retraction`
            where {' and '.join(filters)} order by booking_date, booking_id limit %s""",
        [*values, PAGE_SIZE + 1],
    )
    return {(str(day), booking) for day, booking in rows}


def bank_id(doctype, name):
    id = frappe.db.get_value(doctype, name, "billcraft_id")
    if not id:
        raise Refused(503, "Bank identifiers are missing. Run the BillCraft app migration.")
    return id


def reciprocal_offsets(booking, net):
    """Find explicit full offsets on the same account with the opposite bank amount."""
    for link in booking.payment_entries:
        if link.payment_document != BOOKING or amount(link.allocated_amount) != abs(net):
            continue
        counter = frappe.db.get_value(BOOKING, {
            "name": link.payment_entry, "company": booking.company, "bank_account": booking.bank_account,
            "currency": booking.currency, "docstatus": 1,
        }, ["name", "date", "deposit", "withdrawal"], as_dict=True)
        if counter and amount(counter.deposit) - amount(counter.withdrawal) == -net:
            if frappe.db.exists("Bank Transaction Payments", {
                "parenttype": BOOKING, "parent": counter.name, "payment_document": BOOKING,
                "payment_entry": booking.name, "allocated_amount": abs(net),
            }):
                yield counter


def booking_fact(booking):
    bank_amount = amount(booking.deposit) - amount(booking.withdrawal)
    if not bank_amount or not booking.currency:
        return None
    id = booking.get("billcraft_id") or bank_id(BOOKING, booking.name)
    state, source, reverses = "confirmed", "submitted_bank_transaction", None
    offsets = list(reciprocal_offsets(booking, bank_amount))
    earlier = [other for other in offsets if str(other.date) < str(booking.date)]
    if len(offsets) == 1 and earlier:
        state, source = "reversed", "reciprocal_bank_offset"
        reverses = bank_id(BOOKING, earlier[0].name)
    elif offsets and (len(offsets) > 1 or str(offsets[0].date) == str(booking.date)):
        # Reciprocal links prove the offset. They do not prove which same-day row came first.
        state, source = "reversed", "reciprocal_bank_offset_direction_unknown"
    return fact(
        id, booking, state, source,
        reverses=reverses,
        amount=money(bank_amount, booking.currency, booking.precision("withdrawal")),
        description=booking.description or None,
        counterparty=booking.get("bank_party_name") or None,
        counterparty_iban=booking.get("bank_party_iban") or None,
    )


def cash_deductions(rows, cross_currency):
    """Exchange differences reconcile company-currency values without changing the cash amounts."""
    amounts = [amount(row.amount) for row in rows if not (cross_currency and row.is_exchange_gain_loss)]
    return [value for value in amounts if value]


def cash_pair(shares, deductions, allocated, total, unallocated, currency):
    """What the bank paid for the only invoice of a payment with a discount, write-off or fee."""
    if len(shares) != 1 or min(deductions) < 0 < max(deductions):
        return []
    # A discount settles more than the bank paid, and a fee less.
    [(invoice, referenced)] = shares.items()
    if unallocated and referenced + unallocated > total:
        # The unallocated amount could have used some of the cash or the discount.
        return []
    cash = min(total, referenced)
    if allocated != total and cash != total:
        return []
    return [(invoice, min(allocated, cash), min(allocated, cash), currency)]


def referenced_amounts(payment_type, references):
    """What a payment settles of each invoice that it pays or credit note that it refunds, and what it offsets.

    ERPNext has a negative amount for a credit note. A payment to the supplier can take credit notes off its
    invoices. These are the offsets.
    """
    amounts = defaultdict(Decimal)
    for row in references:
        amounts[row.reference_name] += amount(row.allocated_amount)
    positive = {name: value for name, value in amounts.items() if value > 0}
    negative = {name: -value for name, value in amounts.items() if value < 0}
    return (negative, positive) if payment_type == "Receive" and negative else (positive, negative)


def are_credit_notes(names):
    """ERPNext can also have a negative amount for an invoice that somebody overpaid."""
    return all(frappe.db.get_value(INVOICE, name, "is_return") for name in names)


def payment_pairs(booking, link, payment, signed_bank_amount):
    """Derive pairs whose two amounts are determined by the recorded voucher.

    Each has the name of an invoice or credit note, the bank amount, and the amount in the payable currency.
    """
    if payment.docstatus != 1 or payment.company != booking.company:
        return []
    bank_ledger = frappe.db.get_value(ACCOUNT, booking.bank_account, "account")
    paying = payment.payment_type == "Pay" and payment.paid_from == bank_ledger and signed_bank_amount < 0
    receiving = payment.payment_type == "Receive" and payment.paid_to == bank_ledger and signed_bank_amount > 0
    if not (paying or receiving):
        return []
    bank_currency = payment.paid_from_account_currency if paying else payment.paid_to_account_currency
    party_currency = payment.paid_to_account_currency if paying else payment.paid_from_account_currency
    if bank_currency != booking.currency:
        return []
    total = amount(payment.paid_amount if paying else payment.received_amount)
    allocated = amount(link.allocated_amount)
    if not 0 < allocated <= total:
        return []
    references = [row for row in payment.references if amount(row.allocated_amount)]
    if any(row.reference_doctype != INVOICE for row in references) or not are_credit_notes(
            {row.reference_name for row in references if amount(row.allocated_amount) < 0}):
        return []
    shares, offsets = referenced_amounts(payment.payment_type, references)
    if not shares:
        return []
    if offsets:
        # Only one invoice or credit note certainly has all the money that the offsets leave.
        if len(shares) != 1 or cash_deductions(payment.deductions, bank_currency != party_currency):
            return []
        [(name, value)] = shares.items()
        shares = {name: value - sum(offsets.values())}
        if shares[name] <= 0:
            return []
    if deductions := cash_deductions(payment.deductions, bank_currency != party_currency):
        if bank_currency != party_currency:
            return []
        return cash_pair(shares, deductions, allocated, total, amount(payment.unallocated_amount), party_currency)
    party_amount = amount(payment.received_amount if paying else payment.paid_amount)
    referenced = sum(shares.values())
    split = [(name, value, value, party_currency) for name, value in shares.items()]
    if referenced != party_amount:
        # A fully booked same-currency payment can include an unapplied remainder.
        if booking.currency != party_currency or allocated != total or total != party_amount or referenced > total:
            return []
        return split
    if len(shares) == 1 and allocated == total:
        return [(*shares, allocated, party_amount, party_currency)]
    if booking.currency != party_currency or total != party_amount:
        return []
    if len(shares) == 1:
        return [(*shares, allocated, allocated, party_currency)]
    return split if allocated == total else []


def allocation_facts(booking, *, check_access=False, credit_notes=True):
    if booking.docstatus != 1 or not (posted := booking_fact(booking)):
        return {}
    signed = Decimal(posted["amount"]["amount"])
    side = -1 if signed < 0 else 1
    totals = defaultdict(lambda: [Decimal(0), Decimal(0)])
    invoices = {}
    for link in booking.payment_entries:
        if link.payment_document != PAYMENT or not link.payment_entry:
            continue
        if not frappe.db.exists(PAYMENT, link.payment_entry):
            continue
        payment = frappe.get_doc(PAYMENT, link.payment_entry)
        if payment.company != booking.company:
            continue
        if check_access:
            payment.check_permission("read")
        for name, bank_amount, invoice_amount, currency in payment_pairs(booking, link, payment, signed):
            if not frappe.db.exists(INVOICE, name):
                continue
            invoice = frappe.get_doc(INVOICE, name)
            if invoice.company != booking.company or invoice.docstatus != 1 or invoice.currency != currency:
                continue
            if check_access:
                invoice.check_permission("read")
            id = mapped_records.record_id(INVOICE, invoice.name)
            invoices[id] = invoice
            totals[id][0] += bank_amount * side
            totals[id][1] += invoice_amount * side
    result = {}
    if sum(abs(bank_amount) for bank_amount, _ in totals.values()) > abs(signed):
        return result
    for invoice, (bank_amount, invoice_amount) in totals.items():
        if invoices[invoice].is_return and not credit_notes:
            continue
        id = purchase_invoices.digest([posted["id"], invoice])
        result[id] = fact(
            id, booking, "confirmed", "bank_transaction_payment_entry_reference", transaction=posted["id"],
            invoice=invoice, bank_amount=money(bank_amount, booking.currency, posted["amount"]["scale"]),
            invoice_amount=purchase_invoices.money(invoices[invoice], invoice_amount),
            # Invoices keep the revision that they had before the connector reported refunds.
            **({"kind": purchase_invoices.CREDIT_NOTE} if invoices[invoice].is_return else {}),
        )
    return result


def read_position(cursor, start, end, allocations):
    if not cursor:
        return None
    try:
        day, booking, fact = cursor.split(",")
        if not start <= date.fromisoformat(day) <= end or booking != str(UUID(booking)):
            raise ValueError
        if fact and (not allocations or len(fact) != 64 or any(c not in "0123456789abcdef" for c in fact)):
            raise ValueError
    except ValueError:
        raise Refused(400, "The cursor is invalid.") from None
    return day, booking, fact


def saved_facts(company, account, kind, day, booking, after, room, credit_notes):
    items = {}
    filters = {"company": company, "account": account, "kind": kind, "booking_date": day, "booking_id": booking}
    if after:
        filters["name"] = [">", f"{kind}-{after}"]
    if kind == "allocation" and not credit_notes:
        filters["payload"] = ["not like", f'%"kind": "{purchase_invoices.CREDIT_NOTE}"%']
    for payload in frappe.get_all(RETRACTION, filters=filters, order_by="name",
                                  pluck="payload", limit_page_length=room + 1):
        item = json.loads(payload)
        if kind == "allocation":
            invoice = frappe.db.get_value(INVOICE, {"billcraft_id": item["invoice"], "company": company})
            if invoice:
                frappe.get_doc(INVOICE, invoice).check_permission("read")
        items[item["id"]] = item
    return items


def page(company, account, start, end, cursor, *, allocations, credit_notes=False):
    """One page of the evidence. Only an adapter that asks for credit notes knows their refunds."""
    frappe.has_permission(BOOKING, "read", throw=True)
    if allocations:
        frappe.has_permission(PAYMENT, "read", throw=True)
        frappe.has_permission(INVOICE, "read", throw=True)
    position = read_position(cursor, start, end, allocations)
    kind = "allocation" if allocations else "bank_transaction"
    account_id = bank_id(ACCOUNT, account)
    live = live_booking_keys(company, account, start, end, position)
    saved = saved_booking_keys(company, account_id, kind, start, end, position)
    keys = sorted(live.keys() | saved)
    result = []
    next_cursor = None
    for index, key in enumerate(keys[:PAGE_SIZE]):
        day, id = key
        after = position[2] if position and key == position[:2] else ""
        room = PAGE_SIZE - len(result)
        items = saved_facts(company, account_id, kind, day, id, after, room, credit_notes) if key in saved else {}
        if key in live:
            booking = frappe.get_doc(BOOKING, live[key])
            booking.check_permission("read")
            if allocations:
                items.update(allocation_facts(booking, check_access=True, credit_notes=credit_notes))
            elif item := booking_fact(booking):
                items[item["id"]] = item
        ids = sorted(fact for fact in items if fact > after)
        result.extend(items[fact] for fact in ids[:room])
        if len(ids) > room:
            next_cursor = f"{day},{id},{ids[room - 1]}"
            break
        if len(result) == PAGE_SIZE or index + 1 == PAGE_SIZE:
            if index + 1 < len(keys):
                next_cursor = f"{day},{id},"
            break
    return {"items": result, "next_cursor": next_cursor}


def remember_removed(booking, before, after, kind):
    account = bank_id(ACCOUNT, booking.bank_account)
    for id in before.keys() - after.keys():
        item = before[id]
        stamp = observed()
        item.update(status="retracted", reverses=None, revision=purchase_invoices.digest([item["revision"], stamp]),
                    provenance={"provider_status": "erpnext_removed", "observed_at": stamp})
        name = f"{kind}-{id}"
        frappe.db.sql(
            """insert into `tabBillCraft Bank Retraction`
               (name, company, account, kind, booking_date, booking_id, payload, creation, modified, owner, modified_by)
               values (%s, %s, %s, %s, %s, %s, %s, now(), now(), %s, %s)
               on duplicate key update
                   booking_date = values(booking_date), booking_id = values(booking_id), payload = values(payload),
                   modified = values(modified), modified_by = values(modified_by)""",
            (name, booking.company, account, kind, item["booking_date"], item.get("transaction", id), json.dumps(item),
             frappe.session.user, frappe.session.user),
        )


def before_booking_change(booking, _method):
    if previous := booking.get_doc_before_save():
        booking.flags.billcraft_bank_before = allocation_facts(previous)
        booking.flags.billcraft_booking_before = booking_fact(previous) if previous.docstatus == 1 else None


def after_booking_change(booking, _method):
    before = booking.flags.get("billcraft_bank_before", {})
    remember_removed(booking, before, allocation_facts(booking), "allocation")
    if (previous := booking.flags.get("billcraft_booking_before")) and booking.docstatus != 1:
        remember_removed(booking, {previous["id"]: previous}, {}, "bank_transaction")


def capture_payment_allocations(doc, payments):
    if not payments:
        return
    links = frappe.get_all("Bank Transaction Payments", filters={
        "payment_document": PAYMENT, "payment_entry": ["in", payments], "parenttype": BOOKING,
    }, pluck="parent")
    if links:
        names = frappe.get_all(BOOKING, filters={
            "company": doc.company, "name": ["in", list(set(links))], "docstatus": 1,
        }, pluck="name")
        doc.flags.billcraft_before = {
            name: allocation_facts(frappe.get_doc(BOOKING, name)) for name in names
        }


def before_payment_change(payment, _method):
    capture_payment_allocations(payment, [payment.name])


def before_payment_unreconcile(doc, _method):
    if doc.voucher_type == PAYMENT:
        capture_payment_allocations(doc, [doc.voucher_no])


def before_invoice_cancel(invoice, _method):
    # ERPNext can undo the assignments of the invoice, too. An entry can have several invoices.
    journals = frappe.get_all("Journal Entry Account", {
        "parenttype": "Journal Entry", "reference_type": INVOICE, "reference_name": invoice.name, "docstatus": 1,
    }, pluck="parent")
    invoice.flags.billcraft_assigned = {*assigned_amounts(invoice), *journal_invoices(journals)} - {invoice.name}
    if frappe.db.get_single_value("Accounts Settings", "unlink_payment_on_cancellation_of_invoice"):
        payments = frappe.get_all("Payment Entry Reference", filters={
            "parenttype": PAYMENT, "reference_doctype": INVOICE, "reference_name": invoice.name,
            "allocated_amount": ["!=", 0],
        }, pluck="parent")
        capture_payment_allocations(invoice, list(set(payments)))


def after_payment_change(payment, _method):
    for name, before in payment.flags.get("billcraft_before", {}).items():
        booking = frappe.get_doc(BOOKING, name)
        remember_removed(booking, before, allocation_facts(booking), "allocation")


def assigns_credit_note(journal, invoice):
    """Whether ERPNext's Payment Reconciliation wrote this entry to assign a posted credit note to an invoice.

    The given record can be either of the two.
    """
    if not frappe.db.exists("Journal Entry", {
        "name": journal, "company": invoice.company, "docstatus": 1, "voucher_type": "Debit Note",
    }):
        return False
    rows = frappe.get_all("Journal Entry Account", {"parent": journal, "parenttype": "Journal Entry"},
                          ["reference_type", "reference_name"])
    others = [row for row in rows if (row.reference_type, row.reference_name) != (INVOICE, invoice.name)]
    return bool(others) and all(
        row.reference_type == INVOICE and frappe.db.get_value(
            INVOICE, {"name": row.reference_name, "company": invoice.company, "docstatus": 1}, "is_return",
        ) == int(not invoice.is_return)
        for row in others
    )


def offset_in(payment, invoice):
    """How much of the invoice or credit note this payment takes off others, or None if that is not certain."""
    references = frappe.get_all("Payment Entry Reference", filters={
        "parent": payment, "parenttype": PAYMENT, "allocated_amount": ["!=", 0],
    }, fields=["reference_doctype", "reference_name", "allocated_amount"])
    shares, offsets = referenced_amounts(frappe.db.get_value(PAYMENT, payment, "payment_type"), references)
    if not offsets:
        return Decimal(0)
    if any(row.reference_doctype != INVOICE for row in references) or not are_credit_notes(
            {row.reference_name for row in references if amount(row.allocated_amount) < 0}):
        return None
    if sum(shares.values()) < sum(offsets.values()):
        # ERPNext keeps a credit note in the payment if somebody takes only the invoice out.
        return None
    if invoice.name in offsets:
        return offsets[invoice.name]
    return sum(offsets.values()) if list(shares) == [invoice.name] else None


def credited_at_once(note):
    """What ERPNext takes off the invoice on posting, if the credit note has no open amount of its own."""
    return -sum(amount(value) for value in frappe.get_list("Payment Ledger Entry", filters={
        "company": note.company, "account": note.credit_to, "voucher_type": INVOICE, "voucher_no": note.name,
        "against_voucher_type": INVOICE, "against_voucher_no": ["!=", note.name], "delinked": 0,
    }, pluck="amount_in_account_currency", limit_page_length=0))


def settlement(invoice):
    """Use the accounting ledger for confirmed credits and the invoice's own open balance."""
    if invoice.docstatus != 1 or invoice.party_account_currency != invoice.currency:
        # ERPNext stores outstanding_amount in the party account's currency.
        return None
    if not frappe.has_permission("Payment Ledger Entry", "read"):
        return None
    rows = frappe.get_list("Payment Ledger Entry", filters={
        "company": invoice.company, "account": invoice.credit_to, "against_voucher_type": INVOICE,
        "against_voucher_no": invoice.name, "delinked": 0,
    }, fields=["voucher_type", "voucher_no", "account_currency", "amount_in_account_currency"],
        limit_page_length=0)
    # A credit reduces what is owed, or what the supplier still has to pay back. A reversal of its assignment
    # has the opposite sign.
    side = -1 if invoice.is_return else 1
    credited = credited_at_once(invoice) if invoice.is_return else Decimal(0)
    payments = set()
    for row in rows:
        if row.voucher_type == INVOICE and row.voucher_no == invoice.name:
            continue
        if row.voucher_type == PAYMENT:
            deductions = frappe.get_all("Payment Entry Deduction", filters={
                "parent": row.voucher_no, "parenttype": PAYMENT, "amount": ["!=", 0],
            }, fields=["amount", "is_exchange_gain_loss"])
            if deductions:
                currencies = frappe.db.get_value(
                    PAYMENT, {"name": row.voucher_no, "company": invoice.company},
                    ["paid_from_account_currency", "paid_to_account_currency"],
                )
                if not currencies or cash_deductions(deductions, currencies[0] != currencies[1]):
                    return None
            if row.voucher_no not in payments:
                payments.add(row.voucher_no)
                offset = offset_in(row.voucher_no, invoice)
                if offset is None:
                    return None
                credited += offset
            continue
        if (row.voucher_type == "Journal Entry" and row.account_currency == invoice.currency
                and amount(row.amount_in_account_currency) == 0
                and frappe.db.exists("Journal Entry", {
                    "name": row.voucher_no, "company": invoice.company, "docstatus": 1,
                    "voucher_type": "Exchange Gain Or Loss",
                })):
            continue
        if (row.voucher_type == "Journal Entry" and row.account_currency == invoice.currency
                and assigns_credit_note(row.voucher_no, invoice)):
            credited -= side * amount(row.amount_in_account_currency)
            continue
        if row.voucher_type != INVOICE or invoice.is_return or row.account_currency != invoice.currency:
            return None
        if not frappe.db.get_value(INVOICE, {"name": row.voucher_no, "company": invoice.company}, "is_return"):
            return None
        credited -= side * amount(row.amount_in_account_currency)
    open_amount = side * amount(invoice.outstanding_amount)
    if credited < 0 or (invoice.is_return and open_amount < 0):
        return None
    return {"open": purchase_invoices.money(invoice, open_amount),
            "credited": purchase_invoices.money(invoice, credited)}


def journal_invoices(journals):
    return frappe.get_all("Journal Entry Account", {
        "parenttype": "Journal Entry", "parent": ["in", journals], "reference_type": INVOICE,
    }, pluck="reference_name") if journals else []


def assigned_amounts(invoice, read=frappe.get_all):
    """What the ledger has assigned to this invoice or credit note, by the name of each other side."""

    def ledger(**filters):
        return read(LEDGER, filters={"company": invoice.company, "delinked": 0, **filters}, fields=[
            "voucher_type", "voucher_no", "against_voucher_type", "against_voucher_no", "account_currency",
            "amount_in_account_currency",
        ], limit_page_length=0)

    amounts = defaultdict(Decimal)
    against = ledger(against_voucher_type=INVOICE, against_voucher_no=invoice.name)
    for journal in {row.voucher_no for row in against if row.voucher_type == "Journal Entry"}:
        rows = ledger(voucher_type="Journal Entry", voucher_no=journal)
        for name, value in journal_shares(journal, rows, invoice).items():
            amounts[name] += value
    # ERPNext can also take a credit note off its invoice on posting.
    for row in ledger(voucher_type=INVOICE, voucher_no=invoice.name) if invoice.is_return else against:
        name = row.against_voucher_no if invoice.is_return else row.voucher_no
        if INVOICE == row.voucher_type == row.against_voucher_type and name != invoice.name and (
                row.account_currency == invoice.currency):
            amounts[name] -= amount(row.amount_in_account_currency)
    return amounts


def journal_shares(journal, rows, invoice):
    """What an entry of the Payment Reconciliation assigns to the invoice or credit note, or nothing if it is not certain."""
    if any((row.against_voucher_type, row.account_currency) != (INVOICE, invoice.currency) for row in rows) or (
            not frappe.db.exists("Journal Entry", {
                "name": journal, "company": invoice.company, "docstatus": 1, "voucher_type": "Debit Note"})):
        return {}
    totals = defaultdict(Decimal)
    for row in rows:
        totals[row.against_voucher_no] += amount(row.amount_in_account_currency)
    own = totals.pop(invoice.name)
    # An assignment reduces the invoice. A reversal has the opposite signs and takes it back.
    side = -1 if invoice.is_return else 1
    others = {name: side * value for name, value in totals.items() if value * own < 0}
    if own + sum(totals.values()):
        return {}
    if all(value * own <= 0 for value in totals.values()):
        return others
    # The entry has several records of this kind, so only a single counterpart certainly has each share.
    return dict.fromkeys(others, -side * own) if len(others) == 1 else {}


def assignments(invoice):
    """The other side of each assignment of a posted record. None if the ledger can't be read."""
    if invoice.docstatus != 1 or invoice.party_account_currency != invoice.currency:
        return None
    if not frappe.has_permission(LEDGER, "read"):
        return None
    result = []
    for name, value in sorted(assigned_amounts(invoice, frappe.get_list).items()):
        other = frappe.db.get_value(
            INVOICE, {"name": name, "company": invoice.company, "docstatus": 1, "is_return": int(not invoice.is_return)},
            "bill_no", as_dict=True)
        if value > 0 and other and frappe.has_permission(INVOICE, "read", doc=name):
            result.append({
                "id": mapped_records.record_id(INVOICE, name), "invoice_number": other.bill_no or None,
                "amount": purchase_invoices.money(invoice, value), "url": mapped_records.url(INVOICE, name)})
    return result
