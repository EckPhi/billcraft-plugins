"""Draft purchase invoices, and what ERPNext currently holds for them."""

import functools
import hashlib
import json
import re
import uuid
from datetime import date
from decimal import Decimal

import erpnext
import frappe
from erpnext.setup.utils import get_exchange_rate
from frappe.utils import cstr, flt, getdate, nowdate, nowtime, to_timedelta
from frappe.utils.pdf import pdf_contains_js

from billcraft_connector.errors import Refused
from billcraft_connector.mapped_records import containing, name_of, record_id, supplier_of, url, usable
from billcraft_connector.routing import FROM_BILLCRAFT
from billcraft_connector.supplier_accounts import account_for, chosen, default

INVOICE = "Purchase Invoice"
STATES = ("draft", "posted", "cancelled")
INVOICE_KIND, CREDIT_NOTE = "invoice", "credit_note"
PAYMENT = ("payee", "iban", "bic", "reference", "remittance")
# ERPNext takes these from the supplier, but only while they are empty.
FROM_SUPPLIER = (
    "supplier_name", "tax_id", "tax_category", "language", "credit_to", "party_account_currency",
    "supplier_address", "address_display", "contact_person", "contact_display", "contact_mobile", "contact_email",
    "payment_terms_template",
)  # fmt: skip


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def save_draft(company, draft, kind=INVOICE_KIND):
    """Create or update the invoice or credit note of a draft request. Returns its ID and revision.

    `shares` is empty, or divides the invoice among cost centers.
    """
    document = text(draft, "document")
    if draft["expected"] is None:
        # Not limited to the invoices that the account may see.
        if frappe.db.get_all(INVOICE, {"company": company, "billcraft_document": document}, limit=1):
            raise Refused(409, "The company already has an invoice for this document.")
        invoice = frappe.new_doc(
            INVOICE, company=company, billcraft_document=document, is_return=int(kind == CREDIT_NOTE)
        )
        current = None
    else:
        expected = mapping(draft, "expected")
        invoice = own_draft(company, text(expected, "id"), document)
        current = snapshot(invoice)
        if current["kind"] != kind:
            raise Refused(409, "The draft is of the other kind.")
        if current["revision"] != expected.get("revision"):
            raise Refused(409, "The invoice has changed.")
    invoice.flags.billcraft = FROM_BILLCRAFT
    fill(invoice, current, company, draft)
    invoice.save()
    keep_reviewed(invoice, draft)
    return {"id": invoice.billcraft_id, "revision": snapshot(invoice)["revision"]}


def own_draft(company, id, document):
    """The locked draft invoice of this document."""
    name = frappe.db.get_value(INVOICE, {"billcraft_id": id, "company": company})
    try:
        invoice = name and frappe.get_doc(INVOICE, name, for_update=True)
    except frappe.DoesNotExistError:
        invoice = None
    # While this request waited for the lock, the name can have passed to another invoice.
    if not invoice or (invoice.billcraft_id, invoice.company, invoice.billcraft_document, invoice.docstatus) != (
        id, company, document, 0,
    ):  # fmt: skip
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
    if len(tags) > (0 if draft["shares"] else 1):
        raise Refused(400, "ERPNext can assign the invoice to one cost center only.")
    # A person has not split the lines further.
    own_lines = len(invoice.items) in (1, len(kept(invoice).get("shares") or []))

    same_supplier = supplier == invoice.supplier
    if not same_supplier:
        for line in invoice.items if own_lines else []:
            # Another account is the choice of a person.
            if line.expense_account in (chosen(company, invoice.supplier, invoice.is_return), default(company)):
                line.expense_account = account_for(company, supplier, invoice.is_return)
        invoice.update(dict.fromkeys(FROM_SUPPLIER))
        invoice.title = frappe.db.get_value("Supplier", supplier, "supplier_name")
    invoice_date, due_date = day(draft, "invoice_date", required=True), day(draft, "due_date")
    posting_date = day(draft, "posting_date")
    # Without a reviewed posting date, ERPNext uses the day on which someone submits the invoice.
    effective_date = posting_date or getdate(nowdate())
    currency = text(mapping(draft, "total"), "currency")
    credited = None
    if invoice.is_return and not unlinked(invoice, supplier, credited_number(draft)):
        credited = credited_invoice(invoice, supplier, currency, credited_number(draft), effective_date)
        # ERPNext also compares the times. Without a reviewed date, the time is always the current one.
        same_day = credited and getdate(credited.posting_date) == effective_date
        if same_day and not posting_date and clock(credited) > to_timedelta(nowtime()):
            credited = None
    # While the date is open, a rate that a person has entered stays, as in ERPNext.
    old_date = getdate(invoice.posting_date) if invoice.set_posting_time else None
    changed_rate = currency != invoice.currency or posting_date != old_date or not invoice.conversion_rate
    if changed_rate and not credited:
        invoice.conversion_rate = conversion_rate(company, currency, effective_date)
    if current and currency != invoice.currency:
        # Frappe remembers the digits of the old currency, and reads those of the lines from the database.
        frappe.db.set_value(INVOICE, invoice.name, "currency", currency, update_modified=False)
        frappe.local.field_currency = None
        invoice._precision = frappe._dict()
    if invoice.is_return:
        refer_to(invoice, credited, currency, effective_date)
    if due_date:
        same_due_date = due_date == getdate(invoice.due_date)
    else:
        # ERPNext has calculated the date, or a person has entered it.
        same_due_date = not kept(invoice).get("due_date") and invoice_date == getdate(invoice.bill_date)
    invoice.update(
        {
            "supplier": supplier,
            "bill_no": text(draft, "invoice_number"),
            "bill_date": invoice_date,
            "set_posting_time": 1 if posting_date else 0,
            "posting_date": effective_date,
            "currency": currency,
            # The payable amount must be the reviewed total.
            "disable_rounded_total": 1,
            # An empty string stops ERPNext from adding the default taxes to the total.
            "taxes_and_charges": "",
        }
    )
    reviewed = amounts(invoice, draft)
    if draft["shares"]:
        parts = divided(company, draft, invoice, reviewed)
        # Other percentages can give the same totals, but other taxes.
        same_centers = current and current.get("shares") == totals(parts) and taxes_of(kept(invoice)["shares"]) == taxes_of(parts)
    else:
        cost_center = name_of(company, "tag_target", tags[0]) if tags else automatic_cost_center(invoice)
        if cost_center is None:
            raise Refused(400, "The cost center does not exist.")
        parts = [{"cost_center": cost_center, "total": reviewed["total"], "taxes": [t["amount"] for t in reviewed["taxes"]]}]
        same_centers = current and (
            current["tags"] == tags or (cost_center and cost_centers(invoice) == {cost_center})
        )
    same_due_date = bool(current) and same_supplier and same_due_date
    if not same_due_date or current["total"] != reviewed["total"]:
        if len(invoice.payment_schedule) > 1:
            raise Refused(409, "The payment was split into installments in ERPNext.")
        invoice.payment_schedule = []
        if not same_due_date:
            invoice.due_date = due_date
        if due_date:
            # Payment terms of the supplier would replace the reviewed date.
            invoice.payment_terms_template = ""
    if same_centers and all(current[name] == reviewed[name] for name in reviewed):
        # Keep what an accountant has already entered on the lines.
        return
    if invoice.items and not own_lines:
        raise Refused(409, "The invoice was split into several lines in ERPNext.")
    set_lines(invoice, reviewed, parts)


def divided(company, draft, invoice, reviewed):
    """The cost center, total and taxes of each part. Tags with the same cost center make one part."""
    if not isinstance(draft["shares"], list) or not all(isinstance(share, dict) for share in draft["shares"]):
        raise Refused(400, "shares must be a list of objects.")
    parts = {}
    for share in draft["shares"]:
        id = text(share, "tag")
        cost_center = name_of(company, "tag_target", id)
        if not cost_center:
            raise Refused(400, "The cost center does not exist.")
        total, taxes = exact(invoice, share, "total", reviewed["total"]["currency"]), share.get("taxes")
        if not isinstance(taxes, list) or len(taxes) != len(reviewed["taxes"]):
            raise Refused(400, "A share needs an amount for each tax.")
        taxes = [exact(invoice, {"tax": tax}, "tax", reviewed["total"]["currency"]) for tax in taxes]
        part = parts.setdefault(cost_center, {"id": id, "cost_center": cost_center, "total": None, "taxes": [None] * len(taxes)})
        part["total"] = added(part["total"], total)
        part["taxes"] = [added(*pair) for pair in zip(part["taxes"], taxes)]
    parts = list(parts.values())
    whole = [reviewed["total"], *(tax["amount"] for tax in reviewed["taxes"])]
    for amount, shares in zip(whole, zip(*([part["total"], *part["taxes"]] for part in parts))):
        if functools.reduce(added, shares, None) != amount:
            raise Refused(400, "The shares do not add up to the invoice.")
    return parts


def added(one, other):
    """The sum of two amounts of the protocol. None is no amount."""
    if not one or not other:
        return one or other
    return {**one, "amount": str(Decimal(one["amount"]) + Decimal(other["amount"]))}


def totals(parts):
    """The parts as they are in a reply."""
    return sorted(({"tag": part["id"], "total": part["total"]} for part in parts), key=lambda share: share["tag"])


def stored(parts):
    """The parts as the invoice keeps them, without the names of cost centers, which can change."""
    return sorted(({name: part[name] for name in ("id", "total", "taxes")} for part in parts), key=lambda part: part["id"])


def taxes_of(parts):
    return {part["id"]: part["taxes"] for part in parts}


def current_shares(invoice, parts):
    """What ERPNext holds for each cost center, with the taxes on it."""
    found = {}
    for row in invoice.items:
        found.setdefault(row.cost_center, []).append(Decimal(str(row.net_amount or 0)))
    # An accountant can enter a tax that BillCraft could not. It often gets another cost center, because it is no
    # cost. Each part is the same as long as its net amount and the total are.
    net = {record_id("Cost Center", name): billed(invoice, sum(values))["amount"] for name, values in found.items() if name}
    reviewed = {
        part["id"]: str(Decimal(part["total"]["amount"]) - sum(Decimal(tax["amount"]) for tax in part["taxes"] if tax))
        for part in parts
    }
    total = functools.reduce(added, (part["total"] for part in parts))
    if net == reviewed and billed(invoice, invoice.rounded_total or invoice.grand_total) == total:
        return totals(parts)
    for row in invoice.taxes:
        if row.category != "Valuation":
            amount = Decimal(str(row.tax_amount_after_discount_amount or 0))
            found.setdefault(row.cost_center, []).append(-amount if row.add_deduct_tax == "Deduct" else amount)
    shares = [
        {"tag": record_id("Cost Center", name), "total": billed(invoice, sum(values))}
        for name, values in found.items()
        if name
    ]
    return sorted(shares, key=lambda share: share["tag"])


def automatic_cost_center(invoice):
    """The cost center of an invoice without a tag. Empty if a person has to choose between several."""
    # The account may see fewer cost centers than there are.
    found = frappe.get_all("Cost Center", usable("Cost Center", invoice.company), pluck="name")
    # Another one can have been added since the draft was created.
    earlier = earlier_cost_center(invoice)
    if earlier in found and cost_centers(invoice) == {earlier}:
        return earlier
    return found[0] if len(found) == 1 else ""


def earlier_cost_center(invoice):
    """The cost center that the last draft got without a tag, even if it cannot be used now."""
    id = kept(invoice).get("automatic_cost_center")
    return id and frappe.db.get_value("Cost Center", {"billcraft_id": id})


def cost_centers(invoice):
    return {row.cost_center for row in invoice.items if row.cost_center}


def credited_number(draft):
    """The number of the credited invoice, if the document names one."""
    return text(draft, "credited_invoice") if draft["credited_invoice"] is not None else None


def credited_invoice(invoice, supplier, currency, number, posting_date):
    """The one posted invoice with this number that ERPNext accepts for the credit note, or None."""
    if not number:
        return None
    number = number.strip().lower()
    rows = frappe.db.get_all(
        INVOICE,
        {"company": invoice.company, "supplier": supplier, "docstatus": 1, "is_return": 0,
         "bill_no": ["like", containing(number)]},
        ["name", "bill_no", "currency", "posting_date", "posting_time", "conversion_rate", "credit_to"],
    )  # fmt: skip
    rows = [row for row in rows if (row.bill_no or "").strip().lower() == number]
    # A person can have chosen one of several.
    chosen = [row for row in rows if row.name == invoice.return_against] or rows
    if len(chosen) != 1:
        return None
    [found] = chosen
    # ERPNext refuses a reference to an invoice in another currency, or to a later one.
    return found if found.currency == currency and getdate(found.posting_date) <= posting_date else None


def unlinked(invoice, supplier, number):
    """Whether a person has removed the reference that BillCraft had set for this number."""
    before = kept(invoice)
    return bool(
        before.get("return_against")
        and not invoice.return_against
        and before["vendor"] == record_id("Supplier", supplier)
        and before.get("credited_invoice") == number
    )


def credited_by(invoice, reviewed):
    """The number of the credited invoice: the one that ERPNext refers to, or else the reviewed one."""
    number = invoice.return_against and frappe.db.get_value(INVOICE, invoice.return_against, "bill_no")
    if not number or (reviewed and number.strip().lower() == reviewed.strip().lower()):
        return reviewed
    return number


def clock(invoice):
    """The time of day at which an invoice is posted."""
    return to_timedelta(invoice.posting_time or "00:00:00")


def refer_to(invoice, credited, currency, posting_date):
    """Set or remove the reference to the credited invoice."""
    if not credited:
        if invoice.return_against:
            invoice.update({"return_against": None, "credit_to": None})
            invoice.conversion_rate = conversion_rate(invoice.company, currency, posting_date)
        return
    if invoice.return_against != credited.name:
        invoice.return_against = credited.name
        # Otherwise posting the credit note would also assign it to the invoice. That stays with the accountant.
        invoice.update_outstanding_for_self = 1
    if getdate(credited.posting_date) == posting_date and clock(invoice) < clock(credited):
        # ERPNext refuses a credit note that is earlier than its invoice, even on the same day.
        invoice.posting_time = credited.posting_time
    # ERPNext requires the rate and the account of the credited invoice.
    invoice.conversion_rate, invoice.credit_to = credited.conversion_rate, credited.credit_to


def set_lines(invoice, reviewed, parts):
    """Write one line for each part, with separate taxes if their accounts are certain."""
    rows = tax_rows(invoice, reviewed)
    # ERPNext has credit notes with a negative quantity, and so with negative amounts.
    sign = -1 if invoice.is_return else 1
    free, lines = list(invoice.items), []
    automatic = {chosen(invoice.company, invoice.supplier, invoice.is_return), default(invoice.company)}
    # The choice of a person on all lines also holds for another one.
    accounts = {line.expense_account for line in free}
    common = accounts.pop() if len(accounts) == 1 else None
    account = common or account_for(invoice.company, invoice.supplier, invoice.is_return)
    for part in parts:
        # A line keeps the account that a person has chosen for its cost center.
        line = next((line for line in free if line.cost_center == part["cost_center"]), None)
        if line:
            free.remove(line)
        lines.append(line)
    if any(line.expense_account not in {common, *automatic} for line in free):
        raise Refused(409, "A person has chosen an account for a cost center that the invoice no longer has.")
    for index, part in enumerate(parts):
        line = lines[index]
        if not line and free:
            line = free.pop(0)
            line.expense_account = account
        if not line:
            line = invoice.append(
                "items",
                {
                    "item_name": "Supplier invoice",
                    "uom": frappe.db.get_single_value("Stock Settings", "stock_uom") or "Nos",
                    "conversion_factor": 1,
                    "expense_account": account,
                },
            )
        net = Decimal(part["total"]["amount"]) - sum(Decimal(part["taxes"][tax]["amount"]) for tax, _, _ in rows)
        line.update(
            {
                "qty": sign,
                "rate": float(net),
                "price_list_rate": 0,
                "discount_percentage": 0,
                "discount_amount": 0,
                # An empty string stops ERPNext from choosing the default one of several cost centers.
                "cost_center": part["cost_center"],
            }
        )
        lines[index] = line
    invoice.set("items", lines)
    invoice.set("taxes", [])
    for tax, account, rate in rows:
        for part in parts:
            amount = Decimal(part["taxes"][tax]["amount"])
            if len(parts) > 1 and not amount:
                continue
            invoice.append(
                "taxes",
                {
                    "category": "Total",
                    "add_deduct_tax": "Add",
                    "charge_type": "Actual",
                    "account_head": account,
                    "description": f"Tax {rate}%" if rate else "Tax",
                    "tax_amount": float(sign * amount),
                    "cost_center": part["cost_center"],
                },
            )


def tax_rows(invoice, reviewed):
    """Index, account and rate of each tax. Empty if an account or an amount is not certain."""
    taxes = enumerate(reviewed["taxes"])
    charged = [(index, tax) for index, tax in taxes if not tax["amount"] or Decimal(tax["amount"]["amount"])]
    if not all(tax["amount"] for _, tax in charged):
        return []
    total, tax_total = Decimal(reviewed["total"]["amount"]), sum(Decimal(t["amount"]["amount"]) for _, t in charged)
    if reviewed["subtotal"] and Decimal(reviewed["subtotal"]["amount"]) + tax_total != total:
        return []
    accounts = tax_accounts(invoice.company)
    rows = []
    for index, tax in charged:
        # An account without a rate takes any rate.
        fitting = [
            account.name
            for account in accounts
            if not account.tax_rate or (tax["rate"] and flt(tax["rate"]) == account.tax_rate)
        ]
        if len(fitting) != 1:
            return []
        rows.append((index, fitting[0], tax["rate"]))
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
        currency, own, posting_date, "for_buying"
    )
    if not rate:
        raise Refused(400, "ERPNext has no exchange rate for this currency.")
    return rate


def keep_reviewed(invoice, draft):
    """Check the stored total, and keep the reviewed values that ERPNext has no field for."""
    reviewed = amounts(invoice, draft)
    if billed(invoice, invoice.grand_total) != reviewed["total"] or flt(invoice.rounded_total):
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
    values = {
        "vendor": record_id("Supplier", invoice.supplier),
        "due_date": draft["due_date"],
        "service_period": period,
        "payment": payment,
        "subtotal": reviewed["subtotal"],
        "taxes": reviewed["taxes"],
        # The reviewed subtotal and taxes hold for a draft with this vendor and these amounts.
        "applies_to": erp_amounts(invoice, bool(draft["shares"])),
    }
    if draft["shares"]:
        # Also tells that the lines of the invoice come from BillCraft.
        values["shares"] = stored(divided(invoice.company, draft, invoice, reviewed))
    if not draft["tags"] and not draft["shares"] and len(used := cost_centers(invoice)) == 1:
        [cost_center] = used
        if cost_center in (automatic_cost_center(invoice), earlier_cost_center(invoice)):
            values["automatic_cost_center"] = record_id("Cost Center", cost_center)
    if invoice.is_return:
        # ERPNext itself can only refer to an invoice that it has.
        number = credited_number(draft)
        removed = unlinked(invoice, invoice.supplier, number)
        values["credited_invoice"] = number
        values["return_against"] = kept(invoice)["return_against"] if removed else invoice.return_against or None
    fields = {
        "billcraft_reviewed": json.dumps(values, indent=1),
        # Reports and other programs can filter by these. The reviewed values are what BillCraft gets back.
        "billcraft_service_from": period and period["from"],
        "billcraft_service_through": period and period["through"],
    }
    invoice.db_set(fields, update_modified=False)


def kept(invoice):
    return json.loads(invoice.billcraft_reviewed or "{}")


def erp_amounts(invoice, divided):
    """The total, subtotal and taxes that ERPNext holds. Those of a credit note are positive."""
    taxes, rows = [], {}
    for row in invoice.taxes:
        if row.category == "Valuation":
            continue
        # `tax_amount` can leave out a discount.
        amount = billed(invoice, row.tax_amount_after_discount_amount)
        if row.add_deduct_tax == "Deduct" and Decimal(amount["amount"]):
            amount["amount"] = str(-Decimal(amount["amount"]))
        rate = f"{Decimal(str(row.rate)).normalize():f}" if flt(row.rate) > 0 else None
        # Only a tax that ERPNext calculates from a rate has a basis.
        calculated = row.charge_type in ("On Net Total", "On Previous Row Amount", "On Previous Row Total")
        taxable = billed(invoice, row.net_amount) if calculated and row.get("net_amount") else None
        # A divided invoice has the same tax once for each cost center.
        key = (row.account_head, row.description) if row.charge_type == "Actual" else row.name or row.idx
        if key in rows and divided:
            rows[key]["amount"] = added(rows[key]["amount"], amount)
            continue
        rows[key] = {"rate": rate, "taxable": taxable, "amount": amount}
        taxes.append(rows[key])
    # An accountant can enable rounding. ERPNext then expects payment of the rounded total.
    total = invoice.rounded_total or invoice.grand_total
    return {"total": billed(invoice, total), "subtotal": billed(invoice, invoice.net_total), "taxes": taxes}


def snapshot(invoice, credit_notes=False):
    """The invoice as ERPNext holds it now, in the form of the protocol."""
    from billcraft_connector import bank

    # An adapter that doesn't know refunds would show a credit note with an open amount as never refunded.
    settlement = bank.settlement(invoice) if credit_notes or not invoice.is_return else None
    assignments = bank.assignments(invoice)
    return {
        **content(invoice),
        **({"settlement": settlement} if settlement is not None else {}),
        **({"assignments": assignments} if assignments is not None else {}),
        "url": url(INVOICE, invoice.name),
        "attachments": attachments(invoice),
    }


def content(invoice):
    """The values of the invoice with their revision. Unlike the attachments, they need no files."""
    reviewed = kept(invoice)
    current = erp_amounts(invoice, bool(reviewed.get("shares")))
    vendor = record_id("Supplier", invoice.supplier)
    if invoice.docstatus == 0 and reviewed.get("vendor") == vendor and reviewed.get("applies_to") == current:
        current.update(subtotal=reviewed["subtotal"], taxes=reviewed["taxes"])
    tags = sorted(record_id("Cost Center", name) for name in cost_centers(invoice))
    if tags == [reviewed.get("automatic_cost_center")]:
        # Nobody has chosen this cost center, so it is no edit of the tags.
        tags = []
    # ERPNext moves this date to today on each save until someone fixes it or submits the invoice.
    open_date = invoice.docstatus == 0 and not invoice.set_posting_time
    values = {
        "id": record_id(INVOICE, invoice.name),
        "state": STATES[invoice.docstatus],
        "document": invoice.billcraft_document or None,
        "vendor": vendor,
        "tags": tags,
        "invoice_number": invoice.bill_no or None,
        "invoice_date": iso(invoice.bill_date),
        "posting_date": None if open_date else iso(invoice.posting_date),
        "due_date": iso(invoice.due_date),
        "service_period": reviewed.get("service_period"),
        "payment": reviewed.get("payment"),
        **current,
    }
    if reviewed.get("shares"):
        # Left out otherwise, so that all other invoices keep their revision.
        values["shares"] = current_shares(invoice, reviewed["shares"])
        values["tags"] = [share["tag"] for share in values["shares"]]
    kind = {"kind": INVOICE_KIND, "credited_invoice": None}
    if invoice.is_return:
        kind = {"kind": CREDIT_NOTE, "credited_invoice": credited_by(invoice, reviewed.get("credited_invoice"))}
    return {
        **values,
        **kind,
        # Invoices keep the revision that they had before the connector supported credit notes.
        "revision": digest({**values, **kind} if invoice.is_return else values),
    }


def read(company, id, credit_notes=False):
    frappe.has_permission(INVOICE, "read", throw=True)
    name = id and frappe.db.get_value(INVOICE, {"billcraft_id": id, "company": company})
    return readable(name, credit_notes) if name else None


def readable(name, credit_notes=False):
    """The snapshot of an invoice, or an error if the account may not read it."""
    invoice = frappe.get_doc(INVOICE, name)
    invoice.check_permission("read")
    return snapshot(invoice, credit_notes)


def find(company, document, number, vendor, kinds):
    """Invoices with this document ID, and then those with this number, newest first.

    `kinds` has the accepted values of `is_return`. Older adapters would take a credit note for an invoice.
    """
    frappe.has_permission(INVOICE, "read", throw=True)
    supplier = supplier_of(company, vendor) if vendor else None
    number = number.strip().lower()
    # This also finds invoices that the account may not read, because they must not look like none.
    rows = frappe.db.sql(
        f"""select name, supplier, billcraft_document, bill_no from `tab{INVOICE}`
        where company = %(company)s and is_return in %(kinds)s and (billcraft_document = %(document)s or bill_no like %(number)s)
        order by creation desc, name desc""",
        {"company": company, "document": document, "number": containing(number) if number else "", "kinds": kinds},
        as_dict=True,
    )
    # MariaDB ignores other differences than the protocol, so compare exactly here.
    matches = [("document", row.name) for row in rows if document and row.billcraft_document == document]
    matches += [
        ("invoice_number", row.name)
        for row in rows
        if number
        and (row.bill_no or "").strip().lower() == number
        and (not vendor or row.supplier == supplier)
        and ("document", row.name) not in matches
    ]
    return [{"basis": basis, "invoice": readable(name)} for basis, name in matches[:50]]


def attach(company, document, id, file_name, content):
    invoice = own_draft(company, id, document)
    sha256 = hashlib.sha256(content).hexdigest()
    for attachment in attachments(invoice):
        if attachment["sha256"] == sha256:
            return attachment
    check_pdf(content)
    return {"id": store_file(INVOICE, invoice.name, file_name, content).name, "sha256": sha256}


def store_file(doctype, name, file_name, content, ignore_permissions=False):
    """Attach a PDF as a private file that replaces no other."""
    # Frappe checks whether a name is free before it replaces characters, and without a lock.
    # So use a name that is unique and has nothing to replace. File systems limit it in bytes.
    stem = re.sub(r"[^\w .()-]", "_", re.sub(r"\.pdf$", "", file_name, flags=re.IGNORECASE))
    stem = stem.encode()[:100].decode(errors="ignore")
    file = frappe.get_doc(
        {
            "doctype": "File",
            "file_name": f"{stem}-{uuid.uuid4().hex[:16]}.pdf",
            "attached_to_doctype": doctype,
            "attached_to_name": name,
            "is_private": 1,
            "content": content,
        }
    ).insert(ignore_permissions=ignore_permissions)
    # Frappe uses the file of an earlier upload with the same MD5.
    if stored_digest(file) != hashlib.sha256(content).hexdigest():
        raise OSError("The stored file differs from the upload.")
    return file


def stored_digest(file):
    with open(file.get_full_path(), "rb") as content:
        return hashlib.sha256(content.read()).hexdigest()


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
        found.append({"id": file.name, "sha256": stored_digest(file)})
    return found


def amounts(invoice, draft):
    """The reviewed amounts with the digits of the currency."""
    currency = mapping(draft, "total").get("currency")
    if not isinstance(draft["taxes"], list) or not all(isinstance(tax, dict) for tax in draft["taxes"]):
        raise Refused(400, "taxes must be a list of objects.")
    taxes = []
    for tax in draft["taxes"]:
        rate = tax.get("rate")
        if rate is not None and not (isinstance(rate, str) and re.fullmatch(r"\d{1,3}(\.\d+)?", rate, re.ASCII)):
            raise Refused(400, "A tax rate is not a decimal number.")
        taxes.append({"rate": rate, "taxable": exact(invoice, tax, "taxable", currency), "amount": exact(invoice, tax, "amount", currency)})
    total = exact(invoice, draft, "total", currency)
    if invoice.is_return and Decimal(total["amount"]) < 0:
        raise Refused(400, "The total of a credit note must not be negative.")
    return {"total": total, "subtotal": exact(invoice, draft, "subtotal", currency), "taxes": taxes}


def exact(invoice, owner, name, currency):
    """An amount of a request with the digits of the currency. Only a total is always there."""
    if owner.get(name) is None and name != "total":
        return None
    value, digits = mapping(owner, name), invoice.precision("grand_total")
    given = value.get("amount")
    if not isinstance(given, str) or not re.fullmatch(r"-?\d{1,12}(\.\d+)?", given, re.ASCII):
        raise Refused(400, f"{name} is not a decimal amount.")
    if value.get("currency") != currency:
        raise Refused(400, "All amounts must have the same currency.")
    amount = Decimal(given)
    if amount != round(amount, digits):
        raise Refused(400, f"{name} has more digits than the currency.")
    return {"amount": f"{amount:.{digits}f}", "currency": currency, "scale": digits}


def money(invoice, value):
    """A stored amount. Frappe reads decimals as floats, whose shortest form is exact at these sizes."""
    digits = invoice.precision("grand_total")
    amount = round(Decimal(str(value or 0)), digits)
    return {"amount": f"{amount:.{digits}f}", "currency": invoice.currency, "scale": digits}


def billed(invoice, value):
    """A stored amount of the invoice, or the credited amount, which ERPNext has as a negative one."""
    return money(invoice, -value if invoice.is_return and value else value)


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
