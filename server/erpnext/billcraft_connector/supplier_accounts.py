"""The accounts that people choose on a supplier for drafts from BillCraft."""

import frappe
from frappe import _

from billcraft_connector.errors import Refused

TABLE = "BillCraft Supplier Account"
FIELDS = ("invoice_account", "credit_note_account")


def chosen(company, supplier, is_return):
    """The account for invoices or credit notes of the supplier, or None."""
    return supplier and frappe.db.get_value(
        TABLE, {"parenttype": "Supplier", "parent": supplier, "company": company}, FIELDS[bool(is_return)]
    )


def account_for(company, supplier, is_return):
    """The account for the line of a draft: the one of the supplier, or else the default one of the company."""
    account = chosen(company, supplier, is_return)
    if account:
        if frappe.db.get_value("Account", account, "disabled"):
            # The default account could be wrong without anybody noticing.
            raise Refused(400, "The account of the supplier is disabled.")
        return account
    account = default(company)
    if not account:
        raise Refused(400, "The company has no default expense account.")
    return account


def default(company):
    return frappe.get_cached_value("Company", company, "default_expense_account")


def validate(supplier, method=None):
    """Refuse accounts that no draft could use. Rows that stay the same must not prevent other changes."""
    before = supplier.get_doc_before_save()
    known = {values(row) for row in before.get("billcraft_accounts") or []} if before else set()
    rows = supplier.get("billcraft_accounts") or []
    companies = [row.company for row in rows]
    for row in rows:
        if values(row) in known and companies.count(row.company) == 1:
            continue
        if companies.count(row.company) > 1:
            frappe.throw(_("Accounts for drafts from BillCraft: {0} has more than one row.").format(row.company))
        for field in FIELDS:
            account = row.get(field)
            if not account:
                continue
            found = frappe.db.get_value("Account", account, ["company", "is_group", "account_type"], as_dict=True)
            if found.company != row.company or found.is_group or found.account_type in ("Payable", "Receivable"):
                frappe.throw(_("Drafts from BillCraft cannot use the account {0} in {1}.").format(account, row.company))


def values(row):
    return (row.company, *(row.get(field) or None for field in FIELDS))


def company_deleted(company, method=None):
    """ERPNext removes its own accounts of the suppliers too. The rows would prevent deleting the company."""
    frappe.db.delete(TABLE, {"company": company.name})
