"""Which open supplier invoices a credit note may belong to. The ERPNext app and the Odoo module contain the same copy of this file.

It only suggests. A person confirms each assignment, and the ERP books it.
"""

import json
import re
from decimal import Decimal

from . import suggestions

# A supplier can have many open invoices.
MAX_CANDIDATES = 50
AMOUNT = re.compile(r"[0-9]{1,12}(\.[0-9]{1,8})?")


def plain(number):
    """Two numbers that only differ in capital letters or spaces around them are the same."""
    return (number or "").strip().lower()


def suggest(note, matches, invoices):
    """What the page shows for a posted credit note, and the invoice to preselect.

    `matches` are the posted invoices that the credit note names, as pairs of the ID and the open amount. This includes paid
    ones, and those that the person cannot see. `invoices` are the open ones of the supplier that the person can see. Each
    has: id, date and due (text or None), open (Decimal), and `obstacle` if the page cannot assign anything to it.
    """
    named = {id for id, _open in matches}
    rows = sorted(invoices, key=lambda row: (row["id"] not in named, bool(row["obstacle"]), row["due"] or "9999", row["id"]))
    state = None
    if note["credited"] or matches:
        state = "unknown" if not matches else "several" if len(named) > 1 else "open"
    chosen = []
    if state == "open":
        [(id, left)] = matches
        found = next((row for row in rows if row["id"] == id), None)
        if left <= 0:
            state = "paid"
        elif not found:
            state = "hidden"
        elif found["obstacle"]:
            state = "blocked"
        elif not note["refunds"] and not note["payments"]:
            chosen = [id]
    return {
        "named": state, "chosen": chosen, "hidden": max(0, len(rows) - MAX_CANDIDATES),
        "candidates": [{**row, "named": row["id"] in named} for row in rows[:MAX_CANDIDATES]],
    }  # fmt: skip


def refunds(notes, bookings):
    """The open incoming bookings that may be the refund of a credit note, by its ID.

    Both have what suggestions.py needs, with the credit notes in place of the invoices.
    """
    prepared, found = suggestions.Invoices(notes), {}
    for booking in bookings:
        for row in prepared.suggest(booking)["candidates"]:
            reasons = set(row["reasons"])
            # One sign alone can be a coincidence.
            signs = bool(reasons & {"number", "reference"}) + bool(reasons & {"iban", "vendor"}) + ("amount" in reasons)
            if row["payable"] and signs >= 2:
                found.setdefault(row["id"], []).append(booking)
    return found


def shares(given, digits):
    """The amounts that a person has entered, by the ID of the invoice. Raises ValueError if they are not amounts."""
    given = json.loads(given) if isinstance(given, str) else given
    if not isinstance(given, list) or not 0 < len(given) <= MAX_CANDIDATES:
        raise ValueError("no invoices")
    found = {}
    for row in given:
        id, amount = (row.get("id"), row.get("amount")) if isinstance(row, dict) else (None, None)
        if not isinstance(id, str) or id in found or not isinstance(amount, str) or not AMOUNT.fullmatch(amount):
            raise ValueError("not an amount")
        found[id] = Decimal(amount)
        if not found[id] or found[id] != round(found[id], digits):
            raise ValueError("not an amount")
    return dict(sorted(found.items()))


def plan(note, invoices, amounts):
    """What the person confirms. `note` and `invoices` have the values that the ERP holds now."""

    def money(value):
        return {"amount": str(value), "currency": note["currency"]}

    total = sum(amounts.values())
    shown = {
        "note": note["id"], "number": note["number"], "vendor": note["vendor_name"], "assigned": money(total),
        "rest": money(note["open"] - total),
        "invoices": [{"id": id, "number": invoices[id]["number"], "assigned": money(amount), "left": money(invoices[id]["open"] - amount)}
                     for id, amount in amounts.items()],
    }  # fmt: skip
    return {**shown, "token": suggestions.token(shown)}
