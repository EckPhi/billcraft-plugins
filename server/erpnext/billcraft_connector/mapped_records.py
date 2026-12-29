"""Suppliers and cost centers, addressed by an ID that survives a rename."""

import base64
import uuid

import frappe
from frappe.utils import get_absolute_url

from billcraft_connector.errors import Refused

# The DocType and label field of each protocol kind.
KINDS = {
    "vendor": ("Supplier", "supplier_name"),
    "bank_account": ("Bank Account", "account_name"),
    "tag_target": ("Cost Center", "cost_center_name"),
}
PAGE = 25
# BillCraft reads four pages, so this many records are ranked.
RANKED = 4 * PAGE
# The length of a record in the cursor, see short().
SHORT = 16


def keep_id(doc, method=None):
    """Give each new record its own ID, and never let a save change it.

    Amending copies even fields that are marked as not to be copied.
    """
    stored = None if doc.is_new() else frappe.db.get_value(doc.doctype, doc.name, "billcraft_id")
    doc.billcraft_id = stored or str(uuid.uuid4())


def record_id(doctype, name):
    """The ID of a record. One that was written past Frappe's hooks gets its ID now."""
    if not name:
        return None
    if found := frappe.db.get_value(doctype, name, "billcraft_id"):
        return found
    frappe.db.sql(
        f"update `tab{doctype}` set billcraft_id = %s where name = %s and ifnull(billcraft_id, '') = ''",
        (str(uuid.uuid4()), name),
    )
    # Frappe would roll a GET back.
    frappe.local.flags.commit = True
    # Another request can have been faster. Only a locking read sees its value.
    return frappe.db.get_value(doctype, name, "billcraft_id", for_update=True)


def search(company, kind, text, cursor):
    """The best matches first. After the ranked pages, the others follow by ID.

    The cursor holds the last ID, if the pages are no longer ranked, and all records of the ranked pages.
    So a rename between two pages neither hides nor repeats a record.
    """
    doctype, label = kind_of(kind)
    filters = usable(doctype, company)
    after, shown = read_cursor(cursor) if cursor else ("", [])
    ranked = len(shown) < RANKED
    if after:
        filters.append(["billcraft_id", ">", after])
    if text:
        # get_list cannot escape wildcards, so it only decides which matches the account may see.
        columns = [label, "tax_id"] if doctype == "Supplier" else [label]
        matches = frappe.db.sql_list(
            f"select name from `tab{doctype}` where "
            + " or ".join(f"`{column}` like %(pattern)s" for column in columns),
            {"pattern": containing(text)},
        )
        # An empty name matches nothing.
        filters.append(["name", "in", matches or [""]])
    # Records that were written past Frappe's hooks need an ID first, because the cursor contains it.
    if doctype != "Bank Account":
        for name in frappe.db.sql_list(f"select name from `tab{doctype}` where ifnull(billcraft_id, '') = ''"):
            record_id(doctype, name)
    else:
        filters.append(["billcraft_id", "is", "set"])
    # The shown records can be among those that the database returns.
    found = rows(doctype, label, filters, 0 if ranked else PAGE + 1 + RANKED)
    found = [row for row in found if short(row.billcraft_id) not in shown]
    if ranked:
        found.sort(key=lambda row: closeness(text, row.label or row.name, row.get("tax_id")))
    page = found[:PAGE]
    if ranked:
        shown += [short(row.billcraft_id) for row in page]
    elif page:
        after = page[-1].billcraft_id
    return {
        "items": [summary(doctype, row) for row in page],
        "next_cursor": f"{after},{''.join(shown)}" if len(found) > PAGE else None,
    }


def read_cursor(cursor):
    """The last ID, or an empty string, and the short IDs of the records on the ranked pages."""
    after, _, shown = cursor.partition(",")
    shown = [shown[start : start + SHORT] for start in range(0, len(shown), SHORT)]
    try:
        after = after and str(uuid.UUID(after))
        valid = all(len(base64.b64decode(id, altchars=b"-_", validate=True)) == 12 for id in shown)
    except ValueError:
        valid = False
    if not valid or len(shown) not in range(PAGE, RANKED + 1, PAGE) or (after and len(shown) < RANKED):
        raise Refused(400, "The cursor is invalid.")
    return after, shown


def short(id):
    """96 of the ID's 128 bits as text. BillCraft accepts 2048 characters, too few for 100 whole IDs."""
    return base64.urlsafe_b64encode(uuid.UUID(id).bytes[:12]).decode()


def closeness(text, label, number):
    """Sorts equal values first, then those that start with the text, and then by label."""
    text, values = text.casefold(), [(value or "").casefold() for value in (label, number)]
    return text not in values, not any(value.startswith(text) for value in values), values[0]


def resolve(company, kind, ids):
    doctype, label = kind_of(kind)
    if not isinstance(ids, list) or not all(isinstance(id, str) for id in ids):
        raise Refused(400, "ids must be a list of strings.")
    filters = [*usable(doctype, company), ["billcraft_id", "in", ids or [""]]]
    return [summary(doctype, row) for row in rows(doctype, label, filters, 0)]


def name_of(company, kind, id):
    """The current name of a usable record, or None."""
    doctype, _ = kind_of(kind)
    filters = [*usable(doctype, company), ["billcraft_id", "=", id]]
    return next(iter(frappe.get_list(doctype, filters=filters, pluck="name")), None)


def supplier_of(company, id):
    """The supplier with this ID, even if it is disabled now, or None."""
    name = frappe.db.get_value("Supplier", {"billcraft_id": id})
    if not name or name in barred(company):
        return None
    frappe.has_permission("Supplier", "read", name, throw=True)
    return name


def containing(text):
    """A LIKE pattern for values that contain the literal text."""
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def kind_of(kind):
    if kind not in KINDS:
        raise Refused(400, "Unknown record kind.")
    return KINDS[kind]


def usable(doctype, company):
    """Filters for the records that an invoice of this company can use."""
    if doctype == "Cost Center":
        return [["company", "=", company], ["is_group", "=", 0], ["disabled", "=", 0]]
    if doctype == "Bank Account":
        return [["company", "=", company], ["is_company_account", "=", 1], ["disabled", "=", 0]]
    excluded = barred(company)
    return [["disabled", "=", 0], *([["name", "not in", excluded]] if excluded else [])]


def barred(company):
    """Suppliers are shared. Only internal ones are limited to the companies in their list."""
    return frappe.db.sql_list(
        """select name from tabSupplier supplier
        where is_internal_supplier = 1 and not exists (
            select 1 from `tabAllowed To Transact With`
            where parenttype = 'Supplier' and parent = supplier.name and company = %s)""",
        company,
    )


def rows(doctype, label, filters, limit):
    fields = ["name", "billcraft_id", f"{label} as label"]
    if doctype == "Supplier":
        fields.append("tax_id")
    return frappe.get_list(
        doctype, filters=filters, fields=fields, order_by="billcraft_id asc", limit_page_length=limit
    )


def summary(doctype, row):
    label = row.label or row.name
    return {
        "id": row.billcraft_id or record_id(doctype, row.name),
        "label": label,
        # The name is unique, so it tells records with the same label apart.
        "detail": row.get("tax_id") or (row.name if row.name != label else None),
        "url": url(doctype, row.name),
    }


def url(doctype, name):
    """A link on the address that BillCraft used, because it refuses any other origin."""
    scheme = frappe.get_request_header("X-Forwarded-Proto") or frappe.request.scheme
    return f"https://{frappe.request.host}{get_absolute_url(doctype, name)}" if scheme == "https" else None
