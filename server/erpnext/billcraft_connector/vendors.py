"""The vendor sync, for the BillCraft page. The ERPNext app and the Odoo module contain the same copy of this file.

BillCraft compares both sides and decides what has to happen. Its list only holds what needs a person. The page shows the
list, and saves values of BillCraft in the ERP with the rights of the person.
"""

import json
import re
import time

from . import overview

# The kinds of requests: the list, start the sync of vendors, keep a value of the ERP, link a vendor, and create one in BillCraft.
FIND, START, KEEP, LINK, CREATE = "find_vendors", "start_vendors", "keep_erp_value", "link_vendor", "create_vendor"
ACTIONS = (START, KEEP, LINK, CREATE)
# Raised by BillCraft with every change that this module could misunderstand.
VERSION = 1
# BillCraft lists 50 vendors at once, and up to 5,000 linked ones. A later one can send a few more.
PAGE, MAX_ENTRIES, MAX_LINKED = 50, 100, 10_000
# BillCraft limits no text. One long value must not hide the whole list. The ERP itself stores less.
MAX_TEXT, MAX_VALUE = 100_000, 4096
# How many suppliers without a vendor the page shows.
SHOWN = 50
# BillCraft reads all suppliers for the list, so the page does not ask each time that somebody opens it.
FRESH = 900
# How long the page shows what became of a request.
RECENT, RECENT_FOR = 5, 24 * 3600
# After this time, finished requests are deleted, because they contain bank details.
KEEP_REQUESTS = 90 * 24 * 3600
# Older lists are not good enough to confirm a bank account.
BANK_FRESH = 300
NOTHING = {"vendors": None, "vendors_at": 0, "vendors_problem": None}

ADDRESS = ("street", "street2", "postal_code", "city", "region", "country")
# As in BillCraft, which refuses a supplier with more.
MAX_OTHER_ACCOUNTS = 40
# What BillCraft may change in the ERP. A bank account is not among them.
CHANGEABLE = ("name", "address", "vat_id", "email", "website")
# The names of the same details in BillCraft's list.
DETAILS = {"name": "name", "postal_address": "address", "vat_id": "vat_id", "contact_email": "email", "website": "website", "bank": "bank",
           "other_banks": "other_accounts"}  # fmt: skip
WAITING, DONE, FAILED = "waiting", "done", "failed"
# The person who asked for something may no longer do so.
NO_RIGHT = "no_right"


# BillCraft's list


def clean(found):
    """What to store of BillCraft's list: only the known fields. Raises ValueError if it is not a list, or a later version of it."""
    if not isinstance(found, dict) or found.get("version") != VERSION:
        raise ValueError("not a list of this version")
    counts = {name: found.get(name) for name in ("waiting_count", "billcraft_count")}
    if any(type(number) is not int or number < 0 for number in counts.values()):
        raise ValueError("no count")
    return {
        **counts, "url": overview.link(found.get("url")),
        "waiting": [entry(item) for item in items(found, "waiting")],
        "billcraft": [vendor(item) for item in items(found, "billcraft")],
        "suggested": [{"id": needed(item, "id"), "matches": matches(item)} for item in items(found, "suggested")],
        "linked": [text(id) for id in items(found, "linked", MAX_LINKED)],
    }  # fmt: skip


def items(found, name, limit=MAX_ENTRIES):
    if not isinstance(found, dict) or not isinstance(found.get(name), list) or len(found[name]) > limit:
        raise ValueError(f"no {name}")
    return found[name]


def text(value):
    """A whole text. Unlike other lists, a value must not lose its end, because people save it."""
    if not isinstance(value, str) or "\0" in value or len(value) > MAX_TEXT:
        raise ValueError("not a text")
    return value


def needed(found, name):
    if not isinstance(found, dict) or not (value := text(found.get(name))):
        raise ValueError(f"no {name}")
    return value


def optional(value):
    return None if value is None else text(value)


def flag(value):
    if not isinstance(value, bool):
        raise ValueError("not a yes or no")
    return value


def number(value):
    if value is not None and type(value) is not int:
        raise ValueError("not a time")
    return value


def parts(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("not an address")
    return {name: text(value.get(name)) for name in ADDRESS}


def entry(found):
    return {
        **{name: needed(found, name) for name in ("vendor", "name", "record", "label", "condition", "version")},
        "problem": optional(found.get("problem")), "url": overview.link(found.get("url")),
        "changed_at": number(found.get("changed_at")), "changed_by": optional(found.get("changed_by")),
        "details": [detail(item) for item in items(found, "details")],
    }  # fmt: skip


def detail(found):
    return {
        **{name: needed(found, name) for name in ("field", "step")}, "billcraft": text(found.get("billcraft")), "erp": text(found.get("erp")),
        "by_hand": flag(found.get("by_hand")), "name_taken": flag(found.get("name_taken")), "address": parts(found.get("address")),
    }  # fmt: skip


def vendor(found):
    details = items(found, "details")
    if any(not isinstance(item, list) or len(item) != 2 for item in details):
        raise ValueError("not a detail")
    return {
        **{name: needed(found, name) for name in ("id", "name", "version")}, "url": overview.link(found.get("url")),
        "details": [[text(field), text(value)] for field, value in details], "address": parts(found.get("address")),
        "matches": matches(found),
    }  # fmt: skip


def matches(found):
    return [{name: needed(item, name) for name in ("id", "name", "reason")} for item in items(found, "matches")]


def skips(reference):
    """How many entries of both parts to leave out, as the request for the list names them."""
    waiting, _, billcraft = (reference or "").partition(" ")
    return {"waiting": int(waiting or 0), "billcraft": int(billcraft or 0)}


def reference(waiting, billcraft):
    return f"{max(0, int(waiting or 0))} {max(0, int(billcraft or 0))}"


def received(asked, result):
    """What to store of a result: the list, or why there is none."""
    now = time.time()
    if result["outcome"] == "done":
        try:
            found = {**clean(result.get("data")), "at": now, "skipped": skips(asked)}
            return {"vendors": json.dumps(found), "vendors_at": now, "vendors_problem": None}
        except ValueError:
            return {"vendors_at": now, "vendors_problem": "unsupported"}
    problem = result["outcome"] if result["outcome"] in ("not_allowed", "unsupported") else "unavailable"
    return {"vendors_at": now, "vendors_problem": problem}


def outcome(result):
    """The state and the reason of an action after BillCraft's answer."""
    if result["outcome"] in ("done", "known"):
        return DONE, None
    if result["outcome"] == "refused":
        return FAILED, (result.get("reason") or "unavailable")[:140]
    return FAILED, result["outcome"] if result["outcome"] in ("not_allowed", "unsupported") else "unavailable"


# Values


def line(value):
    """On one line, as BillCraft compares it."""
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", value or "").split())


def letters(value):
    return "".join(filter(str.isalnum, value or "")).upper()


def value(field, values):
    """The value of a detail as BillCraft writes it in its list."""
    if field == "postal_address":
        address = values["address"]
        town = f"{address['postal_code']} {address['city']}"
        return ", ".join(filter(None, map(line, (address["street"], address["street2"], town, address["region"], address["country"]))))
    if field == "bank":
        return bank_text(values["iban"], values["bic"])
    if field == "other_banks":
        return ", ".join(sorted(bank_text(**account) for account in values["other_accounts"]))
    return line(values.get(DETAILS.get(field, field)))


def bank_text(iban, bic):
    iban, bic = letters(iban), letters(bic)
    return f"{iban} {bic}" if bic else iban


def split_bank(bank):
    iban, _, bic = bank.partition(" ")
    return iban, bic


def split_banks(banks):
    return [split_bank(bank) for bank in banks.split(", ") if bank]


def is_iban(text):
    if not re.fullmatch(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}", text):
        return False
    return int("".join(str(int(char, 36)) for char in text[4:] + text[:4])) % 97 == 1


def other_accounts(main, accounts):
    """The accounts of a supplier besides the main one, from pairs of IBAN and BIC. BillCraft only knows accounts with an IBAN."""
    found = {}
    for iban, bic in accounts:
        if is_iban(iban := letters(iban)) and iban != letters(main):
            found.setdefault(iban, letters(bic))
    return [{"iban": iban, "bic": bic} for iban, bic in sorted(found.items())][:MAX_OTHER_ACCOUNTS]


def reply(snapshot):
    """A snapshot for BillCraft. The other accounts stand beside the values, where earlier plugin versions ignore them."""
    values = dict(snapshot["values"])
    return {**snapshot, "other_accounts": values.pop("other_accounts"), "values": values}


def changes_accounts(values):
    return "iban" in values or "other_accounts" in values


def same_bic(one, other):
    """`XXX` names the head office, like a BIC with 8 characters."""
    return letters(one).removesuffix("XXX") == letters(other).removesuffix("XXX")


def update_of(found):
    """The values that a person saves in the ERP, or None if they have to enter it there."""
    if found["field"] == "postal_address":
        return {"address": found["address"]} if found["address"] else None
    if found["field"] == "bank":
        iban, bic = split_bank(found["billcraft"])
        return {"iban": iban, "bic": bic} if iban else None
    if found["field"] == "other_banks":
        # Saving only adds accounts. One that BillCraft no longer has is removed by a person in the ERP.
        known = {iban for iban, _ in split_banks(found["erp"])}
        missing = [{"iban": iban, "bic": bic} for iban, bic in split_banks(found["billcraft"]) if iban not in known]
        return {"other_accounts": missing} if missing else None
    if found["field"] not in DETAILS or found["field"] == "name" and not found["billcraft"].strip():
        return None
    return {DETAILS[found["field"]]: line(found["billcraft"])}


def is_current(stored, waiting, active):
    """Whether a person can confirm a bank account of this list. BillCraft can have withdrawn an older one."""
    return bool(stored) and active and not waiting and time.time() - json.loads(stored)["at"] < BANK_FRESH


def new_supplier(found):
    """The values of a vendor for a new supplier, and the details that are left to a person.

    Bank accounts are always left. They wait on the page until somebody has confirmed them.
    """
    values, left = {}, []
    for field, text in found["details"]:
        update = update_of({"field": field, "billcraft": text, "erp": "", "address": found["address"]}) if text.strip() else {}
        if update is None or field in ("bank", "other_banks"):
            left.append(field)
        else:
            values.update(update)
    return {**values, "name": values.get("name") or line(found["name"])}, left


def checked_update(values):
    """The changes that BillCraft sends, or None if it is anything else than the synced details."""
    if not isinstance(values, dict) or not values or set(values) - set(CHANGEABLE):
        return None
    address = values.get("address", dict.fromkeys(ADDRESS, ""))
    texts = [text for name, text in values.items() if name != "address"]
    if not isinstance(address, dict) or set(address) != set(ADDRESS):
        return None
    if any(not isinstance(text, str) or len(text) > MAX_VALUE for text in (*texts, *address.values())):
        return None
    return {name: {part: line(text) for part, text in value.items()} if name == "address" else line(value) for name, value in values.items()}


# The page


def describe(stored, problem, answered, waiting, active, requests, read):
    """The list for the page.

    `requests` are the actions of people here, latest first, with `kind`, `input`, `state`, `reason` and `at`. `read` returns the
    suppliers with these IDs, as `id`, `record`, `name`, `values` and `revision`, by the ID that was asked for.
    """
    result = {
        "state": "on", "active": active, "checked": None, "problem": problem or None, "waiting": waiting, "url": None,
        "due": active and not waiting and time.time() - (answered or 0) > FRESH, "entries": [], "vendors": [],
        "count": None, "vendor_count": None, "skipped": {"waiting": 0, "billcraft": 0}, "next": {"waiting": None, "billcraft": None},
    }  # fmt: skip
    if not stored:
        return result
    found = json.loads(stored)
    suppliers = read({item["record"] for item in found["waiting"]} | {match["id"] for item in found["billcraft"] for match in item["matches"]})
    asked, linked = pending(requests), linked_since(found, requests)
    tried = {}
    for row in requests:
        # For example a supplier that was created here, but not linked because the vendor has changed.
        if row["kind"] == LINK and row["state"] == FAILED:
            input = json.loads(row["input"])
            tried.setdefault(input["vendor"], input["record"])
    suppliers.update(read({tried[item["id"]] for item in found["billcraft"] if item["id"] in tried} - set(suppliers)))
    skipped = found["skipped"]
    result.update(
        checked=overview.moment(found["at"]), url=found["url"], count=found["waiting_count"], vendor_count=found["billcraft_count"], skipped=skipped,
        entries=[waiting_entry(item, suppliers.get(item["record"]), item["vendor"] in asked) for item in found["waiting"]],
        vendors=[
            {**{name: item[name] for name in ("id", "name", "version", "url", "details")}, "asked": item["id"] in asked,
             "matches": [{**brief(suppliers[id]), "reason": reason} for id, reason in reasons(item, tried.get(item["id"])) if id in suppliers]}
            for item in found["billcraft"] if item["id"] not in linked
        ],
        next={"waiting": following(skipped["waiting"], found["waiting"], found["waiting_count"]),
              "billcraft": following(skipped["billcraft"], found["billcraft"], found["billcraft_count"])},
    )  # fmt: skip
    return result


def reasons(found, tried):
    known = {match["id"]: match["reason"] for match in found["matches"]}
    return ({tried: "tried", **known} if tried else known).items()


def linked_since(found, requests):
    """The vendors and suppliers that BillCraft has linked or created after it had made the list."""
    return {
        subject for row in requests if row["state"] == DONE and row["at"] >= found["at"] and row["kind"] in (LINK, CREATE)
        for subject in subjects(row["kind"], json.loads(row["input"]))
    }  # fmt: skip


def following(skipped, shown, count):
    end = skipped + len(shown)
    return end if shown and end < count else None


def brief(supplier):
    return {name: supplier[name] for name in ("id", "record", "name")}


def waiting_entry(found, supplier, asked):
    details = []
    for item in found["details"]:
        # Somebody can have changed the supplier since BillCraft read it. BillCraft then compares it again.
        current = value(item["field"], supplier["values"]) if supplier and item["field"] in DETAILS else item["erp"]
        details.append({**{name: item[name] for name in ("field", "step", "billcraft", "by_hand", "name_taken")}, "erp": current,
                        "changed": current != item["erp"], "savable": update_of(item) is not None})  # fmt: skip
    return {
        **{name: found[name] for name in ("vendor", "version", "condition", "problem", "url", "changed_by")},
        "title": found["name"], "supplier": brief(supplier) if supplier else None, "label": found["label"],
        "changed_at": overview.moment(found["changed_at"]), "details": details, "asked": asked,
    }  # fmt: skip


def subjects(kind, input):
    """The vendors and suppliers that a request is about."""
    if kind == START:
        return {item["vendor"] for item in input["vendors"]}
    return {input[name] for name in ("vendor", "record") if input.get(name)}


def pending(requests):
    """The vendors and suppliers that BillCraft is working on."""
    return {subject for row in requests if row["state"] == WAITING for subject in subjects(row["kind"], json.loads(row["input"]))}


def recent(requests):
    """What became of the last actions. A waiting one is always shown."""
    since = time.time() - RECENT_FOR
    return [row for row in requests if row["state"] == WAITING or row["at"] > since][:RECENT]


def without_vendor(stored, requests, ids):
    """Which of these suppliers have no vendor as far as BillCraft's list says, with those first that resemble one."""
    found = json.loads(stored)
    known = set(found["linked"]) | linked_since(found, requests)
    similar = {item["id"]: item["matches"] for item in found["suggested"]}
    left = [id for id in ids if id not in known]
    return sorted(left, key=lambda id: id not in similar), similar


# What a person chose. None means that BillCraft has sent something else since.


def chosen_entry(stored, vendor, version):
    for item in json.loads(stored)["waiting"] if stored else ():
        if item["vendor"] == vendor and item["version"] == version:
            return item
    return None


def chosen_detail(stored, vendor, field, billcraft, erp):
    for item in json.loads(stored)["waiting"] if stored else ():
        if item["vendor"] == vendor:
            for found in item["details"]:
                if (found["field"], found["billcraft"], found["erp"]) == (field, billcraft, erp):
                    return item, found
    return None


def chosen_vendor(stored, id, version, requests):
    found = json.loads(stored) if stored else {"billcraft": []}
    for item in found["billcraft"]:
        if item["id"] == id and item["version"] == version and id not in linked_since(found, requests):
            return item
    return None
