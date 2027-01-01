"""The suppliers of ERPNext for the vendor sync, with their primary address, contact and bank account.

ERPNext keeps these as records of their own. An update changes the record that the supplier has, and only creates one if
there is none. So nothing exists twice afterwards.
"""

import re
from datetime import timezone
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import get_datetime, get_fullname, get_system_timezone

from billcraft_connector import live, mapped_records, overview, purchase_invoices, vendors
from billcraft_connector.errors import Refused

SUPPLIER, ADDRESS, CONTACT, ACCOUNT = "Supplier", "Address", "Contact", "Bank Account"
ALIAS = "BillCraft Supplier Alias"
# BillCraft reads up to 100 pages.
PAGE, MAX_READ = 100, 50
# Where the bank code stands in an IBAN. Others usually have it in the first four places.
BANK_CODES = {"AT": (4, 9), "DE": (4, 12), "CH": (4, 9), "LI": (4, 9), "IT": (5, 15), "FR": (4, 14), "ES": (4, 12)}


# Reading


def find(company, id):
    """The supplier with this ID, or the one into which it was merged. None if there is none that the company can use."""
    supplier = frappe.db.get_value(SUPPLIER, {"billcraft_id": id})
    if not supplier and (target := frappe.db.get_value(ALIAS, id, "supplier")):
        supplier = frappe.db.get_value(SUPPLIER, {"billcraft_id": target})
    return None if not supplier or supplier in mapped_records.barred(company) else supplier


def linked(doctype, supplier):
    """The addresses or contacts of a supplier, the preferred one first."""
    preferred = "is_primary_address" if doctype == ADDRESS else "is_primary_contact"
    usable = "and doc.disabled = 0" if doctype == ADDRESS else ""
    return frappe.db.sql_list(
        f"""select doc.name from `tab{doctype}` doc join `tabDynamic Link` link on link.parent = doc.name
        where link.parenttype = %s and link.link_doctype = 'Supplier' and link.link_name = %s {usable}
        order by doc.{preferred} desc, doc.creation, doc.name""",
        (doctype, supplier),
    )


def primary(doctype, supplier):
    """The name of the address or contact that BillCraft gets."""
    chosen = supplier.get("supplier_primary_address" if doctype == ADDRESS else "supplier_primary_contact")
    if chosen and frappe.db.exists(doctype, chosen):
        return chosen
    return next(iter(linked(doctype, supplier.name)), None)


def accounts(supplier, **filters):
    """The bank accounts of a supplier, the default one first. BillCraft only knows accounts with an IBAN, so others come last."""
    found = frappe.get_all(
        ACCOUNT, {"party_type": SUPPLIER, "party": supplier, "is_company_account": 0, **filters},
        ["name", "iban", "bank", "disabled", "is_default", "modified", "modified_by"], order_by="is_default desc, creation, name",
    )  # fmt: skip
    return sorted(found, key=lambda row: not vendors.is_iban(vendors.letters(row.iban)))


def snapshot(name):
    """A supplier as BillCraft gets it."""
    supplier = frappe.db.get_value(
        SUPPLIER, name, ["name", "supplier_name", "tax_id", "website", "disabled", "supplier_primary_address", "supplier_primary_contact",
                         "modified", "modified_by"], as_dict=True)  # fmt: skip
    address = contact = None
    if found := primary(ADDRESS, supplier):
        address = frappe.db.get_value(
            ADDRESS, found, ["name", "address_line1", "address_line2", "pincode", "city", "state", "country", "modified", "modified_by"], as_dict=True)  # fmt: skip
    if found := primary(CONTACT, supplier):
        contact = frappe.db.get_value(CONTACT, found, ["name", "email_id", "modified", "modified_by"], as_dict=True)
    usable = accounts(name, disabled=0)
    account = usable[0] if usable else None
    bics = dict(frappe.get_all("Bank", {"name": ["in", [row.bank for row in usable]]}, ["name", "swift_number"], as_list=True)) if usable else {}
    values = {
        "name": supplier.supplier_name or name,
        "vat_id": supplier.tax_id or "",
        "email": contact and contact.email_id or "",
        "website": supplier.website or "",
        "address": {
            "street": address.address_line1 or "", "street2": address.address_line2 or "", "postal_code": address.pincode or "",
            "city": address.city or "", "region": address.state or "", "country": country_code(address.country),
        } if address else dict.fromkeys(vendors.ADDRESS, ""),
        "iban": vendors.letters(account.iban) if account else "",
        "bic": vendors.letters(bics.get(account.bank)) if account else "",
        "other_accounts": vendors.other_accounts(account.iban if account else "", [(row.iban, bics.get(row.bank)) for row in usable]),
    }  # fmt: skip
    last = max((row for row in (supplier, address, contact, *usable) if row), key=lambda row: get_datetime(row.modified))
    active = not supplier.disabled
    records = [row.name if row else None for row in (address, contact, account)]
    return {
        "id": mapped_records.record_id(SUPPLIER, name),
        "revision": purchase_invoices.digest([values, active, records]),
        "active": active,
        "values": values,
        "changed_at": moment(last.modified),
        # BillCraft knows its own changes.
        "changed_by": None if last.modified_by == frappe.session.user else get_fullname(last.modified_by),
        "url": mapped_records.url(SUPPLIER, name),
    }


def moment(value):
    local = get_datetime(value).replace(tzinfo=ZoneInfo(get_system_timezone()))
    return overview.moment(local.astimezone(timezone.utc).timestamp())


def country_code(country):
    return (country and frappe.db.get_value("Country", country, "code") or "").upper()


def may_read():
    for doctype in (SUPPLIER, ADDRESS, CONTACT, ACCOUNT):
        frappe.has_permission(doctype, "read", throw=True)


def read(company, ids):
    if not isinstance(ids, list) or len(ids) > MAX_READ or not all(isinstance(id, str) for id in ids):
        raise Refused(400, "ids is invalid.")
    may_read()
    found = {id: find(company, id) for id in ids}
    for name in filter(None, found.values()):
        # Otherwise, BillCraft would take a supplier that its account cannot see for a deleted one.
        frappe.has_permission(SUPPLIER, "read", name, throw=True)
    return [{"requested": id, "vendor": vendors.reply(snapshot(name)) if name else None} for id, name in found.items()]


def every(company, cursor):
    """All suppliers that the company can use, in pages."""
    may_read()
    for name in frappe.db.sql_list("select name from tabSupplier where ifnull(billcraft_id, '') = ''"):
        mapped_records.record_id(SUPPLIER, name)
    filters = [*mapped_records.usable(SUPPLIER, company), ["billcraft_id", ">", cursor or ""]]
    rows = frappe.get_list(SUPPLIER, filters=filters, fields=["name", "billcraft_id"], order_by="billcraft_id asc", limit_page_length=PAGE + 1)
    return {
        "items": [vendors.reply(snapshot(row.name)) for row in rows[:PAGE]],
        "next_cursor": rows[PAGE - 1].billcraft_id if len(rows) > PAGE else None,
    }


# Changing


def update(company, expected, values):
    """What BillCraft changes. Returns the supplier as it is afterwards."""
    values = vendors.checked_update(values)
    if values is None or not isinstance(expected, dict) or not isinstance(expected.get("id"), str):
        raise Refused(400, "expected or values is invalid. Only the synced details can be changed.")
    if not live.accepts(company, vendors.FIND):
        raise Refused(403, "The vendor sync is not turned on in BillCraft.")
    name = find(company, expected["id"])
    if not name:
        raise Refused(409, "The supplier no longer exists.")
    frappe.has_permission(SUPPLIER, "write", name, throw=True)
    frappe.db.rollback()
    lock(name)
    if snapshot(name)["revision"] != expected.get("revision"):
        raise Refused(409, "The supplier has changed.")
    # BillCraft gets the result with the reply, so it needs no notice.
    frappe.flags.billcraft_vendor = company
    try:
        save(name, values)
    finally:
        frappe.flags.billcraft_vendor = None
    return vendors.reply(snapshot(name))


def lock(name):
    """One change at a time. This must come first in a transaction, because MariaDB hides later commits of others."""
    frappe.db.sql("select name from tabSupplier where name = %s for update", name)


def save(name, values):
    """Store values with the rights of the user. Every record goes through ERPNext's own checks."""
    # Copies of the records, because another request can have changed them.
    supplier = frappe.get_doc(SUPPLIER, name)
    if "address" in values:
        save_address(supplier, values["address"])
    if "email" in values:
        save_email(supplier, values["email"])
    for field, column, too_long in (
        ("name", "supplier_name", _("The name of the supplier is too long for ERPNext.")),
        ("vat_id", "tax_id", _("The VAT ID of the supplier is too long for ERPNext.")),
        ("website", "website", _("The website of the supplier is too long for ERPNext.")),
    ):
        if field in values:
            if len(values[field]) > 140:
                raise Refused(400, too_long)
            supplier.set(column, values[field])
    supplier.save()
    if "iban" in values:
        save_account(supplier, values["iban"], values["bic"])
    for account in values.get("other_accounts", ()):
        add_account(supplier, account["iban"], account["bic"])


def shared_with(doc, supplier):
    """Another party with the same address or contact. A change would also change that one."""
    for link in doc.links:
        if (link.link_doctype, link.link_name) != (SUPPLIER, supplier):
            return f"{_(link.link_doctype)} {link.link_title or link.link_name}"
    return None


def save_address(supplier, address):
    if not any(address[part] for part in vendors.ADDRESS):
        raise Refused(400, _("ERPNext does not delete an address. Remove it in the supplier."))
    name = primary(ADDRESS, supplier)
    doc = frappe.get_doc(ADDRESS, name) if name else frappe.get_doc({
        "doctype": ADDRESS, "address_type": "Billing", "address_title": supplier.supplier_name, "is_primary_address": 1,
        "country": supplier.country or frappe.db.get_single_value("System Settings", "country"),
        "links": [{"link_doctype": SUPPLIER, "link_name": supplier.name}],
    })  # fmt: skip
    if other := shared_with(doc, supplier.name):
        raise Refused(400, _("This address also belongs to {0}. Change it in ERPNext.").format(other))
    doc.update({"address_line1": address["street"], "address_line2": address["street2"], "pincode": address["postal_code"], "city": address["city"]})
    # ERPNext keeps these if BillCraft does not know them.
    if address["region"]:
        doc.state = address["region"]
    if address["country"]:
        country = frappe.db.get_value("Country", {"code": address["country"].lower()})
        if not country:
            raise Refused(400, _("ERPNext does not have the country {0}.").format(address["country"]))
        doc.country = country
    doc.save()
    supplier.supplier_primary_address = doc.name
    # ERPNext only renders another address again.
    supplier.primary_address = doc.get_display()


def save_email(supplier, email):
    name = primary(CONTACT, supplier)
    if not name and not email:
        return
    doc = frappe.get_doc(CONTACT, name) if name else frappe.get_doc({
        "doctype": CONTACT, "first_name": supplier.supplier_name, "is_primary_contact": 1,
        "links": [{"link_doctype": SUPPLIER, "link_name": supplier.name}],
    })  # fmt: skip
    if other := shared_with(doc, supplier.name):
        raise Refused(400, _("This contact also belongs to {0}. Change it in ERPNext.").format(other))
    current = next((row for row in doc.email_ids if row.is_primary), None)
    if not email:
        left = [row for row in doc.email_ids if row is not current]
        if left and current:
            # ERPNext would use one of them instead.
            raise Refused(400, _("The contact has more email addresses. Remove them in ERPNext."))
        doc.set("email_ids", left)
    else:
        wanted = next((row for row in doc.email_ids if row.email_id.lower() == email.lower()), current) or doc.append("email_ids", {})
        wanted.email_id = email
        for row in doc.email_ids:
            row.is_primary = int(row is wanted)
    doc.save()
    supplier.supplier_primary_contact = doc.name
    supplier.email_id = doc.email_id


def save_account(supplier, iban, bic):
    """Make this the bank account of the supplier. Only a person does this, after the comparison with the previous one."""
    if not iban:
        frappe.throw(_("Disable the bank account of the supplier in ERPNext to remove it."))
    known = accounts(supplier.name)
    if found := account_with(known, iban):
        doc = frappe.get_doc(ACCOUNT, found.name)
        current = frappe.db.get_value("Bank", doc.bank, "swift_number")
        if bic and current and not vendors.same_bic(current, bic):
            doc.bank = bank_of(iban, bic)
    else:
        doc = new_account(supplier, iban, bic)
    doc.is_default = 1
    doc.save()
    # ERPNext itself only does this for accounts of the same company.
    for row in known:
        if row.is_default and row.name != doc.name:
            frappe.has_permission(ACCOUNT, "write", row.name, throw=True)
            frappe.db.set_value(ACCOUNT, row.name, "is_default", 0)


def add_account(supplier, iban, bic):
    """Add a bank account that the supplier also uses. The default one stays. Only a person does this."""
    if not account_with(accounts(supplier.name), iban):
        new_account(supplier, iban, bic).insert()


def account_with(known, iban):
    found = next((row for row in known if vendors.letters(row.iban) == iban), None)
    if found and found.disabled:
        # Somebody had a reason for this.
        raise Refused(400, _("This bank account is disabled in ERPNext. Enable it there first if it is right."))
    return found


def new_account(supplier, iban, bic):
    bank = bank_of(iban, bic)
    title = supplier.supplier_name[:100]
    # ERPNext names the account after both.
    taken = frappe.db.exists(ACCOUNT, f"{title} - {bank}")
    return frappe.get_doc({
        "doctype": ACCOUNT, "account_name": f"{title} {iban[-6:]}" if taken else title, "bank": bank, "iban": iban, "party_type": SUPPLIER,
        "party": supplier.name})  # fmt: skip


def bank_of(iban, bic):
    """ERPNext needs a bank for every account. A person without the right to create one gets a text."""
    found, title = find_bank(iban, bic)
    if found:
        return found
    if not frappe.has_permission("Bank", "create"):
        frappe.throw(_("ERPNext does not have the bank {0} yet. Ask somebody with the right to create banks to add it.").format(title))
    return frappe.get_doc({"doctype": "Bank", "bank_name": title, "swift_number": bic or None}).insert().name


def find_bank(iban, bic):
    """The bank of an account if ERPNext has it, and the name for a new one."""
    if bic:
        short = bic.removesuffix("XXX") if len(bic) == 11 else bic
        found = frappe.get_all("Bank", {"swift_number": ["in", [short, f"{short}XXX"]]}, pluck="name", order_by="creation", limit_page_length=1)
        title = bic
    else:
        start, end = BANK_CODES.get(iban[:2], (4, 8))
        # Accounts with the same bank code are at the same bank.
        found = [
            row.bank for row in frappe.get_all(ACCOUNT, {"iban": ["like", f"{iban[:2]}%"]}, ["iban", "bank"], order_by="creation")
            if vendors.letters(row.iban)[start:end] == iban[start:end]
        ]  # fmt: skip
        title = f"{iban[:2]} {iban[start:end]}"
    return found[0] if found else frappe.db.exists("Bank", title), title


def create(details):
    """A new supplier with the rights of the user."""
    supplier = frappe.get_doc({"doctype": SUPPLIER, "supplier_name": details["name"], "supplier_type": "Company"}).insert()
    if rest := {name: value for name, value in details.items() if name != "name"}:
        save(supplier.name, rest)
    return supplier.name


# Events


def note(*suppliers):
    """Tell BillCraft that something changed in these suppliers. This never keeps anybody from saving."""
    try:
        followers = [row.company for row in frappe.get_all(live.CONNECTION, {"epoch": ["is", "set"]}, ["company", "accepts"])
                     if vendors.FIND in (row.accepts or "").split() and row.company != frappe.flags.billcraft_vendor]  # fmt: skip
        for supplier in dict.fromkeys(filter(None, suppliers)) if followers else ():
            id = frappe.db.get_value(SUPPLIER, supplier, "billcraft_id")
            for company in followers if id else ():
                # Always a new row, see changes.py.
                frappe.get_doc({"doctype": live.CHANGE, "company": company, "vendor": id}).db_insert()
    except frappe.QueryDeadlockError:
        # MariaDB has undone everything, so nothing would be saved.
        raise
    except Exception:
        frappe.logger("billcraft").warning("Could not note a change for BillCraft", exc_info=True)


def supplier_changed(supplier, method=None):
    note(supplier.name)


def party_changed(doc, method=None):
    """An address or a contact."""
    before = doc.get_doc_before_save()
    links = [*doc.links, *(before.links if before else ())]
    note(*(link.link_name for link in links if link.link_doctype == SUPPLIER))


def account_changed(account, method=None):
    note(*(doc.party for doc in (account, account.get_doc_before_save()) if doc and doc.party_type == SUPPLIER))


def before_rename(supplier, method, old, new, merge=False):
    """BillCraft still asks for a supplier that was merged into another one."""
    if not merge:
        return
    previous, target = (mapped_records.record_id(SUPPLIER, name) for name in (old, new))
    for alias in frappe.get_all(ALIAS, {"supplier": previous}, pluck="name"):
        frappe.db.set_value(ALIAS, alias, "supplier", target)
    frappe.get_doc({"doctype": ALIAS, "supplier": target}).insert(ignore_permissions=True, set_name=previous)
    note(old, new)


def renamed(supplier, method, old, new, merge=False):
    # ERPNext can also change the name that people see.
    note(new)
