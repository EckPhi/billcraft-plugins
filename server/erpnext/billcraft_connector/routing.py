"""The optional setting that all supplier invoices of a company go through BillCraft."""

import frappe
from frappe import _
from frappe.permissions import get_allowed_docs_for_doctype, get_user_permissions
from frappe.utils import escape_html

ROUTING = "BillCraft Routing"
INVOICE = "Purchase Invoice"
ROLE = "BillCraft Direct Bills"
# Marks a draft from BillCraft. A request can send any field, but not this object.
FROM_BILLCRAFT = object()


def is_routed(company):
    return bool(company and frappe.db.get_value(ROUTING, {"company": company, "enabled": 1}))


def address_for(company):
    """BillCraft's address, or None if BillCraft fetches the uploads itself."""
    return frappe.db.get_value(ROUTING, {"company": company, "enabled": 1}, "address") or None


def before_insert(invoice, method=None):
    refuse_direct(invoice)


def validate(invoice, method=None):
    """A change must not turn another document into an invoice that could not be created."""
    before = None if invoice.is_new() else invoice.get_doc_before_save()
    if before and (before.company != invoice.company or (before.is_return and not invoice.is_return)):
        refuse_direct(invoice)


def refuse_direct(invoice):
    if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
        return
    if not is_routed(invoice.company) or allowed(invoice):
        return
    address = address_for(invoice.company)
    if address:
        text = _("Supplier invoices of {0} go through BillCraft. Upload the PDF there, and the draft appears here after the review.")
    else:
        text = _("Supplier invoices of {0} go through BillCraft. Upload the PDF in the list of purchase invoices, and the draft appears here after the review.")
    text = text.format(frappe.bold(escape_html(invoice.company)))
    # Suppliers can create invoices from their orders in the portal. The address is not for them.
    if address and frappe.db.get_value("User", frappe.session.user, "user_type") == "System User":
        text += f' <a href="{escape_html(inbox(address))}" target="_blank" rel="noopener">{_("Open BillCraft")}</a>'
    frappe.throw(text, title=_("Use BillCraft"))


def allowed(invoice):
    return bool(
        invoice.flags.billcraft is FROM_BILLCRAFT
        or invoice.is_return
        or is_amendment(invoice)
        or is_internal(invoice)
        or is_recurring(invoice)
        or ROLE in frappe.get_roles()
    )


def is_amendment(invoice):
    if not invoice.amended_from:
        return False
    original = frappe.db.get_value(INVOICE, invoice.amended_from, ["docstatus", "company"], as_dict=True)
    return bool(original) and (original.docstatus, original.company) == (2, invoice.company)


def is_internal(invoice):
    """The counterpart of a sales invoice from another company in ERPNext has no supplier's PDF."""
    reference = invoice.inter_company_invoice_reference
    seller = reference and frappe.db.get_value("Sales Invoice", {"name": reference, "docstatus": 1}, "company")
    return bool(seller) and seller == frappe.db.get_value(
        "Supplier", {"name": invoice.supplier, "is_internal_supplier": 1}, "represents_company"
    )


def is_recurring(invoice):
    source = invoice.flags.updater_reference or {}
    # Auto Repeat only runs in the background. A request could imitate its flag.
    if source.get("doctype") == "Auto Repeat" and not getattr(frappe.local, "request", None):
        return True
    # RoutedSubscription sets this while ERPNext creates the invoice.
    running = getattr(frappe.local, "billcraft_subscription", None)
    return bool(running) and invoice.subscription == running


def inbox(address):
    return address + "/#/inbox" if address else None


def refuse_email_import():
    """ERPNext would drop a supplier's email, because it cannot create the invoice for it."""
    account = frappe.db.get_value("Email Account", {"enable_incoming": 1, "append_to": INVOICE})
    account = account or frappe.db.get_value(
        "IMAP Folder",
        {"parenttype": "Email Account", "append_to": INVOICE,
         "parent": ["in", frappe.get_all("Email Account", {"enable_incoming": 1}, pluck="name") or [""]]},
        "parent",
    )  # fmt: skip
    if account:
        refuse_account(account)


def refuse_account(account):
    frappe.throw(
        _("The Email Account {0} creates purchase invoices from emails. This cannot be combined with routing supplier invoices through BillCraft. Let suppliers send their invoices to BillCraft instead.").format(
            frappe.bold(escape_html(account))
        )
    )


def check_email_account(account, method=None):
    folders = [folder.append_to for folder in account.get("imap_folder") or []]
    if account.enable_incoming and INVOICE in [account.append_to, *folders] and frappe.db.exists(ROUTING, {"enabled": 1}):
        refuse_account(account.name)


def usable_companies():
    """The companies whose supplier invoices the person can use. A user permission can apply only to those invoices."""
    companies = frappe.get_list("Company", pluck="name", order_by="name", limit_page_length=0)
    limits = get_allowed_docs_for_doctype(get_user_permissions(frappe.session.user).get("Company", []), INVOICE)
    return [company for company in companies if not limits or company in limits]


@frappe.whitelist()
def routed_companies():
    """What the forms need: the companies that route their invoices with their inbox, if it has an address, and whether the user is exempt."""
    companies = frappe.get_list("Company", pluck="name")
    rows = frappe.get_all(ROUTING, {"enabled": 1, "company": ["in", companies or [""]]}, ["company", "address"])
    return {"inboxes": {row.company: inbox(row.address) for row in rows}, "exempt": ROLE in frappe.get_roles()}
