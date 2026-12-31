"""What is open in BillCraft, for the BillCraft page. BillCraft sends it. The ERPNext app and the Odoo module contain the same copy of this file."""

import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

# Raised by BillCraft with every change that this module could misunderstand.
VERSION = 1
# BillCraft sends three sections with up to 50 entries. A later one can send a few more.
MAX_SECTIONS, MAX_ENTRIES, MAX_TEXT = 10, 100, 300
TEXTS = ("id", "kind", "title", "invoice_number", "invoice_date", "month", "due")
AMOUNT = re.compile(r"-?[0-9]{1,15}(\.[0-9]{1,8})?")


def clean(overview):
    """What to store of an overview: only the known fields, so nothing else can reach the page.

    Raises ValueError if it is not an overview, or a later version of it.
    """
    if not isinstance(overview, dict) or overview.get("version") != VERSION:
        raise ValueError("not an overview of this version")
    sections = overview.get("sections")
    if not isinstance(sections, list) or len(sections) > MAX_SECTIONS:
        raise ValueError("no sections")
    return json.dumps({"made_at": text(overview.get("made_at")), "sections": [section(found) for found in sections]})


def section(found):
    if not isinstance(found, dict) or not isinstance(found.get("entries"), list) or len(found["entries"]) > MAX_ENTRIES:
        raise ValueError("not a section")
    count = found.get("count")
    if type(count) is not int or count < 0 or not text(found.get("id")):
        raise ValueError("not a section")
    return {"id": text(found["id"]), "count": count, "url": link(found.get("url")),
            "entries": [entry(item) for item in found["entries"]]}  # fmt: skip


def entry(found):
    if not isinstance(found, dict) or not text(found.get("id")) or not text(found.get("kind")):
        raise ValueError("not an entry")
    return {**{name: text(found.get(name)) for name in TEXTS}, "amount": amount(found.get("amount")), "url": link(found.get("url"))}


def text(value):
    if value is None:
        return None
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("not a text")
    return value[:MAX_TEXT] or None


def link(value):
    """People click it, so it must be a web address."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 2000 or "\0" in value:
        raise ValueError("not a link")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("not a link")
    return value


def amount(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("not an amount")
    number, currency = value.get("amount"), value.get("currency")
    if not isinstance(number, str) or not AMOUNT.fullmatch(number):
        raise ValueError("not an amount")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("not an amount")
    return {"amount": number, "currency": currency}


def moment(seconds):
    """A Unix time for the browser, or None."""
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if seconds else None


def describe(stored, received):
    """The overview for the page. `received` is 0 until BillCraft has sent anything about it."""
    if stored:
        return {"state": "on", "received": moment(received), "sections": json.loads(stored)["sections"]}
    # BillCraft sends nothing while an administrator has not turned it on, and says so.
    return {"state": "off" if received else "unknown", "received": None, "sections": []}
