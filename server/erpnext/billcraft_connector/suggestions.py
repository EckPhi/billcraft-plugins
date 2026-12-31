"""Which open supplier invoices a bank booking may pay. The ERPNext app and the Odoo module contain the same copy of this file.

It only suggests. A person confirms each match, and the ERP books it.
"""

import hashlib
import json
import re
import unicodedata

# A booking can fit many invoices of the same amount.
MAX_CANDIDATES = 20
# Shorter numbers appear in many texts by chance.
MIN_NUMBER = 4
YEAR = re.compile(r"(19|20)[0-9]{2}")
# Invoice "2026-12" is not in the text because of the date 2026-12-01.
DATE = re.compile(r"(?<![0-9])(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{1,2}\.[0-9]{1,2}\.(?:[0-9]{4}|[0-9]{2}))(?![0-9])")
LEGAL_FORMS = frozenset("ag co corp eg eu gesmbh gmbh inc kg kgaa limited llc ltd ohg og sa sarl se srl ug und and".split())
UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
# Banks shorten names, some already after 27 characters.
SHORTENED = 25


def pattern(number):
    """Finds the number as a whole, also if the bank has changed its separators. The plain form tells quickly if it is worth to look."""
    parts = re.findall(r"[^\W_]+", number or "")
    joined = "".join(parts)
    if len(joined) < MIN_NUMBER or not any(char.isdigit() for char in joined) or YEAR.fullmatch(joined):
        return None
    # "R-1000" is not the invoice in "R-1000-2", but "1000/1001" names two.
    found = re.compile(r"(?<![^\W_])" + r"[\W_]*".join(map(re.escape, parts)) + r"(?![^\W_]|[-/._][0-9]{1,3}(?![^\W_]))", re.IGNORECASE)
    return joined.lower(), found


def plain_text(value):
    return re.sub(r"[\W_]+", "", value).lower()


def named_in(text, plain, dates, patterns):
    """Whether one of the numbers is in the text, and does not only overlap a date."""
    return any(
        not any(match.start() < end and start < match.end() and not (match.start() <= start and end <= match.end()) for start, end in dates)
        for joined, found in patterns if joined in plain for match in found.finditer(text)
    )  # fmt: skip


def plain_iban(value):
    return re.sub(r"[\W_]+", "", value or "").upper() or None


def plain_name(value):
    text = unicodedata.normalize("NFKC", value or "").casefold().translate(UMLAUTS)
    text = "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))
    return " ".join(word for word in re.findall(r"[^\W_]+", text) if word not in LEGAL_FORMS)


def same_name(bank, vendor):
    return bool(bank and vendor) and (bank == vendor or len(bank) >= SHORTENED and vendor.startswith(bank))


class Invoices:
    """The open invoices of a company, prepared for many bookings.

    Each has: id, vendor, vendor_name, numbers, references, ibans, currency, open (Decimal), date and due (text or None), and held
    if the ERP refuses to pay it.
    """

    def __init__(self, invoices):
        self.rows = []
        self.owners = {}
        for invoice in invoices:
            ibans = {iban for iban in map(plain_iban, invoice["ibans"]) if iban}
            for iban in ibans:
                self.owners.setdefault(iban, set()).add(invoice["vendor"])
            self.rows.append({
                **invoice, "ibans": ibans, "name": plain_name(invoice["vendor_name"]),
                "numbers": [found for found in map(pattern, invoice["numbers"]) if found],
                "references": [found for found in map(pattern, invoice["references"]) if found],
            })  # fmt: skip

    def suggest(self, booking):
        """The invoices that a booking may pay, the best first, and those to preselect.

        The booking has: text, date, vendor (if the ERP knows it), counterparty, iban, currency, open (Decimal).
        """
        iban, name = plain_iban(booking["iban"]), plain_name(booking["counterparty"])
        owners = self.owners.get(iban, set())
        text = booking["text"]
        plain, dates = plain_text(text), [date.span() for date in DATE.finditer(text)]
        found = []
        for row in self.rows:
            reasons = []
            if named_in(text, plain, dates, row["numbers"]):
                reasons.append("number")
            if named_in(text, plain, dates, row["references"]):
                reasons.append("reference")
            named = bool(reasons)
            if iban and row["vendor"] in owners:
                reasons.append("iban")
            if booking["vendor"] == row["vendor"] or same_name(name, row["name"]):
                reasons.append("vendor")
            party = "iban" in reasons or "vendor" in reasons
            held = bool(row.get("held"))
            payable = row["currency"] == booking["currency"] and not held
            if amount := row["currency"] == booking["currency"] and row["open"] == booking["open"]:
                reasons.append("amount")
            if not (named or party or amount):
                continue
            # The ERP or the bank account says that the money went to somebody else.
            other = (booking["vendor"] and booking["vendor"] != row["vendor"]) or (owners and row["vendor"] not in owners)
            # Nobody pays an invoice before it exists, unless the text names it.
            early = bool(row["date"] and booking["date"] and row["date"] > booking["date"])
            found.append({
                "id": row["id"], "reasons": reasons, "payable": payable, "held": held, "named": named, "vendor": row["vendor"],
                "open": row["open"], "due": row["due"] or "9999", "rank": 4 * named + 2 * party + amount,
                # One sign alone can be a coincidence.
                "sure": payable and not other and (named or not early) and named + party + amount >= 2,
            })  # fmt: skip
        found.sort(key=lambda row: (not row["payable"], -row["rank"], row["due"], row["id"]))
        chosen = choose(found, booking["open"])
        return {
            "candidates": [{name: row[name] for name in ("id", "reasons", "payable", "held")} for row in found[:MAX_CANDIDATES]],
            "chosen": chosen, "hidden": max(0, len(found) - MAX_CANDIDATES),
        }  # fmt: skip


def choose(found, amount):
    """The only best one, or several that the booking names and pays exactly. Otherwise a person has to decide."""
    sure = [row for row in found if row["sure"]]
    if not sure or any(row["payable"] and row["rank"] > sure[0]["rank"] for row in found):
        # For example, the text names an invoice of one supplier, and the IBAN belongs to another.
        return []
    if any(row["named"] and not row["payable"] for row in found) and not any(row["named"] and row["payable"] for row in found):
        # The text names an invoice that the page cannot match.
        return []
    best = [row for row in sure if row["rank"] == sure[0]["rank"]]
    if len(best) == 1:
        return [best[0]["id"]]
    named = [row for row in best if row["named"]]
    if named and len(named) <= MAX_CANDIDATES and len({row["vendor"] for row in named}) == 1 and sum(row["open"] for row in named) == amount:
        return [row["id"] for row in named]
    return []


def distribute(amount, invoices):
    """What a booking pays of each invoice, as pairs of the ID and the amount. The first due is paid first.

    Returns None if nothing is left for one of them.
    """
    shares = []
    for invoice in sorted(invoices, key=lambda row: (row["due"] or "9999", row["id"])):
        share = min(amount, invoice["open"])
        if share <= 0:
            return None
        shares.append((invoice["id"], share))
        amount -= share
    return shares


def token(plan):
    """Changes with everything that a person sees before the confirmation."""
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
