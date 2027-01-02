"""The endpoints of docs/erp-server-protocol.md."""

import base64
import functools
import hashlib
import json
import re
from datetime import datetime, timezone

import erpnext
import frappe
from werkzeug.wrappers import Response

from billcraft_connector import (
    bank, client, links, live, mapped_records, purchase_invoices, supplier_sync, suppliers, unlinked, uploads, vendors,
)  # fmt: skip
from billcraft_connector.errors import Refused

LOG = "BillCraft Request"
MAX_ORIGINAL = 25 * 1024 * 1024
DRAFT = (
    "company", "document", "document_sha256", "expected", "vendor", "tags", "invoice_number", "invoice_date",
    "posting_date", "due_date", "service_period", "total", "subtotal", "taxes", "payment",
)  # fmt: skip


def endpoint(method):
    """Serve a function at its path. Frappe itself would wrap the reply and add messages to it."""

    def decorate(action):
        @frappe.whitelist(methods=[method])
        @functools.wraps(action)
        def handle():
            status, reply = answer(action)
            if isinstance(reply, Response):
                return reply
            return Response(json.dumps(reply), status, mimetype="application/json")

        return handle

    return decorate


def answer(action):
    attempts = 3
    while True:
        attempts -= 1
        try:
            return 200, action()
        except Exception as error:
            # Frappe commits every POST that returns a response.
            frappe.db.rollback()
            frappe.local.flags.commit = False
            # Another request was faster. The next attempt sees what it has stored.
            if attempts and isinstance(error, (frappe.QueryDeadlockError, frappe.DuplicateEntryError)):
                continue
            return failure(error)


def failure(error):
    if isinstance(error, Refused):
        return error.status, {"error": str(error), **({"code": error.code} if error.code else {})}
    if isinstance(error, (frappe.DuplicateEntryError, frappe.TimestampMismatchError)):
        return 409, {"error": "Another request changed the same record."}
    if isinstance(error, (frappe.QueryDeadlockError, frappe.QueryTimeoutError)):
        return 503, {"error": "The database is busy."}
    # The details can contain record contents, so they only go to ERPNext's own log.
    frappe.log_error("BillCraft Connector", frappe.get_traceback())
    frappe.local.flags.commit = True
    if isinstance(error, frappe.PermissionError):
        return 403, {"error": "The account has no permission for this. See the Error Log."}
    status = getattr(error, "http_status_code", 500)
    if isinstance(error, frappe.ValidationError) and status < 500 and status != 429:
        status = 400
    return status, {"error": "ERPNext refused the request. See the Error Log."}


def body():
    try:
        request = json.loads(frappe.request.get_data())
    except ValueError:
        request = None
    if not isinstance(request, dict):
        raise Refused(400, "The body must be a JSON object.")
    return request


def allowed_company(name):
    # get_list applies the account's User Permissions.
    if not isinstance(name, str) or name not in frappe.get_list("Company", {"name": name}, pluck="name"):
        raise Refused(403, "The account cannot use this company.", "company")
    return name


def log_name(company):
    key = frappe.get_request_header("Idempotency-Key")
    if not key:
        raise Refused(400, "The Idempotency-Key header is missing.")
    # A digest, because MariaDB would treat keys that differ only in case as the same.
    return purchase_invoices.digest([company, key])


def once(company, operation, document, request, change):
    """Apply a change and store its reply, or return the stored reply of the same key."""
    name = log_name(company)
    fingerprint = purchase_invoices.digest([operation, request])
    # One change at a time for each company. The lock comes first in a new transaction, because
    # MariaDB hides everything that others commit after the first normal read.
    frappe.db.rollback()
    frappe.db.sql("select name from tabCompany where name = %s for update", company)
    saved = frappe.db.get_value(LOG, name, ["fingerprint", "reply"], as_dict=True)
    if saved:
        if saved.fingerprint != fingerprint:
            raise Refused(409, "The key belongs to another request.")
        return json.loads(saved.reply)
    reply = change()
    frappe.get_doc(
        {
            "doctype": LOG,
            "company": company,
            "operation": operation,
            "document": document,
            "fingerprint": fingerprint,
            "reply": json.dumps(reply),
        }
    ).insert(ignore_permissions=True, set_name=name)
    return reply


@endpoint("GET")
def health():
    company = allowed_company(frappe.request.args.get("company"))
    ready = frappe.has_permission(purchase_invoices.INVOICE, "create") and frappe.get_cached_value(
        "Company", company, "default_expense_account"
    )
    return {
        "state": "ready" if ready else "degraded",
        "provider_version": f"ERPNext {erpnext.__version__}",
        "observed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


@endpoint("GET")
def companies():
    # For the setup in BillCraft, before it knows the company. get_list applies the User Permissions.
    names = frappe.get_list("Company", pluck="name", order_by="name", limit_page_length=500)
    return {"companies": [{"id": name, "name": name} for name in names]}


@endpoint("POST")
def draft():
    return save(purchase_invoices.INVOICE_KIND, DRAFT)


@endpoint("POST")
def credit_note():
    return save(purchase_invoices.CREDIT_NOTE, (*DRAFT, "credited_invoice"))


@endpoint("POST")
def divided_invoice():
    """An invoice or a credit note that is divided among cost centers."""
    return save(None, (*DRAFT, "credited_invoice", "kind", "shares"))


def save(kind, fields):
    request = body()
    company = allowed_company(request.get("company"))
    frappe.has_permission(purchase_invoices.INVOICE, "create", throw=True)
    if missing := [name for name in fields if name not in request]:
        raise Refused(400, f"{missing[0]} is missing.")
    document = purchase_invoices.text(request, "document")
    # The key belongs to the operation too. Requests for invoices keep the digest that older versions have stored.
    keyed = request if kind == purchase_invoices.INVOICE_KIND else [kind or "divided", request]
    if kind is None:
        kind = request["kind"]
        if kind not in (purchase_invoices.INVOICE_KIND, purchase_invoices.CREDIT_NOTE):
            raise Refused(400, "kind is invalid.")
        if not request["shares"]:
            raise Refused(400, "shares is empty.")
    else:
        # Only its own endpoint divides an invoice.
        request = {**request, "shares": []}
    return once(
        company, "draft", document, keyed, lambda: {"invoice": purchase_invoices.save_draft(company, request, kind)}
    )


@endpoint("GET")
def draft_result():
    query = frappe.request.args
    company = allowed_company(query.get("company"))
    frappe.has_permission(purchase_invoices.INVOICE, "read", throw=True)
    found = frappe.db.get_value(LOG, log_name(company), ["operation", "document", "reply"], as_dict=True)
    if not found or found.operation != "draft" or found.document != query.get("document"):
        return {"invoice": None}
    return json.loads(found.reply)


@endpoint("POST")
def original():
    query = frappe.request.args
    company = allowed_company(query.get("company"))
    frappe.has_permission(purchase_invoices.INVOICE, "write", throw=True)
    names = {name: purchase_invoices.text(query, name) for name in ("document", "invoice", "file_name")}
    content = frappe.request.get_data()
    if not content or len(content) > MAX_ORIGINAL:
        raise Refused(400, "The file is empty or larger than 25 MiB.")
    sha256 = hashlib.sha256(content)
    sent = re.search(r"sha-256=:([^:]*):", frappe.get_request_header("Content-Digest") or "")
    if not sent or sent[1] != base64.b64encode(sha256.digest()).decode():
        raise Refused(400, "The file does not match its Content-Digest.")
    return once(
        company,
        "original",
        names["document"],
        {**names, "sha256": sha256.hexdigest()},
        lambda: {
            "attachment": purchase_invoices.attach(
                company, names["document"], names["invoice"], names["file_name"], content
            )
        },
    )


@endpoint("GET")
def invoice():
    query = frappe.request.args
    company = allowed_company(query.get("company"))
    return {"invoice": purchase_invoices.read(company, query.get("id"), query.get("credit_notes") == "1")}


@endpoint("GET")
def invoices():
    query = frappe.request.args
    company = allowed_company(query.get("company"))
    number = query.get("invoice_number", "")
    kinds = (0, 1) if query.get("credit_notes") == "1" else (0,)
    return {"matches": purchase_invoices.find(company, query.get("document"), number, query.get("vendor"), kinds)}


@endpoint("GET")
def search():
    query = frappe.request.args
    company = allowed_company(query.get("company"))
    return mapped_records.search(company, query.get("kind"), query.get("text", ""), query.get("cursor"))


@endpoint("POST")
def records():
    request = body()
    company = allowed_company(request.get("company"))
    return {"records": mapped_records.resolve(company, request.get("kind"), request.get("ids"))}


def bank_window():
    args = frappe.request.args
    company = allowed_company(args.get("company"))
    account = bank.account_for(company, args.get("account"))
    return company, account, *bank.window(args)


@endpoint("GET")
def booked_transactions():
    return bank.page(*bank_window(), frappe.request.args.get("cursor"), allocations=False)


@endpoint("GET")
def confirmed_allocations():
    args = frappe.request.args
    return bank.page(*bank_window(), args.get("cursor"), allocations=True, credit_notes=args.get("credit_notes") == "1")


@endpoint("GET")
def coverage():
    bank_window()
    return {"state": "unknown", "intervals": [], "source": None, "last_successful_at": None}


def codes(value, name, limit=20):
    """A list of short words, such as the kinds of requests."""
    if not isinstance(value, list) or len(value) > limit or not all(
        isinstance(item, str) and re.fullmatch(r"[a-z_]{1,40}", item) for item in value
    ):
        raise Refused(400, f"{name} is invalid.")
    return value


def live_company(name):
    company = allowed_company(name)
    # The same rights as for the drafts, because the list also contains uploaded invoices.
    for right in ("read", "create"):
        frappe.has_permission(purchase_invoices.INVOICE, right, throw=True)
    # People with these rights could otherwise take changes away from BillCraft, or answer for it.
    frappe.has_permission(live.CONNECTION, "write", throw=True)
    return company


# What BillCraft needs to know about each kind of request.
REQUESTS = {
    client.UPLOAD_REQUEST: uploads.describe, unlinked.FIND: links.describe_search, unlinked.LINK: links.describe,
    vendors.FIND: supplier_sync.describe_search, **dict.fromkeys(vendors.ACTIONS, supplier_sync.describe),
}  # fmt: skip


@endpoint("POST")
def changes():
    data = body()
    company = live_company(data.get("company"))
    reader, position, wait = data.get("reader"), data.get("position"), data.get("wait")
    if not isinstance(reader, str) or not re.fullmatch(r"[\w-]{1,100}", reader, re.ASCII):
        raise Refused(400, "reader is invalid.")
    if position is not None and (not isinstance(position, str) or len(position) > 100):
        raise Refused(400, "position is invalid.")
    if type(wait) is not int or wait < 0:
        raise Refused(400, "wait is invalid.")
    accepted = codes(data.get("accepts"), "accepts")
    return live.read(company, reader, position, min(wait, live.MAX_WAIT), accepted, REQUESTS)


@endpoint("POST")
def results():
    data = body()
    company = live_company(data.get("company"))
    found = data.get("results")
    if not isinstance(found, list) or len(found) > live.ROWS:
        raise Refused(400, "results is invalid.")
    for result in found:
        if not isinstance(result, dict) or not isinstance(result.get("request"), str):
            raise Refused(400, "results is invalid.")
        codes([result.get("outcome")], "outcome")
        if not all(result.get(name) is None or isinstance(result[name], str) for name in ("document", "reason")):
            raise Refused(400, "results is invalid.")
    live.finish(company, found, {
        client.UPLOAD_REQUEST: uploads.fetched,
        unlinked.FIND: functools.partial(links.searched, company),
        unlinked.LINK: links.answered,
        vendors.FIND: functools.partial(supplier_sync.searched, company),
        **dict.fromkeys(vendors.ACTIONS, supplier_sync.answered),
    })
    return {}


@endpoint("POST")
def overview():
    data = body()
    company = live_company(data.get("company"))
    reader, found = data.get("reader"), data.get("overview")
    if not isinstance(reader, str) or "overview" not in data or not (found is None or isinstance(found, dict)):
        raise Refused(400, "reader or overview is invalid.")
    live.store_overview(company, reader, found)
    return {}


@endpoint("POST")
def read_vendors():
    data = body()
    # Everybody can see a shared record, but this shows the bank accounts of all suppliers.
    company = live_company(data.get("company"))
    return {"vendors": suppliers.read(company, data.get("ids"))}


@endpoint("GET")
def list_vendors():
    query = frappe.request.args
    return suppliers.every(live_company(query.get("company")), query.get("cursor"))


@endpoint("POST")
def update_vendor():
    data = body()
    # Without the right for the connection, somebody else than BillCraft could use this.
    company = live_company(data.get("company"))
    return {"vendor": suppliers.update(company, data.get("expected"), data.get("values"))}


@endpoint("GET")
def upload():
    company = live_company(frappe.request.args.get("company"))
    name = frappe.db.get_value(
        live.CHANGE,
        {"name": frappe.request.args.get("request") or "", "company": company, "kind": client.UPLOAD_REQUEST},
        "reference",
    )
    content = name and frappe.db.exists(uploads.UPLOAD, name) and uploads.stored_content(
        frappe.get_doc(uploads.UPLOAD, name))  # fmt: skip
    if not content:
        # Not a 404, because that would mean that this app is missing.
        raise Refused(409, "The file is no longer there.")
    return Response(content, 200, mimetype="application/pdf")
