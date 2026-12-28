"""Draft purchase invoices, and what ERPNext currently holds for them."""

import hashlib
import json
import re
from datetime import date
from decimal import Decimal

import erpnext
import frappe
from erpnext.setup.utils import get_exchange_rate
from frappe.utils import cstr, flt, getdate, nowdate
from frappe.utils.pdf import pdf_contains_js

from billcraft_connector.errors import Refused
from billcraft_connector.mapped_records import name_of, record_id, url

INVOICE = "Purchase Invoice"
STATES = ("draft", "posted", "cancelled")
PAYMENT = ("payee", "iban", "bic", "reference", "remittance")
# ERPNext takes these from the supplier, but only while they are empty.
FROM_SUPPLIER = (
    "supplier_name", "tax_id", "tax_category", "language", "credit_to", "party_account_currency",
    "supplier_address", "address_display", "contact_person", "contact_display", "contact_mobile", "contact_email",
)  # fmt: skip


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def save_draft(company, draft):
    """Create or update the invoice of a draft request. Returns its ID and revision."""
    document = text(draft, "document")
    if draft["expected"] is None:
        # Not limited to the invoices that the account may see.
        if frappe.db.get_all(INVOICE, {"company": company, "billcraft_document": document}, limit=1):
            raise Refused(409, "The company already has an invoice for this document.")
        invoice = frappe.new_doc(INVOICE, company=company, billcraft_document=document)
        current = None
    else:
        expected = mapping(draft, "expected")
        invoice = own_draft(company, text(expected, "id"), document)
        current = snapshot(invoice)
        if current["revision"] != expected.get("revision"):
            raise Refused(409, "The invoice has changed.")
    fill(invoice, current, company, draft)
    invoice.save()
    keep_reviewed(invoice, draft)
    return {"id": invoice.billcraft_id, "revision": snapshot(invoice)["revision"]}


def own_draft(company, id, document):
    """The locked draft invoice of this document."""
    name = frappe.db.get_value(INVOICE, {"billcraft_id": id, "company": company})
    invoice = name and frappe.get_doc(INVOICE, name, for_update=True)
    if not invoice or invoice.docstatus != 0 or invoice.billcraft_document != document:
        raise Refused(409, "There is no such draft for this document.")
    invoice.check_permission("write")
    return invoice


def fill(invoice, current, company, draft):
    supplier = name_of(company, "vendor", text(draft, "vendor"))
    if not supplier:
        raise Refused(400, "The vendor does not exist.")
    if not isinstance(draft["tags"], list) or not all(isinstance(tag, str) for tag in draft["tags"]):
        raise Refused(400, "tags must be a list of strings.")
    tags = sorted(set(draft["tags"]))
    if len(tags) > 1:
        raise Refused(400, "ERPNext can assign the invoice to one cost center only.")
    cost_center = name_of(company, "tag_target", tags[0]) if tags else ""
    if cost_center is None:
        raise Refused(400, "The cost center does not exist.")

    if supplier != invoice.supplier:
        invoice.update(dict.fromkeys(FROM_SUPPLIER))
        invoice.title = frappe.db.get_value("Supplier", supplier, "supplier_name")
    posting_date, due_date = day(draft, "posting_date"), day(draft, "due_date")
    currency = text(mapping(draft, "total"), "currency")
    if currency != invoice.currency or not invoice.conversion_rate:
        invoice.conversion_rate = conversion_rate(company, currency, posting_date)
    invoice.update(
        {
            "supplier": supplier,
            "bill_no": text(draft, "invoice_number"),
            "bill_date": day(draft, "invoice_date", required=True),
            # Without a reviewed posting date, ERPNext uses the day on which someone submits the invoice.
            "set_posting_time": 1 if posting_date else 0,
            "posting_date": posting_date or nowdate(),
            "due_date": due_date,
            "currency": currency,
            # The payable amount must be the reviewed total.
            "disable_rounded_total": 1,
            # An empty string stops ERPNext from adding the default taxes to the total.
            "taxes_and_charges": "",
            "payment_schedule": [],
        }
    )
    if due_date:
        # Payment terms of the supplier would replace the reviewed date.
        invoice.payment_terms_template = ""
    reviewed = amounts(invoice, draft)
    if current and current["tags"] == tags and all(current[name] == reviewed[name] for name in reviewed):
        # Keep what an accountant has already entered on the lines.
        return
    if len(invoice.items) > 1:
        raise Refused(409, "The invoice was split into several lines in ERPNext.")
    set_lines(invoice, reviewed, cost_center)


def set_lines(invoice, reviewed, cost_center):
    """Write the amounts to one line, with separate taxes if their accounts are certain."""
    rows = tax_rows(invoice, reviewed)
    net = Decimal(reviewed["total"]["amount"]) - sum(amount for _, amount, _ in rows)
    if not invoice.items:
        account = frappe.get_cached_value("Company", invoice.company, "default_expense_account")
        if not account:
            raise Refused(400, "The company has no default expense account.")
        invoice.append(
            "items",
            {
                "item_name": "Supplier invoice",
                "uom": frappe.db.get_single_value("Stock Settings", "stock_uom") or "Nos",
                "conversion_factor": 1,
                "expense_account": account,
            },
        )
    invoice.items[0].update(
        {
            "qty": 1,
            "rate": float(net),
            "price_list_rate": 0,
            "discount_percentage": 0,
            "discount_amount": 0,
            # An empty string stops ERPNext from choosing the default cost center.
            "cost_center": cost_center,
        }
    )
    invoice.set("taxes", [])
    for account, amount, rate in rows:
        invoice.append(
            "taxes",
            {
                "category": "Total",
                "add_deduct_tax": "Add",
                "charge_type": "Actual",
                "account_head": account,
                "description": f"Tax {rate}%" if rate else "Tax",
                "tax_amount": float(amount),
                "cost_center": cost_center,
            },
        )


def tax_rows(invoice, reviewed):
    """Account, amount and rate of each tax. Empty if an account or an amount is not certain."""
    charged = [tax for tax in reviewed["taxes"] if not tax["amount"] or Decimal(tax["amount"]["amount"])]
    if not all(tax["amount"] for tax in charged):
        return []
    total, tax_total = Decimal(reviewed["total"]["amount"]), sum(Decimal(t["amount"]["amount"]) for t in charged)
    if reviewed["subtotal"] and Decimal(reviewed["subtotal"]["amount"]) + tax_total != total:
        return []
    accounts = tax_accounts(invoice.company)
    rows = []
    for tax in charged:
        # An account without a rate takes any rate.
        fitting = [
            account.name
            for account in accounts
            if not account.tax_rate or (tax["rate"] and flt(tax["rate"]) == account.tax_rate)
        ]
        if len(fitting) != 1:
            return []
        rows.append((fitting[0], Decimal(tax["amount"]["amount"]), tax["rate"]))
    return rows


def tax_accounts(company):
    """The accounts of the default purchase tax template, or else all tax accounts."""
    filters = {"company": company, "account_type": "Tax", "is_group": 0, "disabled": 0}
    template = frappe.db.get_value(
        "Purchase Taxes and Charges Template", {"company": company, "is_default": 1, "disabled": 0}
    )
    if template:
        heads = frappe.get_all("Purchase Taxes and Charges", {"parent": template}, pluck="account_head")
        filters["name"] = ["in", heads or [""]]
    return frappe.get_all("Account", filters, ["name", "tax_rate"])


def conversion_rate(company, currency, posting_date):
    own = erpnext.get_company_currency(company)
    if currency == own:
        return 1
    rate = frappe.db.exists("Currency", currency) and get_exchange_rate(
        currency, own, posting_date or nowdate(), "for_buying"
    )
    if not rate:
        raise Refused(400, "ERPNext has no exchange rate for this currency.")
    return rate


def keep_reviewed(invoice, draft):
    """Check the stored total, and keep the reviewed values that ERPNext has no field for."""
    reviewed = amounts(invoice, draft)
    if money(invoice, "grand_total") != reviewed["total"] or flt(invoice.rounded_total):
        raise Refused(400, "ERPNext would store another total.")
    period = draft["service_period"]
    if period is not None:
        period = {name: cstr(day(mapping(draft, "service_period"), name, required=True)) for name in ("from", "through")}
        if period["from"] > period["through"]:
            raise Refused(400, "The service period ends before it starts.")
    payment = draft["payment"]
    if payment is not None:
        payment = {name: mapping(draft, "payment").get(name) for name in PAYMENT}
        if not all(value is None or isinstance(value, str) for value in payment.values()):
            raise Refused(400, "Payment details must be strings.")
    kept = {
        "service_period": period,
        "payment": payment,
        "subtotal": reviewed["subtotal"],
        "taxes": reviewed["taxes"],
        # The reviewed subtotal and taxes hold as long as ERPNext has these amounts.
        "applies_to": erp_amounts(invoice),
    }
    invoice.db_set("billcraft_reviewed", json.dumps(kept, indent=1), update_modified=False)


def erp_amounts(invoice):
    """The total, subtotal and taxes that ERPNext holds."""
    taxes = []
    for row in invoice.taxes:
        if row.category == "Valuation":
            continue
        amount = money(invoice, "tax_amount", row)
        if row.add_deduct_tax == "Deduct" and Decimal(amount["amount"]):
            amount["amount"] = str(-Decimal(amount["amount"]))
        rate = f"{Decimal(str(row.rate)).normalize():f}" if flt(row.rate) > 0 else None
        taxes.append({"rate": rate, "taxable": None, "amount": amount})
    return {"total": money(invoice, "grand_total"), "subtotal": money(invoice, "net_total"), "taxes": taxes}


def snapshot(invoice):
    """The invoice as ERPNext holds it now, in the form of the protocol."""
    reviewed = json.loads(invoice.billcraft_reviewed or "{}")
    current = erp_amounts(invoice)
    if reviewed.get("applies_to") == current:
        current.update(subtotal=reviewed["subtotal"], taxes=reviewed["taxes"])
    cost_centers = {row.cost_center for row in invoice.items if row.cost_center}
    # ERPNext moves this date to today on each save until someone fixes it or submits the invoice.
    open_date = invoice.docstatus == 0 and not invoice.set_posting_time
    values = {
        "id": record_id(INVOICE, invoice.name),
        "state": STATES[invoice.docstatus],
        "document": invoice.billcraft_document or None,
        "vendor": record_id("Supplier", invoice.supplier),
        "tags": sorted(record_id("Cost Center", name) for name in cost_centers),
        "invoice_number": invoice.bill_no or None,
        "invoice_date": iso(invoice.bill_date),
        "posting_date": None if open_date else iso(invoice.posting_date),
        "due_date": iso(invoice.due_date),
        "service_period": reviewed.get("service_period"),
        "payment": reviewed.get("payment"),
        **current,
    }
    return {
        **values,
        "revision": digest(values),
        "url": url(INVOICE, invoice.name),
        "attachments": attachments(invoice),
    }


def read(company, id):
    frappe.has_permission(INVOICE, "read", throw=True)
    name = id and frappe.db.get_value(INVOICE, {"billcraft_id": id, "company": company})
    if not name:
        return None
    invoice = frappe.get_doc(INVOICE, name)
    invoice.check_permission("read")
    return snapshot(invoice)


def find(company, document, number, vendor):
    """Invoices with this document ID, and then those with this number, newest first."""
    found = {}
    fields = ["name", "billcraft_document", "bill_no"]
    # MariaDB ignores more differences than the protocol, such as accents, so compare again here.
    for row in listed({"company": company, "billcraft_document": document}, fields) if document else []:
        if row.billcraft_document == document:
            found[row.name] = "document"
    number = number.strip().lower()
    filters = {"company": company}
    if vendor:
        filters["supplier"] = name_of(company, "vendor", vendor)
    if number and filters.get("supplier", True):
        # MariaDB ignores spaces only at the end.
        spaced = [["bill_no", "=", number], ["bill_no", "like", f"% {number}"], ["bill_no", "like", f"% {number} %"]]
        for row in listed(filters, fields, spaced):
            if row.bill_no.strip().lower() == number:
                found.setdefault(row.name, "invoice_number")
    return [
        {"basis": basis, "invoice": snapshot(frappe.get_doc(INVOICE, name))}
        for name, basis in list(found.items())[:50]
    ]


def listed(filters, fields, or_filters=None):
    return frappe.get_list(
        INVOICE, filters=filters, or_filters=or_filters, fields=fields, order_by="creation desc", limit_page_length=0
    )


def attach(company, document, id, file_name, content):
    invoice = own_draft(company, id, document)
    sha256 = hashlib.sha256(content).hexdigest()
    for attachment in attachments(invoice):
        if attachment["sha256"] == sha256:
            return attachment
    check_pdf(content)
    # The limits of the database and of file systems are in characters and bytes.
    stem = re.sub(r"[/\\\x00-\x1f]", "_", re.sub(r"\.pdf$", "", file_name, flags=re.IGNORECASE))
    file = frappe.get_doc(
        {
            "doctype": "File",
            "file_name": (stem.encode()[:120].decode(errors="ignore") or "invoice") + ".pdf",
            "attached_to_doctype": INVOICE,
            "attached_to_name": invoice.name,
            "is_private": 1,
            "content": content,
        }
    ).insert()
    return {"id": file.name, "sha256": sha256}


def check_pdf(content):
    """Frappe refuses PDFs with scripts, and fails if it cannot read one to look for them."""
    try:
        unsafe = pdf_contains_js(content)
    except Exception:
        raise Refused(400, "ERPNext cannot read this PDF.")
    if unsafe:
        raise Refused(400, "ERPNext does not accept PDFs with scripts.")


def attachments(invoice):
    """The files of the invoice with their digests. ERPNext itself only keeps an MD5."""
    names = frappe.get_all(
        "File",
        {"attached_to_doctype": INVOICE, "attached_to_name": invoice.name, "is_folder": 0},
        order_by="creation asc, name asc",
        pluck="name",
    )
    found = []
    for file in (frappe.get_doc("File", name) for name in names):
        if file.is_remote_file or not file.exists_on_disk():
            continue
        with open(file.get_full_path(), "rb") as content:
            found.append({"id": file.name, "sha256": hashlib.sha256(content.read()).hexdigest()})
    return found


def amounts(invoice, draft):
    """The reviewed amounts with the digits of the currency."""
    currency, digits = mapping(draft, "total").get("currency"), invoice.precision("grand_total")

    def exact(owner, name):
        value = owner.get(name)
        if value is None and name != "total":
            return None
        value = mapping(owner, name)
        given = value.get("amount")
        if not isinstance(given, str) or not re.fullmatch(r"-?\d{1,12}(\.\d+)?", given, re.ASCII):
            raise Refused(400, f"{name} is not a decimal amount.")
        if value.get("currency") != currency:
            raise Refused(400, "All amounts must have the same currency.")
        amount = Decimal(given)
        if amount != round(amount, digits):
            raise Refused(400, f"{name} has more digits than the currency.")
        return {"amount": f"{amount:.{digits}f}", "currency": currency, "scale": digits}

    if not isinstance(draft["taxes"], list) or not all(isinstance(tax, dict) for tax in draft["taxes"]):
        raise Refused(400, "taxes must be a list of objects.")
    taxes = []
    for tax in draft["taxes"]:
        rate = tax.get("rate")
        if rate is not None and not (isinstance(rate, str) and re.fullmatch(r"\d{1,3}(\.\d+)?", rate, re.ASCII)):
            raise Refused(400, "A tax rate is not a decimal number.")
        taxes.append({"rate": rate, "taxable": exact(tax, "taxable"), "amount": exact(tax, "amount")})
    return {"total": exact(draft, "total"), "subtotal": exact(draft, "subtotal"), "taxes": taxes}


def money(invoice, field, row=None):
    """A stored amount. Frappe reads decimals as floats, whose shortest form is exact at these sizes."""
    digits = invoice.precision("grand_total")
    amount = round(Decimal(str((row or invoice).get(field) or 0)), digits)
    return {"amount": f"{amount:.{digits}f}", "currency": invoice.currency, "scale": digits}


def iso(value):
    return str(getdate(value)) if value else None


def mapping(owner, name):
    if not isinstance(owner.get(name), dict):
        raise Refused(400, f"{name} must be an object.")
    return owner[name]


def text(owner, name):
    value = owner.get(name)
    if not isinstance(value, str) or not value.strip():
        raise Refused(400, f"{name} is missing.")
    return value


def day(owner, name, required=False):
    value = owner.get(name)
    if value is None and not required:
        return None
    try:
        if len(value) != 10:
            raise ValueError
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise Refused(400, f"{name} is not a date.")
