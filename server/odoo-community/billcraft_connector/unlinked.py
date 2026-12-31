"""BillCraft invoices without an ERP record, for the BillCraft page. The ERPNext app and the Odoo module contain the same copy of this file."""

import json
import time
from decimal import Decimal

from . import overview

# The kinds of requests: list these invoices, and link one of them.
FIND, LINK = "find_unlinked", "link_invoice"
# Raised by BillCraft with every change that this module could misunderstand.
VERSION = 1
# BillCraft lists 50 invoices at once, and takes this many IDs of ERP invoices.
PAGE, MAX_RECORDS = 50, 500
# How many ERP invoices without a BillCraft document the page shows.
SHOWN = 100
MAX_ENTRIES, MAX_MATCHES = 100, 100
# BillCraft searches the ERP for each invoice, so the page does not ask each time that somebody opens it.
FRESH = 900
NOTHING = {"unlinked": None, "unlinked_at": 0, "unlinked_problem": None}

TEXTS = ("id", "version", "vendor", "vendor_record", "kind", "invoice_number", "invoice_date", "due_date", "obstacle")
WAITING, LINKED, FAILED = "waiting", "linked", "failed"
# The person who asked for the link may no longer do so.
NO_RIGHT = "no_right"


def clean(found):
    """What to store of BillCraft's list: only the known fields. Raises ValueError if it is not a list, or a later version of it."""
    if not isinstance(found, dict) or found.get("version") != VERSION:
        raise ValueError("not a list of this version")
    entries, linked = found.get("entries"), found.get("linked")
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES or not isinstance(linked, list) or len(linked) > MAX_RECORDS:
        raise ValueError("no entries")
    count, skip = found.get("count"), found.get("skip")
    if any(type(number) is not int or number < 0 for number in (count, skip)):
        raise ValueError("no count")
    return {"count": count, "skip": skip, "linked": [needed(id) for id in linked], "entries": [entry(item) for item in entries]}


def needed(value):
    if not (value := overview.text(value)):
        raise ValueError("a text is missing")
    return value


def entry(found):
    if not isinstance(found, dict) or not isinstance(found.get("matches"), list) or len(found["matches"]) > MAX_MATCHES:
        raise ValueError("not an entry")
    for name in ("id", "version", "kind"):
        needed(found.get(name))
    return {
        **{name: overview.text(found.get(name)) for name in TEXTS},
        "total": overview.amount(found.get("total")), "url": overview.link(found.get("url")),
        "matches": [match(item) for item in found["matches"]],
    }  # fmt: skip


def match(found):
    if not isinstance(found, dict) or not isinstance(found.get("linked"), bool):
        raise ValueError("not a match")
    return {"record": needed(found.get("record")), "basis": needed(found.get("basis")), "linked": found["linked"]}


def received(result):
    """What to store of a result: the list, or why there is none."""
    now = time.time()
    if result["outcome"] == "done":
        try:
            return {"unlinked": json.dumps({**clean(result.get("data")), "at": now}), "unlinked_at": now, "unlinked_problem": None}
        except ValueError:
            return {"unlinked_at": now, "unlinked_problem": "unsupported"}
    problem = result["outcome"] if result["outcome"] in ("not_allowed", "unsupported") else "unavailable"
    return {"unlinked_at": now, "unlinked_problem": problem}


def outcome(result):
    """The state and the reason of a link after BillCraft's answer."""
    if result["outcome"] in ("done", "known"):
        return LINKED, None
    if result["outcome"] == "refused":
        return FAILED, (result.get("reason") or "unavailable")[:140]
    return FAILED, result["outcome"] if result["outcome"] in ("not_allowed", "unsupported") else "unavailable"


def without(stored, document):
    """The stored list after this invoice was linked."""
    if not stored:
        return stored
    found = json.loads(stored)
    entries = [item for item in found["entries"] if item["id"] != document]
    if len(entries) == len(found["entries"]):
        return stored
    return json.dumps({**found, "entries": entries, "count": max(found["count"] - 1, len(entries))})


def differences(found, record):
    """The names of the values that BillCraft and the ERP have differently. A missing value also counts."""
    def number(value):
        return (value or "").strip().lower()

    def total(value):
        return value and (Decimal(value["amount"]), value["currency"])

    return [name for name, one, other in (
        ("vendor", found["vendor_record"], record["vendor_record"]),
        ("kind", found["kind"], record["kind"]),
        ("invoice_number", number(found["invoice_number"]), number(record["invoice_number"])),
        ("invoice_date", found["invoice_date"], record["invoice_date"]),
        ("due_date", found["due_date"], record["due_date"]),
        ("total", total(found["total"]), total(record["total"])),
    ) if one != other]  # fmt: skip


def record_of(snapshot, name, vendor):
    """The values of an ERP invoice that a person compares, from its form in the protocol."""
    total = snapshot["total"]
    return {
        "record": snapshot["id"], "revision": snapshot["revision"], "state": snapshot["state"], "name": name, "vendor": vendor,
        "vendor_record": snapshot["vendor"], "kind": snapshot["kind"], "invoice_number": snapshot["invoice_number"],
        "invoice_date": snapshot["invoice_date"], "due_date": snapshot["due_date"],
        "total": {"amount": total["amount"], "currency": total["currency"]},
    }  # fmt: skip


def describe(stored, problem, answered, waiting, active, links, read):
    """The list for the page.

    `links` has the latest first, with `document`, `record`, `state` and `at`. `read` returns the values of the ERP
    invoices with these IDs that the person may see, and the IDs of the others. Cancelled and deleted ones are in neither.
    """
    result = {
        "state": "on", "active": active, "checked": None, "problem": problem or None, "waiting": waiting, "entries": [], "count": None,
        "skip": 0, "next": None, "due": active and not waiting and time.time() - (answered or 0) > FRESH,
    }  # fmt: skip
    if not stored:
        return result
    found = json.loads(stored)
    records, hidden = read({item["record"] for one in found["entries"] for item in one["matches"]})
    taken = set(found["linked"]) | linked_since(found, links)
    asked = {}
    for link in links:
        asked.setdefault(link["document"], link)
    entries = []
    for one in found["entries"]:
        matches = [
            {**records[item["record"]], "basis": item["basis"], "linked": item["linked"] or item["record"] in taken,
             "differences": differences(one, records[item["record"]])}
            for item in one["matches"] if item["record"] in records
        ]  # fmt: skip
        link = asked.get(one["id"])
        # An older failure says nothing about the present list.
        shown = link and (link["state"] == WAITING or link["state"] == FAILED and link["at"] >= found["at"])
        entries.append({
            **one, "matches": matches, "hidden": sum(item["record"] in hidden for item in one["matches"]),
            "asked": {"state": link["state"], "reason": link["reason"], "record": link["record"]} if shown else None,
        })  # fmt: skip
    end = found["skip"] + len(entries)
    result.update(checked=overview.moment(found["at"]), entries=entries, count=found["count"], skip=found["skip"],
                  next=end if end < found["count"] else None)  # fmt: skip
    return result


def linked_since(found, links):
    """The ERP invoices that were linked after BillCraft had made the list. It says itself what is left of the older links."""
    return {link["record"] for link in links if link["state"] == LINKED and link["at"] >= found["at"]}


def unlinked_records(stored, links, ids):
    """Which of these ERP invoices have no link and no possible match, as far as BillCraft's list says."""
    found = json.loads(stored)
    known = set(found["linked"]) | linked_since(found, links) | {link["record"] for link in links if link["state"] == WAITING}
    known |= {item["record"] for one in found["entries"] for item in one["matches"]}
    return [id for id in ids if id not in known]


def chosen(stored, document, version, record):
    """The entry with the match that a person has compared, or None if BillCraft has sent something else since."""
    for one in json.loads(stored)["entries"] if stored else ():
        if one["id"] == document and one["version"] == version:
            return next((one for item in one["matches"] if item["record"] == record and not item["linked"]), None)
    return None
