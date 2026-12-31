"""Runs in the ERPNext container, as the administrator of the disposable site."""

import base64
import hashlib
import json
import os
import sys

import frappe
from frappe.permissions import add_permission, add_user_permission, update_permission_property
from frappe.utils import getdate

SITE = "127.0.0.1"
COMPANY, OTHER_COMPANY = "Example Company", "Other Company"
# The tests use fixed dates in this year.
FIXTURE_YEAR = 2026
# The permissions that the README lists.
ROLE = "BillCraft Service"
PERMISSIONS = {
    "Company": ["read"],
    "Supplier": ["read"],
    "Cost Center": ["read"],
    "Account": ["select"],
    "Purchase Invoice": ["read", "write", "create"],
    "Bank Account": ["read"],
    "Bank Transaction": ["read"],
    "Payment Entry": ["read"],
    "Payment Ledger Entry": ["read"],
    "BillCraft Connection": ["read", "write"],
}


def seed():
    from erpnext.setup.setup_wizard.setup_wizard import setup_complete

    year = getdate().year
    setup_complete(
        frappe._dict(
            company_name=COMPANY,
            company_abbr="EX",
            country="Austria",
            currency="EUR",
            timezone="Europe/Vienna",
            chart_of_accounts="Standard",
            fy_start_date=f"{year}-01-01",
            fy_end_date=f"{year}-12-31",
            language="English",
        )
    )
    frappe.db.set_single_value("System Settings", "setup_complete", 1)
    if year != FIXTURE_YEAR:
        dates = {"year_start_date": f"{FIXTURE_YEAR}-01-01", "year_end_date": f"{FIXTURE_YEAR}-12-31"}
        insert("Fiscal Year", year=str(FIXTURE_YEAR), **dates)
    insert("Company", company_name=OTHER_COMPANY, abbr="OT", country="Austria", default_currency="EUR")
    for company in (COMPANY, OTHER_COMPANY):
        accounts = {"company": company, "is_group": 0}
        frappe.db.set_value(
            "Company",
            company,
            "default_expense_account",
            frappe.db.get_value("Account", {**accounts, "root_type": "Expense", "account_name": "Miscellaneous Expenses"}),
        )
    for number in range(30):
        supplier(f"Supplier {number:02}")
    internal = supplier(
        "Internal Supplier",
        is_internal_supplier=1,
        represents_company=COMPANY,
        companies=[{"company": OTHER_COMPANY}],
    )
    root = frappe.db.get_value("Cost Center", {"company": COMPANY, "is_group": 1})
    tag, other_tag = (
        insert("Cost Center", cost_center_name=name, parent_cost_center=root, company=COMPANY)
        for name in ("House A", "House B")
    )

    insert("Role", role_name=ROLE)
    insert("Role", role_name="BillCraft Reader")
    for doctype, rights in PERMISSIONS.items():
        add_permission(doctype, "BillCraft Reader")
        add_permission(doctype, ROLE)
        for right in {"read", *rights}:
            update_permission_property(doctype, ROLE, 0, right, int(right in rights))
    settings = {
        "authorization": account("billcraft@example.com", ROLE),
        "company": COMPANY,
        "vendor": supplier("Example & Co", tax_id="ATU00000000").billcraft_id,
        "other_vendor": supplier("Another Vendor").billcraft_id,
        "tag": tag.billcraft_id,
        "other_tag": other_tag.billcraft_id,
        "currency": "EUR",
        "other_company": OTHER_COMPANY,
        "other_company_vendor": internal.billcraft_id,
        "readonly_authorization": account("reader@example.com", "BillCraft Reader"),
    }
    frappe.db.commit()
    return settings


def insert(doctype, **values):
    return frappe.get_doc({"doctype": doctype, **values}).insert()


def supplier(name, **values):
    return insert("Supplier", supplier_name=name, **values)


def account(email, role):
    """Create a user who can only use the first company. Returns the Authorization header."""
    user = insert("User", email=email, first_name=role, send_welcome_email=0, roles=[{"role": role}])
    secret = frappe.generate_hash(length=15)
    user.api_key, user.api_secret = frappe.generate_hash(length=15), secret
    user.save()
    add_user_permission("Company", COMPANY, email)
    return f"token {user.api_key}:{secret}"


def post(id):
    invoice = frappe.get_doc("Purchase Invoice", {"billcraft_id": id})
    for item in invoice.items:
        # ERPNext only posts expenses with a cost center. Without a tag, a person has to choose it.
        item.cost_center = item.cost_center or frappe.db.get_value("Company", invoice.company, "cost_center")
    invoice.submit()
    frappe.db.commit()


def edit(id, due_date):
    invoice = frappe.get_doc("Purchase Invoice", {"billcraft_id": id})
    invoice.update({"due_date": due_date, "payment_schedule": []})
    invoice.save()
    frappe.db.commit()


def cancel(id):
    frappe.get_doc("Purchase Invoice", {"billcraft_id": id}).cancel()
    frappe.db.commit()


def delete(id):
    frappe.delete_doc("Purchase Invoice", frappe.db.get_value("Purchase Invoice", {"billcraft_id": id}))
    frappe.db.commit()


def rename_vendor(id, label):
    doc = frappe.get_doc("Supplier", {"billcraft_id": id})
    doc.supplier_name = label
    doc.save()
    frappe.rename_doc("Supplier", doc.name, label)
    frappe.db.commit()



def create_bank_account(company, name, currency="EUR"):
    parent = frappe.db.get_value("Account", {"company": company, "root_type": "Asset", "is_group": 1})
    ledger = insert("Account", account_name=name, company=company, parent_account=parent,
                    account_type="Bank", account_currency=currency).name
    bank = "Example Test Bank"
    if not frappe.db.exists("Bank", bank):
        insert("Bank", bank_name=bank)
    return insert("Bank Account", account_name=name, bank=bank, company=company,
                  is_company_account=1, account=ledger)


def bank_payment(id, date):
    from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

    invoice = frappe.get_doc("Purchase Invoice", {"billcraft_id": id})
    account = create_bank_account(invoice.company, f"BillCraft Test Bank {id[:12]}")
    payment = get_payment_entry("Purchase Invoice", invoice.name, bank_account=account.account)
    payment.reference_no = f"BillCraft {id}"
    payment.reference_date = date
    payment.insert().submit()
    booking = insert("Bank Transaction", bank_account=account.name, date=date, currency=invoice.currency,
                     description="BillCraft test payment",
                     # The supplier pays a credit note back.
                     **{"deposit" if invoice.is_return else "withdrawal": payment.paid_amount})
    booking.submit()
    booking.append("payment_entries", {"payment_document": "Payment Entry", "payment_entry": payment.name,
                                       "allocated_amount": 0})
    booking.save()
    frappe.db.commit()
    return {"account": account.billcraft_id, "booking": booking.billcraft_id}


def bank_undo(id):
    booking = frappe.get_doc("Bank Transaction", {"billcraft_id": id})
    booking.remove_payment_entries()
    frappe.db.commit()


def upload(company, file_name, content):
    """Without an address, BillCraft fetches the file."""
    from billcraft_connector import purchase_invoices, uploads

    if not frappe.db.exists("BillCraft Routing", {"company": company}):
        insert("BillCraft Routing", company=company, enabled=1)
    content = base64.b64decode(content)
    doc = insert("BillCraft Upload", company=company, file_name=file_name, status="Not Sent",
                 sha256=hashlib.sha256(content).hexdigest())
    purchase_invoices.store_file("BillCraft Upload", doc.name, doc.file_name, content, ignore_permissions=True)
    uploads.send(doc, content)
    frappe.db.commit()
    return {"upload": doc.name}


def upload_state(name):
    doc = frappe.get_doc("BillCraft Upload", name)
    return {"accepted": doc.status == "Accepted", "document": doc.document}


def root():
    """A connection that sees the transactions of all others."""
    from frappe.database import get_db

    return get_db(host="db", user="root", password="disposable", port=3306)


def connect():
    os.chdir("/home/frappe/frappe-bench/sites")
    frappe.init(SITE)
    frappe.connect()
    frappe.set_user("Administrator")


if __name__ == "__main__":
    connect()
    action, *values = sys.argv[1:]
    actions = [seed, post, edit, cancel, delete, rename_vendor, bank_payment, bank_undo, upload, upload_state]
    result = {function.__name__: function for function in actions}[action](*values)
    if result:
        # The last line, because ERPNext prints while it sets up.
        print("\n" + json.dumps(result))
