"""Sends PDFs to BillCraft's inbox. The ERPNext app and the Odoo module contain the same copy of this file."""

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
# `mode=scan` puts the file in the inbox. Without it, BillCraft would accept the invoice without a review.
UPLOAD = "/api/documents/upload?mode=scan"

ACCEPTED, DUPLICATE, FAILED = "accepted", "duplicate", "failed"
# What BillCraft did with a file that it already has. It does not say whether the invoice was deleted since.
IN_INBOX, IN_INVOICES, IGNORED = KNOWN = "pending", "accepted", "ignored"
# Reasons of a failure. Another attempt can help with these, and is always safe, because BillCraft
# recognises a PDF that it already has.
UNREACHABLE, UNCONFIRMED, BUSY = "unreachable", "unconfirmed", "busy"
TEMPORARY = (UNREACHABLE, UNCONFIRMED, BUSY)
# These need a change of the settings or the file first.
CREDENTIAL, PERMISSION, ADDRESS, TOO_LARGE, REJECTED = (
    "credential", "permission", "address", "too_large", "rejected",
)  # fmt: skip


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
    status, reply = post(address, credential, body, f"multipart/form-data; boundary={boundary}")
    if status != 200:
        return FAILED, failure(status), None
    if not isinstance(reply, dict) or not isinstance(reply.get("id"), str) or not isinstance(reply.get("duplicate"), bool):
        # Something else answers at this address, for example a sign-in page.
        return FAILED, ADDRESS, None
    document = reply["id"][:140]
    if not reply["duplicate"]:
        return ACCEPTED, None, document
    return DUPLICATE, reply.get("status") if reply.get("status") in KNOWN else None, document


def check(address, credential):
    """The reason why uploads would fail, or None. Sends no file."""
    status, _ = post(address, credential, b"", "application/octet-stream")
    # BillCraft checks the credential first, and then misses the file.
    return None if status == 400 else failure(status)


def failure(status):
    if isinstance(status, str):
        return status
    if status == 429 or status >= 500:
        return BUSY
    return {401: CREDENTIAL, 403: PERMISSION, 413: TOO_LARGE, 400: REJECTED, 415: REJECTED}.get(status, ADDRESS)


def post(address, credential, body, content_type):
    """The HTTP status, or a reason if there is none, and the parsed reply."""
    address = clean_address(address)
    handlers = [NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context())]
    if is_loopback(urlsplit(address).hostname):
        # HTTP is only allowed because it stays on this computer.
        handlers.append(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(address + UPLOAD, data=body, method="POST")
    request.add_header("Content-Type", content_type)
    request.add_unredirected_header("Authorization", f"Bearer {clean_credential(credential)}")
    try:
        with urllib.request.build_opener(*handlers).open(request, timeout=TIMEOUT) as response:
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
