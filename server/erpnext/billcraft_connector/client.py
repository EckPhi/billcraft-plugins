"""Sends PDFs to BillCraft's inbox, and tells BillCraft what changed in the ERP. The ERPNext app and the Odoo module contain the same copy of this file."""

import http.client
import ipaddress
import json
import ssl
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlsplit

MAX_SIZE = 20 * 1024 * 1024
TIMEOUT = 60
# BillCraft only notes a change, so a slow answer means that it is not available.
NOTIFY_TIMEOUT = 15
# `mode=scan` puts the file in the inbox. Without it, BillCraft would accept the invoice without a review.
UPLOAD = "/api/documents/upload?mode=scan"
CHANGES = "/api/erp-changes"
# BillCraft accepts this many periods and this many invoices in one request.
MAX_ITEMS = 100

ACCEPTED, DUPLICATE, FAILED = "accepted", "duplicate", "failed"
# Where the invoice of a file is that BillCraft already has.
IN_INBOX, IN_INVOICES, IGNORED = KNOWN = "pending", "accepted", "ignored"
DELETED = "deleted"
# Reasons of a failure. Another attempt can help with these, and is always safe, because BillCraft
# recognises a PDF that it already has.
UNREACHABLE, UNCONFIRMED, BUSY = "unreachable", "unconfirmed", "busy"
TEMPORARY = (UNREACHABLE, UNCONFIRMED, BUSY)
# These need a change of the settings or the file first.
CREDENTIAL, PERMISSION, ADDRESS, TOO_LARGE, REJECTED = (
    "credential", "permission", "address", "too_large", "rejected",
)  # fmt: skip
# This BillCraft is too old for change notifications.
UNSUPPORTED = "unsupported"
# The kind of request that asks BillCraft to fetch a file.
UPLOAD_REQUEST = "upload"
# What only a BillCraft that fetches the file itself reports.
NOT_ALLOWED, MISSING = "not_allowed", "missing"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect could send the file and the credential to another server."""

    def redirect_request(self, *args):
        return None


def is_loopback(host):
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def clean_address(address):
    """The address without a slash at the end. Raises ValueError if BillCraft must not be called there."""
    address = (address or "").strip().rstrip("/")
    parts = urlsplit(address)
    parts.port  # Raises ValueError if it is not a number.
    if not parts.hostname or parts.username is not None or parts.query or parts.fragment:
        raise ValueError("not an address")
    if any(character.isspace() or not character.isprintable() for character in address) or not address.isascii():
        raise ValueError("not an address")
    if parts.scheme != "https" and not (parts.scheme == "http" and is_loopback(parts.hostname)):
        raise ValueError("not HTTPS")
    return address


def clean_credential(credential):
    """The credential without the line break of BillCraft's file. Raises ValueError if it cannot be one."""
    credential = (credential or "").strip()
    if not credential or len(credential) > 4096 or not all("!" <= character <= "~" for character in credential):
        raise ValueError("not a credential")
    return credential


def refusal(content):
    """Why BillCraft's inbox cannot take this file, or None."""
    if len(content) > MAX_SIZE:
        return TOO_LARGE
    return None if content.startswith(b"%PDF-") else REJECTED


def send(address, credential, content):
    """Upload a PDF. Returns the state, the reason of a failure or the place of a duplicate, and the document ID."""
    if reason := refusal(content):
        return FAILED, reason, None
    boundary = uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="invoice.pdf"\r\n'
        "Content-Type: application/pdf\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    status, reply = post(clean_address(address) + UPLOAD, credential, body, f"multipart/form-data; boundary={boundary}")
    if status != 200:
        return FAILED, failure(status), None
    if not isinstance(reply, dict) or not isinstance(reply.get("id"), str) or not isinstance(reply.get("duplicate"), bool):
        # Something else answers at this address, for example a sign-in page.
        return FAILED, ADDRESS, None
    document = reply["id"][:140]
    if not reply["duplicate"]:
        return ACCEPTED, None, document
    return DUPLICATE, place(reply), document


def result(answer):
    """What `send` returns, for a file that BillCraft has fetched itself."""
    outcome, reason, document = answer["outcome"], answer.get("reason"), (answer.get("document") or "")[:140] or None
    if outcome == "done":
        return ACCEPTED, None, document
    if outcome == "known":
        return DUPLICATE, reason if reason in (*KNOWN, DELETED) else None, document
    if outcome == "refused":
        return FAILED, {"rejected": REJECTED, "missing": MISSING}.get(reason, BUSY), None
    return FAILED, NOT_ALLOWED if outcome == "not_allowed" else UNSUPPORTED, None


def place(reply):
    """Where the invoice of a duplicate is, or None if BillCraft does not say it completely."""
    if reply.get("deleted") is True:
        return DELETED
    # An older BillCraft does not say whether the invoice was deleted, so its status could mislead.
    return reply.get("status") if reply.get("deleted") is False and reply.get("status") in KNOWN else None


def check(address, credential):
    """The reason why uploads would fail, or None. Sends no file."""
    status, _ = post(clean_address(address) + UPLOAD, credential, b"", "application/octet-stream")
    # BillCraft checks the credential first, and then misses the file.
    return None if status == 400 else failure(status)


def combine(changes, limit=MAX_ITEMS):
    """What fits into one message, and the keys of the changes that it covers.

    A change is a tuple: its key, the bank account with the booking date, and the invoice. Either the bank
    account or the invoice is None. BillCraft reads whole months, so one period for each month is enough.
    """
    periods, invoices, covered = {}, {}, []
    for key, account, day, invoice in changes:
        if invoice is not None:
            target, item, value = invoices, invoice, invoice
        else:
            target, item, day = periods, (account, str(day)[:7]), str(day)
            first, last = periods.get(item, (day, day))
            value = min(first, day), max(last, day)
        if item in target or len(target) < limit:
            target[item] = value
            covered.append(key)
    return [
        {"bank_account": account, "from": first, "through": last} for (account, _), (first, last) in periods.items()
    ], list(invoices), covered


def notify(address, credential, company, periods=(), invoices=()):
    """Tell BillCraft what to read again. Returns the reason of a failure, or None.

    Without periods and invoices, this only checks whether BillCraft accepts notifications.
    """
    body = json.dumps({"company": company, "bank_periods": list(periods), "invoices": list(invoices)}).encode()
    status, reply = post(clean_address(address) + CHANGES, credential, body, "application/json", NOTIFY_TIMEOUT)
    if status == 202:
        return None if isinstance(reply, dict) and reply.get("accepted") is True else ADDRESS
    return UNSUPPORTED if status in (404, 405) else failure(status)


def failure(status):
    if isinstance(status, str):
        return status
    if status == 429 or status >= 500:
        return BUSY
    return {401: CREDENTIAL, 403: PERMISSION, 413: TOO_LARGE, 400: REJECTED, 415: REJECTED}.get(status, ADDRESS)


def post(url, credential, body, content_type, timeout=None):
    """The HTTP status, or a reason if there is none, and the parsed reply."""
    handlers = [NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context())]
    if is_loopback(urlsplit(url).hostname):
        # HTTP is only allowed because it stays on this computer.
        handlers.append(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", content_type)
    request.add_unredirected_header("Authorization", f"Bearer {clean_credential(credential)}")
    try:
        with urllib.request.build_opener(*handlers).open(request, timeout=timeout or TIMEOUT) as response:
            content = response.read(1 << 20)
            status = response.status
    except urllib.error.HTTPError as error:
        with error:
            return error.code, None
    except urllib.error.URLError:
        return UNREACHABLE, None
    except (OSError, http.client.HTTPException):
        # The file was sent, but the answer is missing.
        return UNCONFIRMED, None
    try:
        return status, json.loads(content)
    except ValueError:
        return status, None
