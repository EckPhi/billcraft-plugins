"""Uploads of supplier invoices from ERPNext to BillCraft's inbox."""

import hashlib

import frappe
from frappe import _
from frappe.translate import get_user_lang, print_language
from frappe.utils import now, time_diff_in_seconds

from billcraft_connector import client, live, purchase_invoices, routing
from billcraft_connector.errors import Refused

UPLOAD = "BillCraft Upload"
STATUS = {client.ACCEPTED: "Accepted", client.DUPLICATE: "Already in BillCraft", client.FAILED: "Failed"}


def result_text(state, reason):
    if state == client.ACCEPTED:
        return _("The file is in the BillCraft inbox. The draft appears here after the review.")
    if state == client.DUPLICATE:
        return {
            client.IN_INBOX: _("BillCraft already has this file. It is waiting in the inbox for its review."),
            client.IN_INVOICES: _("BillCraft already has this file, and the invoice was accepted there."),
            client.IGNORED: _("BillCraft already has this file, but the invoice was ignored there. Restore it in BillCraft before a draft can appear here."),
            client.DELETED: _("BillCraft already has this file, but the invoice was deleted there. Restore it in BillCraft before a draft can appear here."),
        }.get(reason) or _("BillCraft already has this file. If you cannot find it, also look at the ignored and deleted invoices.")
    return {
        client.UNREACHABLE: _("BillCraft could not be reached. Try again later."),
        client.UNCONFIRMED: _("BillCraft did not confirm the file. You can safely try again."),
        client.BUSY: _("BillCraft could not take the file. Try again later."),
        client.CREDENTIAL: _("BillCraft rejected the credential. Ask an administrator to replace it."),
        client.PERMISSION: _("The BillCraft credential has no upload scope. Ask an administrator to replace it."),
        client.ADDRESS: _("There is no BillCraft server at the configured address. Ask an administrator to correct it."),
        client.TOO_LARGE: _("The file is too large for BillCraft or its web server."),
        client.REJECTED: _("BillCraft did not accept this file. Only PDFs are possible."),
        client.NOT_ALLOWED: _("BillCraft does not accept uploads from ERPNext. Ask an administrator to allow them on the page of the ERPNext plugin in BillCraft, and try again."),
        client.MISSING: _("The file is missing or has changed. Upload it again."),
        client.UNSUPPORTED: _("This version of BillCraft cannot fetch uploads. Update it, and try again."),
    }[reason]


def check_access(company):
    """Only people who may create purchase invoices of the company can upload for it."""
    frappe.has_permission(routing.INVOICE, "create", throw=True)
    if not isinstance(company, str) or company not in routing.usable_companies():
        frappe.throw(_("You cannot use this company."), frappe.PermissionError)
    if not is_possible(company):
        frappe.throw(_("BillCraft does not accept uploads for this company. An administrator can allow them on the page of the ERPNext plugin in BillCraft."))


def is_possible(company):
    """Whether files reach BillCraft: over the live connection, or because all supplier invoices go through it."""
    return routing.is_routed(company) or live.takes_uploads(company)


@frappe.whitelist(methods=["POST"])
def upload(company):
    """Keep the PDF of a request in ERPNext, and send it to BillCraft."""
    check_access(company)
    file = frappe.request.files.get("file")
    content = file.stream.read(client.MAX_SIZE + 1) if file else b""
    if reason := client.refusal(content):
        frappe.throw(
            _("The file is larger than 20 MiB.") if reason == client.TOO_LARGE else _("Only PDF files are possible.")
        )
    try:
        purchase_invoices.check_pdf(content)
    except Refused as error:
        frappe.throw(_("{0} Upload the file in BillCraft instead.").format(_(str(error))))
    doc = frappe.get_doc(
        {
            "doctype": UPLOAD,
            "company": company,
            "file_name": (file.filename or "invoice.pdf")[-140:],
            "status": "Not Sent",
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    ).insert(ignore_permissions=True)
    stored = purchase_invoices.store_file(UPLOAD, doc.name, doc.file_name, content, ignore_permissions=True)
    doc.db_set("file", stored.file_url)
    return send(doc, content)


@frappe.whitelist(methods=["POST"])
def retry(name):
    doc = frappe.get_doc(UPLOAD, name)
    doc.check_permission("read")
    check_access(doc.company)
    # The lock comes first in a new transaction, because BillCraft can be sending its result right now.
    frappe.db.rollback()
    doc = frappe.get_doc(UPLOAD, name, for_update=True)
    if doc.status not in ("Not Sent", "Failed"):
        return summary(doc)
    content = stored_content(doc)
    if content is None:
        frappe.throw(result_text(client.FAILED, client.MISSING))
    return send(doc, content)


def stored_content(doc):
    """The PDF, or None if somebody has deleted or changed it."""
    stored = frappe.db.get_value("File", {"attached_to_doctype": UPLOAD, "attached_to_name": doc.name})
    if not stored:
        return None
    try:
        with open(frappe.get_doc("File", stored).get_full_path(), "rb") as file:
            content = file.read()
    except FileNotFoundError:
        return None
    return content if hashlib.sha256(content).hexdigest() == doc.sha256 else None


@frappe.whitelist()
def status(name):
    """The dialog asks for it while BillCraft fetches the file."""
    doc = frappe.get_doc(UPLOAD, name)
    doc.check_permission("read")
    return summary(doc)


def wait_for_billcraft(doc):
    """Keep the file until BillCraft fetches it."""
    live.ask(doc.company, client.UPLOAD_REQUEST, doc.name)
    if not live.is_active(doc.company):
        text = _("BillCraft is not connected right now. It fetches the file as soon as it runs.")
    elif not live.accepts(doc.company, client.UPLOAD_REQUEST):
        text = _("BillCraft does not accept uploads from ERPNext yet. An administrator can allow them on the page of the ERPNext plugin in BillCraft. It then fetches this file.")
    else:
        text = _("BillCraft fetches the file now.")
    doc.db_set({"status": "Not Sent", "reason": text, "sent_at": now()})
    return summary(doc)


def describe(request):
    """What BillCraft needs to know about a waiting upload, or None if it is no longer wanted."""
    doc = frappe.db.get_value(UPLOAD, request.reference, ["file_name", "sha256", "status"], as_dict=True)
    if not doc or doc.status not in ("Not Sent", "Failed"):
        return None
    return {"file_name": doc.file_name, "sha256": doc.sha256}


def fetched(name, answer):
    """BillCraft's result for a waiting upload."""
    doc = frappe.db.exists(UPLOAD, name) and frappe.get_doc(UPLOAD, name, for_update=True)
    if doc and doc.status in ("Not Sent", "Failed"):
        # The dialog shows results for a minute, unless the person closes it.
        late = time_diff_in_seconds(now(), doc.sent_at) > 50
        # The request comes from BillCraft's account, but the person reads the result.
        with print_language(get_user_lang(doc.owner)):
            store_result(doc, *client.result(answer))
        if (late or doc.status == "Failed") and frappe.db.get_value("User", doc.owner, "enabled"):
            tell(doc)


def tell(doc):
    """A notification for the person who uploaded the file."""
    frappe.get_doc({
        "doctype": "Notification Log", "for_user": doc.owner, "type": "Alert", "document_type": UPLOAD,
        "document_name": doc.name, "subject": frappe.utils.escape_html(f"{doc.file_name}: {doc.reason}"),
    }).insert(ignore_permissions=True)  # fmt: skip


def send(doc, content):
    if not routing.address_for(doc.company):
        return wait_for_billcraft(doc)
    settings = frappe.get_doc(routing.ROUTING, {"company": doc.company})
    credential = settings.get_password("credential", raise_exception=False)
    # The file must not get lost if this request ends early. This also releases all locks.
    frappe.db.commit()  # nosemgrep
    try:
        state, reason, document = client.send(settings.address, credential, content)
    except ValueError:
        state, reason, document = client.FAILED, client.CREDENTIAL, None
    # A simultaneous attempt can already have succeeded.
    frappe.db.rollback()
    doc = frappe.get_doc(UPLOAD, doc.name, for_update=True)
    if state != client.FAILED or doc.status in ("Not Sent", "Failed"):
        store_result(doc, state, reason, document)
    if state != client.FAILED:
        live.withdraw(client.UPLOAD_REQUEST, doc.name)
    return summary(doc)


def store_result(doc, state, reason, document):
    doc.db_set({"status": STATUS[state], "reason": result_text(state, reason), "document": document, "sent_at": now()})


def shown(reason):
    """The stored text of a result. An English one appears in the language of the person."""
    return _(reason) if reason else reason


def summary(doc):
    return {"name": doc.name, "file_name": doc.file_name, "status": doc.status, "reason": shown(doc.reason)}
