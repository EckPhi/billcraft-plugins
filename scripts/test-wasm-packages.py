#!/usr/bin/env python3
"""Install built Wasm packages in a disposable BillCraft server and run them against local services.

BillCraft must be built with `--no-default-features --features package-test`. That build sends
requests for the endpoints in a package's manifest to the test services started here, and refuses
other addresses. Every package needs a scenario in SCENARIOS. No real credentials are used.
"""
import argparse
import base64
from contextlib import contextmanager
from email.parser import BytesParser
from email.policy import HTTP
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import billcraft_server

ENDPOINTS = "BILLCRAFT_TEST_ENDPOINTS"
GRANTS = "BILLCRAFT_SUPPLIER_HTTPS_GRANTS"
PDF = b"%PDF-1.7\npackage test"
KEY = "made-up-key"
INVOICE = {"type": "invoice", "invoice_id": "INV/1", "vendor": "Example & Co", "date": "2026-12-24",
           "amount": 119.5, "currency": "USD"}
# The name that BillCraft gives the PDF of this invoice.
FILENAME = "INV_1.pdf"


class CheckFailed(Exception):
    pass


def check(what, actual, expected):
    if actual != expected:
        raise CheckFailed(f"{what}\n    expected: {expected!r}\n    actual:   {actual!r}")


class Service:
    """A local HTTP service that records requests and sends the prepared replies in order.

    A reply is a status and a body, and optionally headers.
    """

    def __init__(self):
        self.replies = []
        self.requests = []
        # What BillCraft sends to these paths by itself, at any time. A 404 keeps it quiet for some minutes.
        self.background = {}
        service = self

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path in service.background:
                    service.background[self.path].append(json.loads(body))
                    self.send_error(404)
                    return
                service.requests.append({
                    "request": f"{self.command} {self.path}", "headers": self.headers, "body": body})
                # An unexpected request is reported by `take`.
                status, reply, *more = service.replies.pop(0) if service.replies else (500, "unexpected request")
                if callable(reply):
                    reply = reply(body)
                data = (reply if isinstance(reply, str) else json.dumps(reply)).encode()
                self.send_response(status)
                for name, value in more[0].items() if more else ():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_request

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def prepare(self, *replies):
        self.replies[:] = replies
        self.requests.clear()

    def take(self, what, *expected):
        """Compare the requests since `prepare`. Only the expected headers are compared.

        `json` can be a function that checks the content itself, and `body` a pattern.
        """
        actual = [summary(request, wanted.get("headers", {}))
                  for request, wanted in zip(self.requests, expected)]
        check(f"{what}: requests", [request["request"] for request in self.requests],
              [wanted["request"] for wanted in expected])
        for request, wanted in zip(actual, expected):
            if callable(wanted.get("json")):
                wanted["json"](request["json"])
                wanted = {**wanted, "json": request["json"]}
            pattern = wanted.get("body")
            if isinstance(pattern, re.Pattern) and pattern.fullmatch(request.get("body", "")):
                wanted = {**wanted, "body": request["body"]}
            check(f"{what}: {wanted['request']}", request, {"headers": {}, **wanted})

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def summary(request, headers):
    result = {"request": request["request"],
              "headers": {name: request["headers"].get(name) for name in headers}}
    kind = request["headers"].get_content_type() if request["headers"].get("Content-Type") else None
    if kind == "multipart/form-data":
        result["form"] = form(request["headers"]["Content-Type"], request["body"])
    elif kind == "application/json":
        result["json"] = json.loads(request["body"])
    elif request["body"]:
        result["body"] = request["body"].decode()
    return result


def form(content_type, body):
    """Return the text fields, and the files as (file name, content type, content). A repeated field is a list."""
    message = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body)
    fields = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        content = part.get_payload(decode=True)
        value = ((part.get_filename(), part.get_content_type(), content)
                 if part.get_filename() else content.decode())
        if name in fields:
            previous = fields[name]
            fields[name] = [*(previous if isinstance(previous, list) else [previous]), value]
        else:
            fields[name] = value
    return fields


class Session:
    """The API calls that the scenarios need, for one package and its test service."""

    def __init__(self, client, service, plugin, entry_id, document, install):
        self.client = client
        self.service = service
        self.plugin = plugin
        self.entry_id = entry_id
        self.document = document
        self.install = install

    def call(self, method, path, body=None):
        return call(self.client, method, path, body)

    def new_organization(self):
        """Return a session for a new organization, which has its own activation and lookup allowance."""
        client = self.with_plugin("Second organization")
        document = add_document(client)
        call(client, "POST", "/api/documents/status", {"ids": [document], "status": "pending"})
        return Session(client, self.service, self.plugin, self.entry_id, document, self.install)

    def with_plugin(self, name):
        """Create an organization that has the plugin. Before 2.18.0, all organizations share their plugins."""
        organization = self.call("POST", "/api/orgs", {"name": name})["id"]
        client = self.client.for_organization(organization)
        if not any(entry["id"] == self.entry_id for entry in call(client, "GET", "/api/plugins")):
            check("plugin ID", self.install(client)["id"], self.entry_id)
        return client

    def destination(self, fields):
        """Every delivery gets its own destination, so an earlier result cannot affect it."""
        # Without `manual_only`, BillCraft would also send the document when it is accepted again.
        destination = {"type": self.plugin, "fields": fields, "manual_only": True}
        return self.call("POST", "/api/destinations", destination)["id"]

    # BillCraft itself rejects invalid settings, and may word the error differently in each version that
    # is tested. These two checks therefore compare only the status, so pass otherwise valid fields.
    def expect_unsaved(self, what, fields):
        self.expect_rejected(what, "/api/destinations", {"type": self.plugin, "fields": fields})

    def expect_untested(self, what, fields):
        self.expect_rejected(what, f"/api/destinations/{self.destination(fields)}/test")

    def expect_rejected(self, what, path, body=None):
        self.service.prepare()
        status, reply = self.client.request("POST", path, body)
        if status != 400:
            raise CheckFailed(f"{what}: expected status 400, but got {status}: {reply}")
        self.service.take(what)

    def test_connection(self, what, fields, expected, *replies, requests=()):
        destination = self.destination(fields)
        self.service.prepare(*replies)
        check(what, self.client.request("POST", f"/api/destinations/{destination}/test"), expected)
        self.service.take(what, *requests)

    def deliver(self, what, fields, *replies, requests, **expected):
        """Export the document and compare the recorded result, without its timestamp."""
        destination = self.destination(fields)
        self.service.prepare(*replies)
        export = {"ids": [self.document], "destination_id": destination}
        report = self.call("POST", "/api/documents/export", export)
        check(f"{what}: queued", report.get("queued"), True)
        deadline = time.monotonic() + 60
        while True:
            documents = self.call("GET", "/api/documents")
            record = next(doc for doc in documents if doc["id"] == self.document)["exports"].get(destination, {})
            if record.get("status") in ("completed", "failed"):
                break
            if time.monotonic() > deadline:
                raise CheckFailed(f"{what}: no result after 60 seconds: {record or report}")
            time.sleep(0.05)
        self.service.take(what, *requests)
        actual = {key: value for key, value in record.items() if key != "timestamp" and value is not None}
        check(f"{what}: result", actual, expected)

    @contextmanager
    def tags(self, *names):
        """The invoice has these tags for a while."""
        tags = [self.call("POST", "/api/tags", {"name": name})["id"] for name in names]
        try:
            for tag in tags:
                self.call("POST", f"/api/documents/{self.document}/tags", {"tag_id": tag})
            yield
        finally:
            for tag in tags:
                self.call("DELETE", f"/api/tags/{tag}")

    def activation(self, **approvals):
        """BillCraft 2.8.0 rejects unknown fields, so pass the ones for terms and contract version 2 only if needed."""
        providers = self.call("GET", "/api/supplier-providers")
        provider = next((entry for entry in providers if entry["id"] == self.entry_id), None)
        if provider is None:
            raise CheckFailed("BillCraft does not list the package as a supplier provider")
        return f"/api/supplier-providers/{self.entry_id}", {
            "enabled": True, "allow_transient_evidence": True, "monthly_limit": None,
            "package_revision": provider["package_revision"], **approvals}

    def activate(self, **approvals):
        self.call("PUT", *self.activation(**approvals))

    def expect_terms_required(self):
        status, reply = self.client.request("PUT", *self.activation())
        if status != 400 or "terms" not in str(reply):
            raise CheckFailed(f"activation without accepting the terms: got status {status}: {reply}")

    def look_up(self, what, seller, replies, requests):
        self.service.prepare(*replies)
        result = self.call("POST", f"/api/documents/{self.document}/supplier-lookup", {
            "provider_id": self.entry_id, "request_id": str(uuid.uuid4()), "seller": seller})
        self.service.take(what, *requests)
        return result

    def lookup(self, what, seller, reply, request, status, candidates=()):
        result = self.look_up(what, seller, [reply], [request])
        found = [{
            "id": candidate["record"]["id"], "holder": (candidate.get("registered_holder") or {}).get("id"),
            "fields": {field["field"]: field["value"] for field in candidate["fields"]},
        } for candidate in result.get("candidates", [])]
        check(f"{what}: result", (result["status"], result.get("reason"), found), (status, None, list(candidates)))
        return result


def call(client, method, path, body=None, content_type=billcraft_server.JSON_TYPE):
    status, reply = client.request(method, path, body, content_type)
    if status != 200:
        raise CheckFailed(f"{method} {path} failed with status {status}: {reply}")
    return reply


def test_lexware(session):
    saved = {"ok": True, "message": "API key saved; it is checked on the first export"}
    session.expect_untested("connection test without a key", {"apiKey": ""})
    session.test_connection("connection test", {"apiKey": KEY}, (200, saved))

    headers = {"Authorization": f"Bearer {KEY}", "Accept": "application/json"}
    create = {"request": "POST /v1/vouchers", "headers": headers, "json": {
        "type": "purchaseinvoice", "voucherStatus": "unchecked", "taxType": "gross",
        "useCollectiveContact": True, "voucherNumber": "INV/1", "contactName": "Example & Co",
        "voucherDate": "2026-12-24", "totalGrossAmount": "119.50"}}
    attach = {"request": "POST /v1/vouchers/voucher-42/files", "headers": headers,
              "form": {"file": (FILENAME, "application/pdf", PDF)}}
    created = (201, {"id": "voucher-42"})
    session.deliver("delivery", {"apiKey": KEY}, created, (202, {}), requests=[create, attach],
                    status="completed", reference="voucher-42")
    session.deliver("rejected key", {"apiKey": KEY}, (401, "wrong key"), requests=[create],
                    status="failed", code="authentication_failed",
                    error="Lexware voucher creation failed: wrong key")
    session.deliver("unclear voucher", {"apiKey": KEY}, (500, "down"), requests=[create],
                    status="failed", code="partial_delivery", existing=[],
                    error="Lexware voucher creation failed: down")
    session.deliver("rejected PDF", {"apiKey": KEY}, created, (400, "bad file"), requests=[create, attach],
                    status="failed", code="partial_delivery", existing=["voucher-42"],
                    error="Lexware file upload failed: bad file")


def test_sevdesk(session):
    fields = {"apiKey": KEY, "defaultTaxRate": 20}
    saved = {"ok": True, "message": "API key saved; it is checked on the first export"}
    session.expect_unsaved("saving a tax rate that is not a number", {**fields, "defaultTaxRate": "a lot"})
    session.expect_untested("connection test without a key", {**fields, "apiKey": ""})
    session.test_connection("connection test", fields, (200, saved))

    headers = {"Authorization": KEY, "User-Agent": "BillCraft"}
    upload = {"request": "POST /api/v1/Voucher/Factory/uploadTempFile", "headers": headers,
              "form": {"file": (FILENAME, "application/pdf", PDF)}}
    save = {"request": "POST /api/v1/Voucher/Factory/saveVoucher", "headers": headers, "json": {
        "voucher": {
            "objectName": "Voucher", "mapAll": True, "voucherDate": "24.12.2026", "supplier": None,
            "supplierName": "Example & Co", "description": "INV/1", "payDate": None, "status": 50,
            "taxRule": {"id": "9", "objectName": "TaxRule"}, "creditDebit": "C", "voucherType": "VOU",
            "currency": "USD", "propertyForeignCurrencyDeadline": "24.12.2026"},
        "voucherPosSave": [{"objectName": "VoucherPos", "mapAll": True, "sumGross": 119.5, "taxRate": 20.0,
                            "net": False}],
        "voucherPosDelete": None, "filename": "stored.pdf"}}
    uploaded = (200, {"objects": {"filename": "stored.pdf"}})
    session.deliver("delivery", fields, uploaded, (201, {"objects": {"voucher": {"id": "42"}}}),
                    requests=[upload, save], status="completed", reference="42")
    session.deliver("rejected key", fields, (401, "wrong key"), requests=[upload],
                    status="failed", code="authentication_failed", error="sevdesk upload failed: wrong key")
    # The upload is temporary, so BillCraft can repeat it without asking.
    session.deliver("failed upload", fields, (500, "down"), requests=[upload],
                    status="failed", code="temporary_failure", error="sevdesk upload failed: down")
    session.deliver("rejected voucher", fields, uploaded, (422, "bad voucher"), requests=[upload, save],
                    status="failed", code="permanent_failure", error="sevdesk voucher creation failed: bad voucher")
    tag = {"request": "POST /api/v1/Tag/Factory/create", "headers": headers}
    saved = (201, {"objects": {"voucher": {"id": "42"}}})
    voucher = {"id": 42, "objectName": "Voucher"}
    tags = [{**tag, "json": {"name": name, "object": voucher}} for name in ("House 1", "Office")]
    with session.tags("House 1", "Office"):
        session.deliver("tags", fields, uploaded, saved, (201, {}), (201, {}), requests=[upload, save, *tags],
                        status="completed", reference="42")
        # The voucher exists, so a tag that fails must not lead to a second one.
        session.deliver("rejected tag", fields, uploaded, saved, (500, "down"), (201, {}),
                        requests=[upload, save, *tags], status="completed", reference="42",
                        note="Sent without the tag House 1. Adding tags failed with status 500")


def test_paperless(session):
    # The address is a setting, so this package reaches the service without a mapping.
    fields = {"url": f"{session.service.origin}/paperless", "apiToken": KEY}
    session.expect_unsaved("saving without an address", {**fields, "url": ""})
    session.expect_unsaved("saving an FTP address", {**fields, "url": "ftp://127.0.0.1"})
    session.expect_untested("connection test without a token", {**fields, "apiToken": ""})

    headers = {"Authorization": f"Token {KEY}", "Accept": "application/json; version=9"}
    probe = {"request": "GET /paperless/api/statistics/", "headers": headers}
    tags = "/paperless/api/tags/"
    find = {"request": f"GET {tags}?name__iexact=BillCraft", "headers": headers}
    session.test_connection("connection test", fields, (200, {"ok": True, "message": "Connected"}),
                            (200, {}), (200, {"results": []}), requests=[probe, find])
    no_tags = ("Connected. Invoices are sent without their tags, because the Paperless user may "
               "not view tags")
    session.test_connection("connection test without a right for tags", fields,
                            (200, {"ok": True, "message": no_tags}), (200, {}), (403, {}), requests=[probe, find])
    session.test_connection("connection test with a rejected token", fields,
                            (400, {"error": "Invalid API token"}), (401, {}), requests=[probe])
    redirected = ("Paperless answered with a redirect (status 301). Check the Paperless address: it may need "
                  "https:// instead of http://, or contain an extra path such as /dashboard. A login page in "
                  "front of Paperless can also cause this")
    # BillCraft must not follow the redirect, so there is only one request.
    redirect = (301, "", {"Location": f"{session.service.origin}/elsewhere"})
    session.test_connection("connection test with a redirect", fields, (400, {"error": redirected}),
                            redirect, requests=[probe])
    send = {"request": "POST /paperless/api/documents/post_document/", "headers": headers, "form": {
        "document": ("Example---Co-INV-1.pdf", "application/pdf", PDF),
        "title": "Example & Co - INV/1", "created": "2026-12-24"}}
    session.deliver("delivery", fields, (200, '"task-1"'), requests=[send],
                    status="completed", reference="task-1")
    session.deliver("rejected token", fields, (401, "wrong token"), requests=[send],
                    status="failed", code="authentication_failed",
                    error="Paperless request failed with status 401: wrong token")
    session.deliver("redirected upload", fields, redirect, requests=[send],
                    status="failed", code="invalid_configuration", error=redirected)
    session.deliver("unclear upload", fields, (502, "down"), requests=[send],
                    status="failed", code="partial_delivery", existing=[],
                    error="Paperless request failed with status 502: down")

    names = ("Büro & Co", "House 1")
    finds = [{"request": f"GET {tags}?name__iexact={name}", "headers": headers}
             for name in ("B%C3%BCro+%26+Co", "House+1")]
    add = {"request": f"POST {tags}", "headers": headers, "json": {"name": "House 1", "matching_algorithm": 0}}
    # Paperless lists the children of a tag too, so a reply can be long.
    children = [{
        "id": 1000 + number, "slug": f"child-{number}", "name": f"Child {number}", "color": "#a6cee3",
        "text_color": "#000000", "match": "", "matching_algorithm": 0, "is_insensitive": True,
        "is_inbox_tag": False, "document_count": 0, "owner": None, "user_can_change": True, "parent": 7,
        "children": []} for number in range(600)]
    found = (200, {"results": [{"id": 7, "name": names[0], "children": children}]})
    unknown = (200, {"results": []})

    def send_with(*ids):
        return {**send, "form": {**send["form"], "tags": list(ids) if len(ids) > 1 else ids[0]}}

    with session.tags(*names):
        session.deliver("tags", fields, found, unknown, (201, {"id": 8}), (200, '"task-2"'),
                        requests=[*finds, add, send_with("7", "8")], status="completed", reference="task-2")
        session.deliver("user that may not view tags", fields, (403, "no"), (200, '"task-3"'),
                        requests=[finds[0], send], status="completed", reference="task-3",
                        note="Sent without the tags Büro & Co, House 1. The Paperless user may not view tags")
        session.deliver("user that may not add tags", fields, found, unknown, (403, "no"), (200, '"task-4"'),
                        requests=[*finds, add, send_with("7")], status="completed", reference="task-4",
                        note="Sent without the tag House 1. The Paperless user may not add new tags")
        # A new tag is no document, so BillCraft can repeat this upload without asking.
        session.deliver("rejected upload after a new tag", fields, unknown, (201, {"id": 9}), found, (503, "busy"),
                        requests=[finds[0], {**add, "json": {**add["json"], "name": names[0]}}, finds[1],
                                  send_with("9", "7")],
                        status="failed", code="service_unavailable",
                        error="Paperless request failed with status 503: busy")
    houses = range(1, 6)
    with session.tags(*(f"House {number}" for number in houses)):
        # Together, these replies are longer than what the basic fuel of the sandbox is enough for.
        lookups = [{**finds[1], "request": f"GET {tags}?name__iexact=House+{number}"} for number in houses]
        session.deliver("tags with many children", fields, *[found for _ in houses], (200, '"task-6"'),
                        requests=[*lookups, send_with(*["7" for _ in houses])], status="completed", reference="task-6")
    many = [f"Tag {number:02}" for number in range(33)]
    with session.tags(*many):
        replies = [reply for number in range(32) for reply in (unknown, (201, {"id": number + 1}))]
        requests = [request for name in many[:32] for request in (
            {"request": f"GET {tags}?name__iexact={name.replace(' ', '+')}", "headers": headers},
            {**add, "json": {**add["json"], "name": name}})]
        session.deliver("more tags than one export sends", fields, *replies, (200, '"task-5"'),
                        requests=[*requests, send_with(*(str(number + 1) for number in range(32)))],
                        status="completed", reference="task-5",
                        note="Sent without the tag Tag 32. BillCraft sends 32 tags at most")


def test_gisa(session):
    seller = {"jurisdiction": "AT", "identifier": {"namespace": "gisa", "value": "000123"},
              "lookup_holder": "Example & Co"}
    request = {
        "request": "POST /gisa-svc-public/GisaPublicV1.svc/xml/Gewerbe",
        "headers": {"Content-Type": "application/xml; charset=utf-8", "Authorization": None, "X-Api-Key": None},
        "body": "<GewerbeRequest><GISAZahl>000123</GISAZahl><Name>Example &amp; Co</Name></GewerbeRequest>"}
    match = """<GewerbeResponse xmlns="urn:example"><Status><Code>0</Code></Status><Gewerbe>
        <GISAZahl>123</GISAZahl><Inhaber><JurPerson><Firmenname>Example &amp; Co</Firmenname>
        <FBNummer>123456a</FBNummer></JurPerson></Inhaber><Standort><Strasse>Example Lane</Strasse>
        <Hausnummer>12</Hausnummer><PLZ>4020</PLZ><Ort>Linz</Ort></Standort></Gewerbe></GewerbeResponse>"""
    session.expect_terms_required()
    session.activate(accept_terms=True)
    session.lookup("match", seller, (200, match), request, "candidates", [{
        "id": "123", "holder": "123456a", "fields": {
            "identifier": "000123", "legal_name": "Example & Co", "trade_location": "Example Lane 12, 4020 Linz"}}])

    def look_up_trade(what, number, reply, holder):
        session.lookup(what, {**seller, "identifier": {"namespace": "gisa", "value": number}},
                       (200, reply.replace("<GISAZahl>123<", f"<GISAZahl>{number}<").replace("Linz", "Leonding")),
                       {**request, "body": request["body"].replace("000123", number)}, "candidates", [{
                           "id": number, "holder": holder, "fields": {
                               "identifier": number, "legal_name": "Example & Co",
                               "trade_location": "Example Lane 12, 4020 Leonding"}}])

    # Another trade with the same Firmenbuch number is a separate record.
    look_up_trade("second trade of the same holder", "456", match, "123456a")
    # GISA sends missing values as empty elements.
    look_up_trade("trade without a Firmenbuch number", "789",
                  match.replace("<FBNummer>123456a</FBNummer>", "<FBNummer/>"), None)
    session.lookup("inactive trade", seller,
                   (200, "<GewerbeResponse><Status><Code>1</Code></Status></GewerbeResponse>"),
                   request, "inactive")
    session.lookup("no result", seller,
                   (200, "<GewerbeResponse><Status><Code>2</Code></Status></GewerbeResponse>"),
                   request, "no_result")
    # The package allows six lookups per minute for each organization, which also accepts the terms itself.
    session = session.new_organization()
    session.expect_terms_required()
    session.activate(accept_terms=True)
    session.lookup("server error", seller, (500, "down"), request, "service_error")
    session.lookup("malformed reply", seller, (200, "<html/>"), request, "service_error")


SOAP = "http://www.w3.org/2003/05/soap-envelope"
FIRMENBUCH = "ns://firmenbuch.justiz.gv.at/Abfrage/v2/Auszug"
FIRMENBUCH_SEARCH = "ns://firmenbuch.justiz.gv.at/Abfrage/SucheFirma"


def test_firmenbuch(session):
    seller = {"jurisdiction": "AT", "identifier": {"namespace": "firmenbuch", "value": "FN 012345 a"}}
    # The request has the day of the lookup, so only its format is known.
    body = re.compile(re.escape(
        f'<soap:Envelope xmlns:soap="{SOAP}" xmlns:fb="{FIRMENBUCH}Request"><soap:Body><fb:AUSZUG_V2_REQUEST>'
        "<fb:FNR>12345a</fb:FNR><fb:STICHTAG>DAY</fb:STICHTAG><fb:UMFANG>Kurzinformation</fb:UMFANG>"
        "</fb:AUSZUG_V2_REQUEST></soap:Body></soap:Envelope>").replace("DAY", r"\d{4}-\d{2}-\d{2}"))
    request = {
        "request": "POST /jop/api/at.gv.justiz.fbw/ws", "body": body,
        "headers": {"Content-Type": "application/soap+xml; charset=utf-8", "Authorization": None, "X-Api-Key": KEY}}

    def extract(content, number="12345 a"):
        def reply(body):
            # The register repeats the requested day.
            day = ElementTree.fromstring(body).findtext(f".//{{{FIRMENBUCH}Request}}STICHTAG")
            return f"""<s:Envelope xmlns:s="{SOAP}" xmlns:f="{FIRMENBUCH}Response"><s:Body>
                <f:AUSZUG_V2_RESPONSE f:FNR="{number}" f:STICHTAG="{day}">{content}</f:AUSZUG_V2_RESPONSE>
                </s:Body></s:Envelope>"""
        return 200, reply

    company = """<f:FIRMA>
        <f:FI_DKZ02 f:AUFRECHT="false"><f:BEZEICHNUNG>Former Name</f:BEZEICHNUNG></f:FI_DKZ02>
        <f:FI_DKZ02 f:AUFRECHT="true"><f:BEZEICHNUNG>Example &amp; Co</f:BEZEICHNUNG></f:FI_DKZ02>
        <f:FI_DKZ03 f:AUFRECHT="true"><f:STELLE>Example Lane 12</f:STELLE><f:PLZ>1010</f:PLZ>
        <f:ORT>Wien</f:ORT></f:FI_DKZ03></f:FIRMA>"""
    session.expect_terms_required()
    session.activate(accept_terms=True)
    # The package allows six lookups per minute.
    result = session.lookup("match", seller, extract(company), request, "candidates", [{
        "id": "12345a", "holder": None, "fields": {
            "identifier": "FN 012345 a", "legal_name": "Example & Co",
            "registered_office": "Example Lane 12, 1010 Wien"}}])
    [candidate] = result["candidates"]
    # The reuse terms require the credit and a visible note of changes and additions.
    check("match: source", candidate["record"]["source"],
          "Republic of Austria, represented by the Ministry of Justice (BMJ), Firmenbuch HVD. "
          "Changed: number format, address joined into one line. Comparison added by BillCraft")
    check("match: VAT evidence", result["vat"], None)
    session.lookup("another company", seller, extract(company, "12345 b"), request, "service_error")
    # The plugin has no separate outcome for a reply without the requested company.
    session.lookup("no result", seller, extract(""), request, "service_error")
    # BillCraft reports every HTTP error except 429 the same way.
    for what, code in [("rejected key", 401), ("denied access", 403), ("unavailable service", 503)]:
        session.lookup(what, seller, (code, "error"), request, "service_error")
    # Another organization has its own limit, accepts the terms itself and has its own key.
    session = session.new_organization()
    path, activation = session.activation(accept_terms=True)
    session.call("PUT", f"{path}/credential", {"package_revision": activation["package_revision"], "credential": KEY})
    session.activate(accept_terms=True)
    search_request = {**request, "body":
        f'<soap:Envelope xmlns:soap="{SOAP}" xmlns:fb="{FIRMENBUCH_SEARCH}Request"><soap:Body><fb:SUCHEFIRMAREQUEST>'
        "<fb:FIRMENWORTLAUT>Example &amp; Co</fb:FIRMENWORTLAUT><fb:EXAKTESUCHE>true</fb:EXAKTESUCHE>"
        "<fb:SUCHBEREICH>1</fb:SUCHBEREICH><fb:GERICHT></fb:GERICHT><fb:RECHTSFORM></fb:RECHTSFORM>"
        "<fb:RECHTSEIGENSCHAFT></fb:RECHTSEIGENSCHAFT><fb:ORTNR></fb:ORTNR></fb:SUCHEFIRMAREQUEST>"
        "</soap:Body></soap:Envelope>"}

    def search(what, reply, status, *found, locality="", more=False):
        session.service.prepare(reply)
        result = session.call("POST", "/api/company-search", {
            "provider_id": session.entry_id, "request_id": str(uuid.uuid4()),
            "seller": {"jurisdiction": "AT", "legal_name": "Example & Co", "locality": locality}})
        session.service.take(what, search_request)
        companies = [(candidate["record"]["id"], *(field["value"] for field in candidate["fields"]))
                     for candidate in result.get("candidates", [])]
        check(f"{what}: result", (result["status"], result.get("more", False), companies), (status, more, list(found)))

    def companies(*rows):
        return 200, f"""<s:Envelope xmlns:s="{SOAP}" xmlns:f="{FIRMENBUCH_SEARCH}Response"><s:Body>
            <f:SUCHEFIRMARESPONSE>{"".join(
                f"<f:ERGEBNIS><f:FNR>{number}</f:FNR><f:STATUS>{status}</f:STATUS><f:NAME>{name}</f:NAME>"
                f"<f:SITZ>{seat}</f:SITZ></f:ERGEBNIS>" for number, status, name, seat in rows)}
            </f:SUCHEFIRMARESPONSE></s:Body></s:Envelope>"""

    several = companies(("012345 a", "", "Example &amp; Co", "Wien"), ("23456b", "", "Example &amp; Co Holding", "Linz"),
                        ("34567c", "gelöscht", "Example &amp; Co Alt", "Wien"))
    search("search with several companies", several, "ambiguous",
           ("12345a", "Example & Co", "Wien"), ("23456b", "Example & Co Holding", "Linz"))
    search("search in one place", several, "candidates", ("12345a", "Example & Co", "Wien"), locality="1010 Wien")
    search("search without a company", companies(), "no_result")
    # BillCraft lists at most 32 companies.
    many = [(f"{number}a", "Example & Co", "Wien") for number in range(10, 50)]
    search("search with too many companies", companies(*(
        (number, "", "Example &amp; Co", seat) for number, _, seat in many)), "ambiguous", *many[:32], more=True)
    search("search with a rejected key", (401, "error"), "service_error")
    search("search with an unreadable reply", (200, "<html/>"), "service_error")


def test_vies(session):
    # Other scenarios may have added organizations after the first one.
    organization = session.call("GET", "/api/orgs")[0]
    session.call("PATCH", f"/api/orgs/{organization['id']}", {"vat_number": "ATU 0000 0009"})
    details = ["legal_name", "street", "postal_code", "city", "company_type"]
    session.activate(accept_terms=True, approved_fields={"match_fields": details, "requester_vat": True})

    def seller(country, number):
        # BillCraft may send the details only for Spain.
        return {"jurisdiction": country, "identifier": {"namespace": "vat", "value": number},
                "legal_name": "Example & Co", "street": "Calle Ejemplo 1", "postal_code": "28001",
                "locality": "Madrid", "company_type": "ES-3"}

    def request(country, number, **submitted):
        return {"request": "POST /taxation_customs/vies/rest-api/check-vat-number",
                "headers": {"Content-Type": "application/json", "Authorization": None, "X-Api-Key": None},
                "json": {"countryCode": country, "vatNumber": number, "requesterMemberStateCode": "AT",
                         "requesterNumber": "U00000009", **submitted}}

    def answer(country, number, valid, **fields):
        return 200, {"countryCode": country, "vatNumber": number, "valid": valid, "requestIdentifier": "",
                     "name": "---", "address": "---", **fields}

    def expect_vat(what, result, validity, reference, matches, observations):
        vat = result.get("vat") or {}
        actual = (result["status"], vat.get("validity"), vat.get("request_reference"),
                  {match["field"]: match["result"] for match in vat.get("matches", [])},
                  [(item["field"], item["value"], item["origin"]) for item in vat.get("respondent_observations", [])])
        check(f"{what}: result", actual, ("checked", validity, reference, matches, observations))

    def expect_failure(what, result, status, reason=None, seconds=None):
        actual = (result["status"], result.get("reason"), result.get("retry_after_seconds"), result.get("vat"))
        check(f"{what}: result", actual, (status, reason, seconds, None))

    # The package allows six lookups per minute. Blocked ones do not count.
    result = session.look_up("valid number", seller("AT", "AT U0000-0001"), [answer(
        "AT", "U00000001", True, requestIdentifier="reference-1", name="Example & Co",
        address="Example Lane 12\n4020 Linz")], [request("AT", "U00000001")])
    expect_vat("valid number", result, "valid", "reference-1", {}, [
        ("legal_name", "Example & Co", "returned"), ("registered_office", "Example Lane 12, 4020 Linz", "returned")])

    result = session.look_up("invalid number", seller("DE", "DE000000001"),
                             [answer("DE", "000000001", False)], [request("DE", "000000001")])
    expect_vat("invalid number", result, "invalid", None, {}, [])

    submitted = {"traderName": "Example & Co", "traderStreet": "Calle Ejemplo 1", "traderPostalCode": "28001",
                 "traderCity": "Madrid", "traderCompanyType": "ES-3"}
    results = {f"{name}Match": "INVALID" if name == "traderName" else "VALID" for name in submitted}
    result = session.look_up("Spanish details", seller("ES", "ESB-00 000000"),
                             [answer("ES", "B00000000", True, **submitted, **results)],
                             [request("ES", "B00000000", **submitted)])
    expect_vat("Spanish details", result, "valid", None,
               {field: "invalid" if field == "legal_name" else "valid" for field in details}, [
                   ("legal_name", "Example & Co", "echoed"),
                   ("registered_office", "Calle Ejemplo 1, 28001 Madrid", "echoed")])

    result = session.look_up("number in another format", seller("AT", "ATU000000O1"), [], [])
    expect_failure("number in another format", result, "not_checked")

    def error(code):
        return 200, {"actionSucceed": False, "errorWrappers": [{"error": code}]}

    result = session.look_up("throttled country", seller("DK", "DK00000001"),
                             [error("MS_MAX_CONCURRENT_REQ")], [request("DK", "00000001")])
    expect_failure("throttled country", result, "unavailable", seconds=60)
    result = session.look_up("paused country", seller("DK", "DK00000002"), [], [])
    expect_failure("paused country", result, "unavailable", "provider_cooldown")
    # Another country still works, until the whole service needs a pause.
    result = session.look_up("throttled service", seller("FR", "FR00000000001"),
                             [error("GLOBAL_MAX_CONCURRENT_REQ")], [request("FR", "00000000001")])
    expect_failure("throttled service", result, "unavailable", seconds=60)
    result = session.look_up("paused service", seller("IT", "IT00000000001"), [], [])
    expect_failure("paused service", result, "unavailable", "provider_cooldown")


def test_erp(session):
    """Connect an ERP adapter and send a draft with its PDF. All adapters use the same server protocol."""
    # Each ERP needs its own organization, because an organization connects only one.
    session = session.new_organization()
    adapter = next(entry for entry in session.call("GET", "/api/erp-connection")["adapters"]
                   if entry["id"] == session.entry_id)
    paths = {endpoint["name"]: f"{endpoint['method']} {endpoint['path']}" for endpoint in adapter["endpoints"]}
    authorization = {"Authorization": {"bearer": "Bearer ", "token": "token "}[adapter["authorization"]] + KEY}

    def request(operation, query="", **expected):
        return {"request": paths[operation] + query, "headers": authorization, **expected}

    def revision():
        return session.call("GET", "/api/erp-connection")["connection"]["revision"]

    [document] = session.call("GET", "/api/documents")
    vendor = document["vendor_id"]
    session.call("POST", "/api/documents/status", {"ids": [session.document], "status": "accepted", "incomplete": True})

    session.call("PUT", "/api/erp-connection", {
        "revision": None, "package": session.entry_id, "origin": erp_origin(session.plugin), "company": "Company 1"})
    session.call("PUT", "/api/erp-connection/credential", {"revision": revision(), "credential": KEY})
    # The live connection starts at once. test-erp-transfer.py uses it with a real ERP.
    _method, path = paths["read_changes"].split()
    changes = session.service.background.setdefault(path, [])
    changes.clear()
    session.call("PUT", "/api/erp-connection/enabled", {
        "enabled": True, "revision": revision(), "package_revision": adapter["package_revision"]})

    health = {"state": "ready", "provider_version": "Example ERP 1", "observed_at": "2026-12-28T10:00:00Z"}
    for what, status, outcome in [("rejected key", 401, "credential_rejected"), ("missing module", 404, "endpoint_missing"),
                                  ("connection", 200, "connected")]:
        session.service.prepare((status, health if status == 200 else "error"))
        result = session.call("POST", "/api/erp-connection/test", {"revision": revision()})
        check(f"{what}: outcome", result["connection"]["last_test"]["outcome"], outcome)
        session.service.take(what, request("health", "?company=Company+1"))

    deadline = time.monotonic() + 10
    while not changes and time.monotonic() < deadline:
        time.sleep(0.05)
    check("live connection", [{**sent, "reader": bool(sent["reader"])} for sent in changes],
          [{"company": "Company 1", "reader": True, "position": None, "wait": 25, "accepts": []}])

    record = {"id": "17", "label": "Example & Co", "detail": None, "url": None}
    resolve = request("resolve_vendor", json={"company": "Company 1", "kind": "vendor", "ids": ["17"]})
    session.service.prepare((200, {"records": [record]}))
    session.call("PUT", "/api/erp-mappings", {"revision": revision(), "subject": "vendor", "id": vendor, "target": "17"})
    session.service.take("vendor mapping", resolve)

    search = request("find_invoices", f"?company=Company+1&credit_notes=1&document={session.document}&invoice_number=INV%2F1&vendor=17")
    session.service.prepare((200, {"records": [record]}), (200, {"matches": []}))
    [invoice] = session.call("POST", "/api/erp-preview", {"revision": revision(), "ids": [session.document]})["invoices"]
    session.service.take("preview", resolve, search)
    if not invoice.get("transfer_token"):
        raise CheckFailed(f"preview: the invoice cannot be sent: {invoice}")

    digest = hashlib.sha256(PDF).hexdigest()
    # BillCraft sends the digits that the reviewed amount has.
    total = {"amount": "119.5", "currency": "USD", "scale": 1}
    snapshot = {"id": "42", "revision": "r1", "state": "draft", "document": session.document, "url": None, "vendor": "17",
                "tags": [], "invoice_number": "INV/1", "invoice_date": "2026-12-24", "posting_date": None,
                "due_date": None, "service_period": None, "total": total, "subtotal": None, "taxes": [],
                "payment": None, "attachments": []}
    # The worker repeats the preview's checks before it writes.
    session.service.prepare(
        (200, {"records": [record]}), (200, {"matches": []}), (200, {"invoice": {"id": "42", "revision": "r1"}}),
        (200, {"invoice": snapshot}), (200, {"attachment": {"id": "7", "sha256": digest}}))
    session.call("POST", "/api/erp-transfers", {"tokens": [invoice["transfer_token"]]})
    deadline = time.monotonic() + 30
    while True:
        view = session.call("GET", f"/api/erp-transfers/{session.document}")
        if view["phase"] == "complete" or view["error"]:
            break
        if time.monotonic() > deadline:
            raise CheckFailed(f"transfer: no result after 30 seconds: {view}")
        time.sleep(0.05)
    draft = {"company": "Company 1", "document": session.document, "document_sha256": digest, "expected": None,
             "vendor": "17", "tags": [], "invoice_number": "INV/1", "invoice_date": "2026-12-24", "posting_date": None,
             "due_date": None, "service_period": None, "total": total, "subtotal": None, "taxes": [], "payment": None}
    keys = [sent["headers"].get("Idempotency-Key") for sent in session.service.requests]
    content_digest = base64.b64encode(hashlib.sha256(PDF).digest()).decode()
    upload = request("attach_original", f"?company=Company+1&document={session.document}&file_name={session.document}.pdf&invoice=42",
                     body=PDF.decode())
    upload["headers"] = {**authorization, "Content-Type": "application/pdf", "Content-Digest": f"sha-256=:{content_digest}:"}
    session.service.take("transfer", resolve, search, request("upsert_invoice", json=draft),
                         request("read_invoice", "?company=Company+1&credit_notes=1&id=42"), upload)
    check("transfer: which requests have a key", [key is not None for key in keys], [False, False, True, False, True])
    check("transfer: result", (view["phase"], view["error"], view["record"], view["attachment"]), ("complete", None, "42", "7"))


def blank_pdf(pages):
    """OCR needs a PDF whose pages BillCraft can count."""
    kids = b" ".join(b"%d 0 R" % number for number in range(3, 3 + pages))
    objects = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[%s]/Count %d>>" % (kids, pages),
               *[b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 100 200]>>"] * pages]
    data, offsets = b"%PDF-1.7\n", []
    for number, content in enumerate(objects, 1):
        offsets.append(len(data))
        data += b"%d 0 obj%sendobj\n" % (number, content)
    size = len(objects) + 1
    entries = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return (data + b"xref\n0 %d\n0000000000 65535 f \n" % size + entries
            + b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (size, len(data)))


OCR_PDF = blank_pdf(1)
# What the services read on the page: the label, the value and what BillCraft makes of it.
SLIP = {"payee": ("Empfänger: ", "Example GmbH", "Example GmbH"), "iban": ("IBAN: ", "AT61 1904 3002 3457 3201", "AT611904300234573201"),
        "amount": ("Betrag: EUR ", "119,50", "119.50"), "reference": ("Zahlungsreferenz: ", "001234", "001234")}
SLIP_LINES = ["Zahlungsanweisung", *(label + value for label, value, _ in SLIP.values())]


def recognize(session, what, address, values, replies, requests, model=None, error=None, pdf=OCR_PDF):
    """Analyze a PDF in a new organization. It ends with the values on the slip, or with `error`."""
    client = session.with_plugin(what)
    document = add_document(client, pdf)
    settings = {"enabled": True, "plugin": session.plugin, "values": values, "address": address,
                "key_env": OCR_KEYS[session.plugin][0]}
    saved = call(client, "PUT", "/api/payment-ocr", settings)
    check(f"{what}: ready", (saved["key_configured"], saved["approval_required"], saved["problem"]), (True, False, None))
    session.service.prepare(*replies)
    call(client, "POST", f"/api/documents/{document}/payment/analyze", {})
    deadline = time.monotonic() + 60
    while True:
        result = call(client, "GET", f"/api/documents/{document}/payment")
        if result["status"] not in ("queued", "processing"):
            break
        if time.monotonic() > deadline:
            raise CheckFailed(f"{what}: no result after 60 seconds: {result}")
        time.sleep(0.05)
    session.service.take(what, *requests)
    if error:
        # BillCraft still looks for QR codes in the PDF, so this is a warning.
        shown = " ".join([result["error"] or "", *result["analysis"]["warnings"]])
        if error not in shown or "unexpected" in shown:
            raise CheckFailed(f"{what}: expected an error with {error!r}, but got {shown!r}")
        if not requests:
            check(f"{what}: counted pages", call(client, "GET", "/api/payment-ocr")["pages_used"], 0)
        return
    check(f"{what}: error", result["error"], None)
    analysis = result["analysis"]
    if len(analysis["instructions"]) != 1:
        raise CheckFailed(f"{what}: expected one slip, but got {analysis['instructions']}. Warnings: {analysis['warnings']}")
    [slip] = analysis["instructions"]
    printed = {name: slip["printed"][name]["value"] for name in SLIP}
    check(f"{what}: slip", printed, {name: value for name, (_, _, value) in SLIP.items()})
    check(f"{what}: model", analysis["model"], model)
    check(f"{what}: page", slip["printed"]["amount"]["evidence"]["page"], 1)
    check(f"{what}: counted pages", call(client, "GET", "/api/payment-ocr")["pages_used"], 1)


def test_mistral(session):
    def answer(body):
        schema = json.loads(body)["document_annotation_format"]["json_schema"]["schema"]
        names = schema["properties"]["instructions"]["items"]["properties"]["fields"]["required"]
        fields = {name: {"state": "absent", "raw": "", "quote": ""} for name in names}
        fields |= {name: {"state": "value", "raw": value, "quote": label + value} for name, (label, value, _) in SLIP.items()}
        annotation = {"classification": "standalone_slip", "invoice_payments": [], "qr_locations": [],
                      "instructions": [{"page": 1, "label": SLIP_LINES[0], "fields": fields}]}
        return {"model": "mistral-ocr-4-1", "document_annotation": json.dumps(annotation),
                "pages": [{"index": 0, "markdown": "\n".join(SLIP_LINES)}]}

    def check_request(request):
        # The schema depends on the fields that BillCraft offers, so this only checks some of it.
        pdf = f"data:application/pdf;base64,{base64.b64encode(OCR_PDF).decode()}"
        check("document", request["document"], {"type": "document_url", "document_url": pdf})
        check("options", (request["model"], request["pages"], request["include_image_base64"]), ("mistral-ocr-4-1", [0], False))
        schema = request["document_annotation_format"]["json_schema"]["schema"]
        check("line items", schema["properties"]["invoice_detail"]["properties"]["items"]["type"], "array")

    sent = {"request": "POST /v1/ocr", "headers": {"Authorization": f"Bearer {KEY}"}, "json": check_request}
    recognize(session, "EU", "https://api.eu.mistral.ai/v1/ocr", {"region": "eu"}, [(200, answer)], [sent], model="mistral-ocr-4-1")
    recognize(session, "too many requests", "https://api.mistral.ai/v1/ocr", {"region": "global"}, [(429, "unexpected")], [sent], error="429")


def test_azure(session):
    origin = f"https://{session.plugin}.cognitiveservices.azure.com"
    values = {"endpoint": origin, "tier": "f0"}
    model = "/documentintelligence/documentModels/prebuilt-layout"
    version = "api-version=2024-11-30"
    key = {"Ocp-Apim-Subscription-Key": KEY}
    submit = {"request": f"POST {model}:analyze?{version}", "headers": key,
              "json": {"base64Source": base64.b64encode(OCR_PDF).decode()}}
    result = {"request": f"GET {model}/analyzeResults/1?{version}", "headers": key}
    accepted = (202, "", {"Operation-Location": f"{origin}{model}/analyzeResults/1?{version}"})
    lines = [{"content": line, "polygon": [1, number, 5, number, 5, number + 0.5, 1, number + 0.5]}
             for number, line in enumerate(SLIP_LINES, 1)]
    done = {"status": "succeeded", "analyzeResult": {"pages": [{"pageNumber": 1, "width": 8, "height": 11, "lines": lines}]}}
    recognize(session, "result after waiting", origin, values,
              [accepted, (200, {"status": "running"}, {"Retry-After": "1"}), (200, done)], [submit, result, result],
              model="azure:prebuilt-layout:2024-11-30")
    recognize(session, "failed analysis", origin, values, [accepted, (200, {"status": "failed", "error": "unexpected"})],
              [submit, result], error="The analysis failed")
    # F0 would silently read only the first two pages.
    recognize(session, "too many pages", origin, values, [], [], error="up to 2 pages", pdf=blank_pdf(3))


def test_google(session):
    address = "https://eu-documentai.googleapis.com"
    values = {"region": "eu", "project": "project-1", "processor": "abc", "version": "v1"}
    processor = "/v1/projects/project-1/locations/eu/processors/abc"
    authorization = {"Authorization": "Bearer made-up-token"}
    token = (200, {"access_token": "made-up-token", "expires_in": 3600, "token_type": "Bearer"})
    sign_in = {"request": "POST /token", "body": re.compile("grant_type=.*jwt-bearer&assertion=.+")}
    lookup = {"request": f"GET {processor}", "headers": authorization}
    process = {"request": f"POST {processor}/processorVersions/v1:process", "headers": authorization, "json": {
        "rawDocument": {"content": base64.b64encode(OCR_PDF).decode(), "mimeType": "application/pdf"},
        "skipHumanReview": True, "fieldMask": "text,pages.pageNumber,pages.dimension,pages.lines,pages.transforms,error"}}
    text, lines = "", []
    for line in SLIP_LINES:
        start, text = len(text), f"{text}{line}\n"
        lines.append({"layout": {"textAnchor": {"textSegments": [{"startIndex": str(start), "endIndex": str(len(text))}]}}})
    document = {"document": {"text": text, "pages": [{"pageNumber": 1, "lines": lines}]}}
    recognize(session, "OCR processor", address, values, [token, (200, {"type": "OCR_PROCESSOR"}), (200, document)],
              [sign_in, lookup, process], model="google:document-ocr:v1")
    recognize(session, "other processor", address, values, [token, (200, {"type": "INVOICE_PROCESSOR"})],
              [sign_in, lookup], error="OCR_PROCESSOR")


def test_docling(session):
    origin = ocr_origin(session.plugin)
    form = {"to_formats": "json", "image_export_mode": "placeholder", "do_ocr": "true", "pipeline": "standard",
            "include_images": "false", "include_page_images": "false", "do_picture_description": "false",
            "do_code_enrichment": "false", "do_formula_enrichment": "false", "document_timeout": "80",
            "ocr_preset": "german", "files": ("document.pdf", "application/pdf", OCR_PDF)}
    convert = {"request": "POST /v1/convert/file", "headers": {"X-Api-Key": KEY}, "form": form}
    texts = [{"text": line, "prov": [{"page_no": 1, "charspan": [0, len(line)]}]} for line in SLIP_LINES]
    content = {"pages": {"1": {"page_no": 1, "size": {"width": 100, "height": 200}}}, "texts": texts,
               "body": {"children": [{"$ref": f"#/texts/{index}"} for index in range(len(texts))]}}
    values = {"endpoint": origin, "version": "2.0", "preset": "german"}
    recognize(session, "conversion", origin, values, [(200, {"status": "success", "document": {"json_content": content}})],
              [convert], model="docling:2.0:german")
    recognize(session, "failed conversion", origin, values, [(200, {"status": "failure", "errors": ["unexpected"]})],
              [convert], error="The conversion did not succeed")


# Every package needs a scenario here, named after its plugin ID.
SCENARIOS = {
    "billcraft-azure-ocr": test_azure,
    "billcraft-docling-ocr": test_docling,
    "billcraft-google-ocr": test_google,
    "billcraft-lexware": test_lexware,
    "billcraft-mistral-ocr": test_mistral,
    "billcraft-paperless": test_paperless,
    "billcraft-sevdesk": test_sevdesk,
    "erpnext": test_erp,
    "firmenbuch-hvd": test_firmenbuch,
    "gisa-v1": test_gisa,
    "odoo-community": test_erp,
    "vies": test_vies,
}


def read_packages(folder, minimum=None):
    """Return the path and manifest of each package, or of those that declare `minimum`."""
    packages = {}
    for path in sorted(folder.glob("*.zip")):
        with ZipFile(path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        if minimum is None or manifest["minBillCraftVersion"] == minimum:
            packages[path] = manifest
    if not packages:
        raise ValueError(f"No packages to test in {folder}")
    return packages


def missing_scenarios(plugin_ids):
    return sorted(set(plugin_ids) - set(SCENARIOS))


def erp_origin(plugin):
    """An administrator enters the address of an ERP, so the manifest does not contain one."""
    return f"https://{plugin}.example.test"


def ocr_origin(plugin):
    """The organization enters the address of some OCR services, which must fit to the manifest."""
    host = "cognitiveservices.azure.com" if plugin == "billcraft-azure-ocr" else "example.test"
    return f"https://{plugin}.{host}"


def service_account():
    """A Google service account whose private key nobody uses."""
    command = ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"]
    key = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    return json.dumps({"type": "service_account", "client_email": "test@project-1.iam.gserviceaccount.com",
                       "private_key_id": "1", "private_key": key, "token_uri": GOOGLE_TOKEN})


GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
# The environment variable for the key of each OCR package, and what it contains.
OCR_KEYS = {
    "billcraft-azure-ocr": ("BC_AZURE_DOCUMENT_KEY", lambda: KEY),
    "billcraft-docling-ocr": ("BC_DOCLING_KEY", lambda: KEY),
    "billcraft-google-ocr": ("BC_GOOGLE_DOCUMENT_CREDENTIALS", service_account),
    "billcraft-mistral-ocr": ("BC_MISTRAL_API_KEY", lambda: KEY),
}


def ocr_environment(packages):
    environment = {}
    for manifest in packages.values():
        if manifest["kind"] == "ocr-provider":
            name, key = OCR_KEYS[manifest["id"]]
            environment[name] = key()
            # BillCraft only sends a key from the environment to an address that belongs to it.
            environment[f"{name}_ORIGIN"] = ocr_origin(manifest["id"])
    return environment


def endpoint_urls(manifest):
    """Return the addresses that the package may contact in these tests."""
    if manifest["kind"] == "ocr-provider":
        fixed = list(manifest["address"].get("values", {}).values())
        sign_in = [GOOGLE_TOKEN] if manifest["key"]["type"] == "google-service-account" else []
        return [*(fixed or [ocr_origin(manifest["id"])]), *sign_in]
    if manifest["kind"] == "financial-integration":
        return [erp_origin(manifest["id"])]
    endpoints = manifest["hostCapability"].get("endpoints", [])
    endpoints = endpoints.values() if isinstance(endpoints, dict) else endpoints
    return [endpoint["url"] for endpoint in endpoints if endpoint.get("url")]


def map_endpoints(packages, services):
    endpoints = {}
    for manifest in packages.values():
        for url in endpoint_urls(manifest):
            address = urlsplit(url)
            target = services[manifest["id"]].origin
            if endpoints.setdefault(f"{address.scheme}://{address.netloc}", target) != target:
                raise ValueError(f"Two packages use {address.netloc}, so their requests cannot be told apart")
    return endpoints


def credential_grants(packages, organization):
    return [{"organization": organization, "package": manifest["id"], "lookup": endpoint_urls(manifest)[0],
             "api_key": KEY}
            for manifest in packages.values()
            if manifest.get("capabilities", {}).get("policy", {}).get("requires_credential")]


def require_test_build(binary):
    """Stop before any request if this build would ignore the test services and use the live ones."""
    with tempfile.TemporaryDirectory(prefix="billcraft-package-test-") as data:
        try:
            with billcraft_server.run(binary, data, {ENDPOINTS: "invalid"}):
                pass
        except billcraft_server.ServerError as error:
            if ENDPOINTS in str(error):
                return
            raise
    raise ValueError("BillCraft was not built with the package-test feature, so it could contact live services")


def add_document(client, pdf=PDF):
    boundary = uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="invoice.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\n").encode() + pdf + f"\r\n--{boundary}--\r\n".encode()
    call(client, "POST", "/api/documents/upload", body, f"multipart/form-data; boundary={boundary}")
    [document] = call(client, "GET", "/api/documents")
    call(client, "PATCH", f"/api/documents/{document['id']}", INVOICE)
    return document["id"]


def requires_terms_review(version):
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version)
    if not match:
        raise CheckFailed(f"Invalid BillCraft version: {version!r}")
    core = tuple(int(part) for part in match.groups()[:3])
    return core > (2, 10, 0) or (core == (2, 10, 0) and match[4] is None)


def install(client, source, file, manifest, require_terms_review):
    """Install a package and confirm its service terms if BillCraft asks for them.

    BillCraft asks since 2.10.0. Older versions install the package with the first request.
    """
    path, request = "/api/plugins/install", {"source": source, "file": file}
    status, reply = client.request("POST", path, request)
    if status == 200 and require_terms_review and "terms" in manifest:
        raise CheckFailed(f"POST {path} installed a package with terms without requesting confirmation")
    if status == 409 and isinstance(reply, dict) and "terms_review" in reply:
        review = reply["terms_review"]
        check("reviewed terms", review["terms"], manifest.get("terms"))
        check("reviewed destinations", review["host_capability"], manifest["hostCapability"])
        request.update(accept_terms=True, package_revision=review["package_revision"])
        status, reply = client.request("POST", path, request)
    if status != 200:
        raise CheckFailed(f"POST {path} failed with status {status}: {reply}")
    return reply


def test_package(client, source, path, manifest, service, document, require_terms_review):
    listed = call(client, "GET", f"/api/plugins/catalog?source={source}")["plugins"]
    entry = next((entry for entry in listed if entry["file"] == path.name), None)
    if entry is None:
        raise CheckFailed("BillCraft does not list the package")
    check("compatibility", entry["incompatibility"], None)

    def install_for(client):
        return install(client, source, path.name, manifest, require_terms_review)

    plugin = install_for(client)
    check("installed version", plugin["version"], manifest["version"])
    # Lookups are only offered for invoices that are still under review.
    status = "pending" if manifest["kind"] == "supplier-data-provider" else "accepted"
    # Since 2.18.0, an invoice without its payment method is only accepted on purpose.
    call(client, "POST", "/api/documents/status", {"ids": [document], "status": status, "incomplete": True})
    SCENARIOS[manifest["id"]](Session(client, service, manifest["id"], plugin["id"], document, install_for))


def test_packages(binary, folder, packages, services):
    """Test every package and return the failures by file name."""
    failures = {}
    env = {ENDPOINTS: json.dumps(map_endpoints(packages, services)), **ocr_environment(packages)}
    with tempfile.TemporaryDirectory(prefix="billcraft-package-test-") as data:
        # Credentials are granted to an organization, whose ID is only known after the first start.
        with billcraft_server.run(binary, data, env) as client:
            organization = call(client, "GET", "/api/orgs")[0]["id"]
        env[GRANTS] = json.dumps(credential_grants(packages, organization))
        with billcraft_server.run(binary, data, env) as client:
            require_terms_review = requires_terms_review(call(client, "GET", "/api/state")["version"])
            source = call(client, "POST", "/api/plugin-sources", {
                "name": "Built packages", "source_type": "local", "location": str(folder)})["id"]
            # Since 2.18.0, a plugin is installed for the chosen organization.
            client = client.for_organization(organization)
            document = add_document(client)
            for path, manifest in packages.items():
                try:
                    test_package(client, source, path, manifest, services[manifest["id"]], document, require_terms_review)
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    print(f"{path.name}: {manifest['version']} passed (sha256 {digest})", flush=True)
                except CheckFailed as error:
                    failures[path.name] = str(error)
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("binary", type=Path, help="BillCraft built with the package-test feature")
    parser.add_argument("packages", type=Path, help="directory containing the built ZIP files")
    parser.add_argument("--minimum", help="test only the packages with this minBillCraftVersion")
    args = parser.parse_args()
    services = {}
    try:
        binary, folder = args.binary.resolve(strict=True), args.packages.resolve(strict=True)
        packages = read_packages(folder, args.minimum or None)
        missing = missing_scenarios(manifest["id"] for manifest in packages.values())
        if missing:
            raise ValueError(f"Add a scenario to {Path(__file__).name} for: {', '.join(missing)}")
        require_test_build(binary)
        services.update((manifest["id"], Service()) for manifest in packages.values())
        failures = test_packages(binary, folder, packages, services)
    except (ValueError, OSError, BadZipFile, CheckFailed, billcraft_server.ServerError) as error:
        sys.exit(f"error: {error}")
    finally:
        for service in services.values():
            service.close()
    for name, failure in failures.items():
        print(f"error: {name}: {failure}", file=sys.stderr)
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
