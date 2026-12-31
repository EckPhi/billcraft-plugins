"""Read bank-origin bookings and the explicit reconciliation graph."""

import hashlib
import json
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal

from werkzeug.exceptions import BadRequest, Forbidden

from . import records
from .models.account_move import _exact, _money

PAGE_SIZE = 50
STATEMENT = "account.bank.statement.line"
RETRACTION = "billcraft.bank.retraction"
CREDIT_NOTE = "in_refund"
# A bill and a credit note can be settled with each other.
OPPOSITE = {"in_invoice": CREDIT_NOTE, CREDIT_NOTE: "in_invoice"}


def journal_for(env, id):
    journal = records.find(env, "bank_account", [id])
    if not journal:
        raise Forbidden("The account cannot read this bank journal.")
    return journal


def window(start, end):
    try:
        start, end = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        raise BadRequest("The dates are invalid.") from None
    if start > end:
        raise BadRequest("The dates are invalid.")
    return start, end


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def observed():
    return datetime.now(timezone.utc).isoformat()


def fact(id, line, provider_status, **data):
    value = {"id": str(id), "booking_date": line.date.isoformat(), "status": "confirmed", **data}
    return {**value, "revision": digest(value),
            "provenance": {"provider_status": provider_status, "observed_at": observed()}}


def booking_fact(line):
    if line.state != "posted" or not line.amount:
        return None
    related = line.move_id.reversed_entry_id.statement_line_ids.filtered(
        lambda old: old.journal_id == line.journal_id and old.company_id == line.company_id
    )
    reversal = related.id if len(related) == 1 else None
    return fact(
        line.id, line, "posted_bank_statement_line", status="reversed" if reversal else "confirmed",
        reverses=str(reversal) if reversal else None, amount=_money(line.amount, line.currency_id),
        counterparty=line.partner_name or None, description=line.payment_ref or None,
    )


def matches(line):
    for partial in line.matched_debit_ids:
        yield partial, partial.debit_move_id
    for partial in line.matched_credit_ids:
        yield partial, partial.credit_move_id


def side_amount(partial, line, currency):
    if currency == line.currency_id:
        value = partial.debit_amount_currency if line == partial.debit_move_id else partial.credit_amount_currency
        return _exact(value, currency)
    if currency == line.company_currency_id:
        return _exact(partial.amount, currency)
    return None


def payable(line):
    return line.account_id.account_type == "liability_payable"


def offsetting(lines):
    """Discounts and fees together. What each of them changes for a bill is not recorded."""
    return any(line.balance < 0 for line in lines) and any(line.balance > 0 for line in lines)


def payment_matches(statement, partial, outstanding):
    """The bill or credit note lines that this booking settles through a payment, with both amounts of each.

    A booking of the whole payment covers every bill of it. A booking of a part, or a payment with a
    discount, has a certain share only if one bill in the same currency uses all of the payment.
    """
    payment = outstanding.move_id.origin_payment_id
    if not payment or payment.company_id != statement.company_id or payment.move_id.state != "posted":
        return []
    bank_currency = statement.currency_id
    paid = side_amount(partial, outstanding, bank_currency)
    if not paid or bank_currency != outstanding.currency_id:
        return []
    terms = payment.move_id.line_ids.filtered(payable)
    if len(terms) != 1 or terms.currency_id != bank_currency:
        return []
    if offsetting(payment.move_id.line_ids - terms - outstanding):
        return []
    result = []
    for applied, invoice_line in matches(terms):
        value = side_amount(applied, terms, bank_currency)
        if value and invoice_line.move_id.move_type in OPPOSITE:
            bill_amount = side_amount(applied, invoice_line, invoice_line.move_id.currency_id)
            result.append((invoice_line, value, bill_amount))
    total = abs(_exact(outstanding.amount_currency, bank_currency))
    # A discount closes more than the bank paid, and a fee less.
    closing = abs(_exact(terms.amount_currency, bank_currency))
    if paid == total and closing <= total:
        # The payment can have more money than its bills use.
        return result
    bills = terms.browse([line.id for line, _, _ in result]).move_id
    applied_total = sum(value for _, value, _ in result)
    if len(bills) != 1 or bills.currency_id != bank_currency or closing < total or applied_total != closing:
        return []
    return [(result[0][0], paid, paid)]


def allocation_facts(statement, *, user_env=None, credit_notes=True):
    if not booking_fact(statement):
        return {}
    currency = statement.currency_id
    direction = -1 if statement.amount < 0 else 1
    totals = defaultdict(lambda: [Decimal(0), Decimal(0)])
    invoices = {}
    _, suspense, counterparts = statement._seek_for_lines()
    for line in counterparts:
        # A line on the other side is a discount or a fee, or it takes credit notes off the paid bill. The money
        # of the bank is not for its records.
        if line.balance * statement.amount > 0:
            continue
        for partial, other in matches(line):
            if other.company_id != statement.company_id or other.move_id.state != "posted":
                continue
            if other.move_id.move_type in OPPOSITE and payable(other):
                sources = [(other, side_amount(partial, line, currency),
                            side_amount(partial, other, other.move_id.currency_id))]
            else:
                sources = payment_matches(statement, partial, other)
            for invoice_line, bank_amount, invoice_amount in sources:
                bill = invoice_line.move_id
                if bill.company_id != statement.company_id or bill.state != "posted":
                    continue
                if not bank_amount or not invoice_amount:
                    continue
                if user_env is not None:
                    user_env["account.move"].browse(bill.id).check_access("read")
                invoices[bill.id] = bill
                totals[bill.id][0] += bank_amount * direction
                totals[bill.id][1] += invoice_amount * direction
    booked = _exact(statement.amount, currency)
    lines = counterparts | suspense
    discounts = lines.filtered(lambda line: line.balance * statement.amount > 0)
    if discounts or sum(abs(bank_amount) for bank_amount, _ in totals.values()) > abs(booked):
        # With a discount in the booking, a share is only certain if one bill uses everything else.
        # An advance, a fee or an unmatched amount could have used some of the cash or the discount.
        uses = lines.filtered(lambda line: line.balance * statement.amount < 0)
        if len(invoices) != 1:
            return {}
        [(id, bill)] = invoices.items()
        if bill.currency_id != currency or uses.currency_id != currency:
            return {}
        if abs(totals[id][0]) != sum(abs(_exact(line.amount_currency, currency)) for line in uses):
            return {}
        totals[id] = [booked, booked]
    result = {}
    for invoice, (bank_amount, invoice_amount) in totals.items():
        refund = invoices[invoice].move_type == CREDIT_NOTE
        if refund and not credit_notes:
            continue
        id = f"{statement.id}-{invoice}"
        result[id] = fact(
            id, statement, "explicit_partial_reconciliation", invoice=str(invoice), transaction=str(statement.id),
            bank_amount=_money(bank_amount, currency), invoice_amount=_money(invoice_amount, invoices[invoice].currency_id),
            # Bills keep the revision that they had before the module reported refunds.
            **({"kind": "credit_note"} if refund else {}),
        )
    return result


def offset_in(statement, bill):
    """How much of this bill or credit note the booking takes off others, or None if that is not certain.

    A booking of 70 can have a line of 100 for a bill and one of -30 for a credit note.
    """
    currency = bill.currency_id
    _, suspense, counterparts = statement._seek_for_lines()
    lines = counterparts | suspense
    against = lines.filtered(lambda line: line.balance * statement.amount > 0)

    def settled_by(line):
        return [(side_amount(partial, line, currency), other.move_id)
                for partial, other in matches(line)
                if payable(other) and other.move_id.move_type in OPPOSITE and other.move_id.state == "posted"]

    offsets = [match for line in against for match in settled_by(line)]
    if not offsets:
        return Decimal(0)
    shares = [match for line in lines - against for match in settled_by(line)]
    moves = [move for _, move in offsets + shares]
    # Each line must be used up by bills and credit notes, or a discount or advance has an unknown part in it.
    if lines.currency_id != currency or any(move.company_id != bill.company_id for move in moves) or any(
            sum(value for value, _ in settled_by(line)) != abs(_exact(line.amount_currency, currency))
            for line in lines):
        return None
    own = sum((value for value, move in offsets if move == bill), Decimal(0))
    if own:
        return own
    return sum(value for value, _ in offsets) if all(move == bill for _, move in shares) else None


def settlement(bill):
    """Use residuals and distinguish what bills and credit notes settle of each other from bank and payment links."""
    if bill.state != "posted" or bill.move_type not in OPPOSITE:
        return None
    credited = Decimal(0)
    currency = bill.currency_id
    statements = bill.env[STATEMENT].sudo()
    for term in bill.sudo().line_ids.filtered(payable):
        exchange_moves = (term.matched_debit_ids | term.matched_credit_ids).exchange_move_id
        for partial, other in matches(term):
            move = other.move_id
            if move.company_id != bill.company_id or move.state != "posted":
                return None
            if move in exchange_moves:
                continue
            if move.move_type == OPPOSITE[bill.move_type]:
                value = side_amount(partial, term, currency)
                if value is None:
                    return None
                credited += value
            elif not (move.origin_payment_id or move.statement_line_ids):
                # An ordinary journal entry can be a write-off, transfer or payment.
                return None
            elif move.line_ids.filtered(lambda line: line.display_type == "epd"):
                # The payment can include a discount. Its invoice-specific share needs proof.
                return None
            else:
                statements |= move.statement_line_ids
    for statement in statements:
        offset = offset_in(statement, bill)
        if offset is None:
            return None
        credited += offset
    return {"open": _money(bill.amount_residual, currency), "credited": _money(credited, currency)}


def assignments(bill):
    """The other side of each partial reconciliation between a posted bill and credit note."""
    if bill.state != "posted" or bill.move_type not in OPPOSITE:
        return None
    amounts = defaultdict(Decimal)
    for term in bill.sudo().line_ids.filtered(payable):
        for partial, other in matches(term):
            move = other.move_id
            if (move.move_type == OPPOSITE[bill.move_type] and payable(other) and move.state == "posted"
                    and move.company_id == bill.company_id):
                amounts[move] += side_amount(partial, term, bill.currency_id) or 0
    result = []
    for move, value in amounts.items():
        other = bill.env["account.move"].browse(move.id)
        if value and other.has_access("read"):
            result.append({"id": str(other.id), "invoice_number": other.ref or None,
                           "amount": _money(value, bill.currency_id), "url": records.url(other)})
    return result


def read_position(cursor, start, end, allocations):
    if not cursor:
        return None
    try:
        day, booking, fact = cursor.split(",")
        day, booking = date.fromisoformat(day), records.number(booking)
        if not start <= day <= end or not booking:
            raise ValueError
        if fact:
            parent, separator, invoice = fact.partition("-")
            if not allocations or not separator or records.number(parent) != booking or not records.number(invoice):
                raise ValueError
    except ValueError:
        raise BadRequest("The cursor is invalid.") from None
    return day, booking, fact


def saved_booking_keys(env, journal, kind, start, end, position):
    params = [env.company.id, journal.id, kind, start, end]
    after = ""
    if position:
        day, booking, fact = position
        comparator = ">=" if fact else ">"
        after = f"AND (booking_date, booking_number) {comparator} (%s, %s)"
        params.extend([day, booking])
    env.cr.execute(
        f"""SELECT DISTINCT booking_date, booking_number FROM billcraft_bank_retraction
            WHERE company_id = %s AND journal_number = %s AND kind = %s AND booking_date BETWEEN %s AND %s
            {after} ORDER BY booking_date, booking_number LIMIT %s""",
        [*params, PAGE_SIZE + 1],
    )
    return set(env.cr.fetchall())


def live_bookings(env, journal, start, end, position):
    domain = [
        ("company_id", "=", env.company.id), ("journal_id", "=", journal.id), ("state", "=", "posted"),
        ("date", ">=", start), ("date", "<=", end),
    ]
    if position:
        day, booking, fact = position
        domain.extend(["|", ("date", ">", day), "&", ("date", "=", day), ("id", ">=" if fact else ">", booking)])
    return {(line.date, line.id): line
            for line in env[STATEMENT].sudo().search(domain, order="date, id", limit=PAGE_SIZE + 1)}


def saved_facts(env, journal, kind, day, booking, after, room, credit_notes):
    domain = [
        ("company_id", "=", env.company.id), ("journal_number", "=", journal.id), ("kind", "=", kind),
        ("booking_date", "=", day), ("booking_number", "=", booking),
    ]
    if after:
        domain.append(("evidence_id", ">", after))
    rows = env[RETRACTION].sudo().search(domain, order="evidence_id", limit=room + 1 if credit_notes else None)
    if not credit_notes:
        rows = rows.filtered(lambda row: row.payload.get("kind") != "credit_note")[:room + 1]
    items = {}
    for row in rows:
        if kind == "allocation":
            bill = env["account.move"].browse(records.number(row.payload["invoice"])).exists()
            if bill:
                bill.check_access("read")
        items[row.evidence_id] = row.payload
    return items


def page(env, journal, start, end, cursor, *, allocations, credit_notes=False):
    """One page of the evidence. Only an adapter that asks for credit notes knows their refunds."""
    position = read_position(cursor, start, end, allocations)
    kind = "allocation" if allocations else "bank_transaction"
    saved = saved_booking_keys(env, journal, kind, start, end, position)
    live = live_bookings(env, journal, start, end, position)
    keys = sorted(saved | live.keys())
    result = []
    next_cursor = None
    for index, key in enumerate(keys[:PAGE_SIZE]):
        day, id = key
        after = position[2] if position and key == position[:2] else ""
        room = PAGE_SIZE - len(result)
        items = saved_facts(env, journal, kind, day, id, after, room, credit_notes) if key in saved else {}
        if key in live:
            line = live[key]
            if allocations:
                items.update(allocation_facts(line, user_env=env, credit_notes=credit_notes))
            elif item := booking_fact(line):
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


def affected_statements(move_lines):
    """Statement lines on either side of a partial, including via its payment move."""
    moves = move_lines.move_id
    payments = moves.filtered("origin_payment_id")
    payment_terms = payments.line_ids
    payment_matches_ = payment_terms.matched_debit_ids.debit_move_id | payment_terms.matched_credit_ids.credit_move_id
    return (moves | payment_matches_.move_id).statement_line_ids


def statements_of(moves):
    """Statement lines whose evidence depends on the state of these bills, payments or bookings."""
    lines = moves.line_ids
    counterparts = lines.matched_debit_ids.debit_move_id | lines.matched_credit_ids.credit_move_id
    return affected_statements(lines | counterparts)


def before_change(statements):
    return [(line, line.company_id.id, line.journal_id.id, booking_fact(line), allocation_facts(line))
            for line in statements.sudo() if line.journal_id.type == "bank"]


def matched_moves(lines):
    return (lines.matched_debit_ids.debit_move_id | lines.matched_credit_ids.credit_move_id).move_id


def bills_of(partials):
    """The bills on either side. Their open amount changes with the match.

    What a booking takes off its other bills and credit notes can change, too.
    """
    lines = partials.debit_move_id | partials.credit_move_id
    return lines.move_id | matched_moves(lines.move_id.statement_line_ids.move_id.line_ids)


def after_change(before):
    for line, company, journal, booking, allocations in before:
        remaining = line.exists()
        line.env["billcraft.change"]._billcraft_note(
            statements=remaining, periods=[(company, journal, booking["booking_date"])] if booking else ())
        if remaining and remaining.state == "posted":
            current = allocation_facts(remaining)
        else:
            current = {}
            if booking:
                remember(line.env, company, journal, "bank_transaction", booking)
        for id in allocations.keys() - current.keys():
            remember(line.env, company, journal, "allocation", allocations[id])


def remember(env, company, journal, kind, fact):
    stamp = observed()
    fact = {**fact, "status": "retracted", "reverses": None,
            "revision": digest([fact["revision"], stamp]),
            "provenance": {"provider_status": "odoo_removed", "observed_at": stamp}}
    env.cr.execute(
        """INSERT INTO billcraft_bank_retraction
           (company_id, journal_number, kind, evidence_id, booking_date, booking_number, payload,
            create_uid, create_date, write_uid, write_date)
           VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, now() AT TIME ZONE 'UTC', %s, now() AT TIME ZONE 'UTC')
           ON CONFLICT (kind, evidence_id) DO UPDATE
           SET booking_date = EXCLUDED.booking_date, booking_number = EXCLUDED.booking_number, payload = EXCLUDED.payload,
               write_uid = EXCLUDED.write_uid, write_date = EXCLUDED.write_date""",
        (company, journal, kind, fact["id"], fact["booking_date"], int(fact.get("transaction", fact["id"])),
         json.dumps(fact), env.uid, env.uid),
    )
