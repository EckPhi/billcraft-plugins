#!/usr/bin/env python3
"""Send invoices from a disposable BillCraft server to a running ERP, and follow them there.

The module's `dev/start` script starts a disposable ERP with synthetic data and writes the settings file that
this script reads. Never use a real ERP, because the test creates and posts invoices. BillCraft must be built
with `--no-default-features --features package-test`. That build accepts the ERP's local address without a
certificate, so this test does not cover TLS.
"""
import argparse
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import importlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
import uuid

import billcraft_server

packages = importlib.import_module("test-wasm-packages")
erp_server = importlib.import_module("test-erp-server")
call, check = packages.call, packages.check
HOST = "erp.example.test"
# Longer than BillCraft waits for the reply to a draft.
LOST_REPLY = 12


class Proxy:
    """Stands in for the HTTPS proxy of the ERP. It can lose the reply to a request that the ERP has carried out."""

    def __init__(self, target):
        self.requests = []
        # Seconds to wait before losing the first successful reply of a path, and the replies lost so far.
        self.lose, self.lost = {}, {}
        # The last body that the ERP has accepted at each path.
        self.accepted = {}
        proxy, opener = self, build_opener(ProxyHandler({}), erp_server.NoRedirect)

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                path = self.path.split("?")[0]
                proxy.requests.append((path, self.headers.get("Idempotency-Key")))
                headers = {name: value for name, value in self.headers.items() if name.lower() != "connection"}
                # ERPNext finds its site by the host name, unless this header names it.
                headers.update({"Host": HOST, "X-Forwarded-Host": HOST, "X-Forwarded-Proto": "https",
                                "X-Frappe-Site-Name": "127.0.0.1"})
                request = Request(target + self.path, data=body or None, method=self.command, headers=headers)
                try:
                    with opener.open(request, timeout=60) as response:
                        status, reply = response.status, response.read()
                        kind = response.headers["Content-Type"]
                except HTTPError as error:
                    with error:
                        status, reply, kind = error.code, error.read(), "application/json"
                if status == 200:
                    proxy.accepted[path] = body
                # After an error the ERP has stored nothing, so BillCraft gets that reply.
                if status == 200 and path in proxy.lose:
                    proxy.lost[path] = json.loads(reply)
                    time.sleep(proxy.lose.pop(path))
                    self.close_connection = True
                    return
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            do_GET = do_POST = handle_request

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def keys(self, path):
        return [key for seen, key in self.requests if seen == path]


class Transfer:
    def __init__(self, client, settings, proxy, paths, plugin):
        self.client, self.settings, self.proxy, self.paths, self.plugin = client, settings, proxy, paths, plugin

    def call(self, method, path, body=None):
        return call(self.client, method, path, body)

    def revision(self):
        return self.call("GET", "/api/erp-connection")["connection"]["revision"]

    def connect(self):
        secret = self.settings["authorization"].split(" ", 1)[1]
        adapter = next(entry for entry in self.call("GET", "/api/erp-connection")["adapters"]
                       if entry["id"] == self.plugin)
        self.call("PUT", "/api/erp-connection", {
            "revision": None, "package": self.plugin, "origin": f"https://{HOST}", "company": self.settings["company"]})
        self.call("PUT", "/api/erp-connection/credential", {"revision": self.revision(), "credential": secret})
        self.call("PUT", "/api/erp-connection/enabled", {
            "enabled": True, "revision": self.revision(), "package_revision": adapter["package_revision"]})
        tested = self.call("POST", "/api/erp-connection/test", {"revision": self.revision()})
        check("connection test", tested["connection"]["last_test"]["outcome"], "connected")

    def add_invoice(self, number, tag=None, **fields):
        # The comment at the end makes each file different.
        content = erp_server.PDF + number.encode()
        boundary = uuid.uuid4().hex
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{number}.pdf"\r\n'
                "Content-Type: application/pdf\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
        self.call_upload(body, boundary)
        digest = hashlib.sha256(content).hexdigest()
        # Uploads start without an invoice number.
        document = next(doc["id"] for doc in self.call("GET", "/api/documents") if doc["pdf_sha256"] == digest)
        self.call("PATCH", f"/api/documents/{document}", {
            "type": "invoice", "invoice_id": number, "vendor": "Example vendor", "date": "2026-12-01", "amount": 120.1,
            "currency": self.settings["currency"], **fields})
        if tag:
            self.call("POST", f"/api/documents/{document}/tags", {"tag_id": tag})
        self.call("POST", "/api/documents/status", {"ids": [document], "status": "accepted"})
        return document, digest

    def call_upload(self, body, boundary):
        call(self.client, "POST", "/api/documents/upload", body, f"multipart/form-data; boundary={boundary}")

    def map(self, subject, id, text, target):
        found = self.call("POST", "/api/erp-mappings/search", {
            "revision": self.revision(), "subject": subject, "text": text})["items"]
        if target not in [record["id"] for record in found]:
            raise packages.CheckFailed(f"{subject} search does not find the record: {found}")
        self.call("PUT", "/api/erp-mappings", {
            "revision": self.revision(), "subject": subject, "id": id, "target": target})

    def preview(self, document):
        deadline = time.monotonic() + 30
        while True:
            [row] = self.call("POST", "/api/erp-preview", {"revision": self.revision(), "ids": [document]})["invoices"]
            # BillCraft reads the text of a new PDF in the background, to see whether it is a credit note.
            if "type_not_checked" not in [found["code"] for found in row["findings"]] or time.monotonic() > deadline:
                return row
            time.sleep(0.2)

    def send(self, document):
        row = self.preview(document)
        if row["status"] != "ready" or not row.get("transfer_token"):
            raise packages.CheckFailed(f"preview: the invoice is not ready: {row}")
        self.call("POST", "/api/erp-transfers", {"tokens": [row["transfer_token"]]})
        view = self.wait(f"/api/erp-transfers/{document}", lambda view: not view["working"])
        check("transfer", (view["phase"], view["error"]), ("complete", None))
        return view

    def wait(self, path, done):
        deadline = time.monotonic() + 90
        while not done(view := self.call("GET", path)):
            if time.monotonic() > deadline:
                raise packages.CheckFailed(f"{path}: no result after 90 seconds: {view}")
            time.sleep(0.1)
        return view

    def in_erp(self, document, number):
        """What the ERP itself has for the document."""
        status, reply = erp_server.send("find_invoices", {
            "company": self.settings["company"], "document": document, "invoice_number": number,
            "credit_notes": "1"})
        check("search in the ERP: status", status, 200)
        [match] = reply["matches"]
        return match["invoice"]

    def check_link(self, document, status, before_change="in_sync"):
        path = f"/api/erp-links/{document}"
        # BillCraft first reads a new draft by itself.
        before = self.wait(path, lambda view: view and view["status"] != "updating" and view["checked_at"])
        if before["status"] == status:
            # That read came after the change.
            return before
        check("ERP record before the change", before["status"], before_change)
        self.call("POST", path, {"action": "check", "version": before["version"]})
        return self.wait(path, lambda view: view["status"] == status)

    def accountant(self, command, *values, capture=False):
        result = subprocess.run([*self.settings[command], *values], check=False, text=True,
                                stdout=subprocess.PIPE if capture else subprocess.DEVNULL)
        if result.returncode:
            raise packages.CheckFailed(f"ERP operator command {command} exited with status {result.returncode}")
        return result.stdout

    def assign_credit(self, credit, note, document, record, amount):
        """Both documents show the assignment until somebody undoes it."""
        for command, values, assigned in [("assign_command", [note, record], amount), ("unassign_command", [note], None)]:
            self.accountant(command, *values)
            for own, other in [(credit, document), (document, credit)]:
                version = self.call("GET", f"/api/erp-links/{own}")["version"]
                self.call("POST", f"/api/erp-links/{own}", {"action": "check", "version": version})
                view = self.wait(f"/api/credit-links/{own}", lambda view: [
                    row["assigned"] for row in view["items"]] == [assigned])
                # The credit note also names this invoice.
                check("assigned document", [(row["document"], row["named"]) for row in view["items"]], [(other, True)])

    def bank_payment(self, document, record, settled="paid"):
        date = "2026-12-11"
        output = self.accountant("bank_payment_command", record, date, capture=True)
        bank = json.loads(output.splitlines()[-1])
        fields = {"revision": self.revision()}
        self.call("PUT", "/api/erp-bank/accounts", {**fields, "account": bank["account"], "start": "2026-12-01"})
        self.call("POST", "/api/erp-bank/refresh", fields)
        path = f"/api/erp-payments/{document}"
        paid = self.wait(path, lambda view: view["status"] == settled)
        check("booking confirmed by the ERP", [row["booking_date"] for row in paid["payments"]], [date])

        self.accountant("bank_undo_command", bank["booking"])
        self.call("POST", "/api/erp-bank/refresh", fields)
        allocation = paid["payments"][0]["allocation"]
        retracted = self.wait(path, lambda view: view["status"] == "unknown" and any(
            row["allocation"] == allocation and row["standing"] == "retracted" for row in view["payments"]))
        check("no bank-confirmed payment after undo", retracted["paid"]["amount"], "0.00")
        # The page of the connector has undone the match, so the invoice is open again in the ERP.
        if retracted["doubt"] not in {"coverage", "unconfirmed"}:
            raise packages.CheckFailed(f"Unexpected payment status after retraction: {retracted['doubt']}")

    def live(self):
        return self.call("GET", "/api/erp-connection")["connection"]["live"]

    def condition(self, expected):
        self.wait("/api/erp-connection", lambda view: (
            view["connection"]["live"]["status"] or {}).get("condition") == expected)

    def from_the_erp(self, document, record):
        """Changes and an upload reach BillCraft, which the ERP itself cannot reach."""
        self.condition("connected")
        path = f"/api/erp-links/{document}"

        def due(date):
            return lambda view: ("due_date", date) in [(edit["field"], edit["after"]) for edit in view["edits"]]

        self.accountant("invoice_edit_command", record, "2026-12-29")
        started = time.monotonic()
        # Without the live connection, BillCraft would look at this record again after hours.
        self.wait(path, due("2026-12-29"))
        # BillCraft reads the same record at most every 30 seconds.
        print(f"change in the ERP arrived after {time.monotonic() - started:.1f} seconds", flush=True)

        # BillCraft does not get the reply with the next change, so it asks again.
        self.proxy.lost = {}
        self.proxy.lose = {self.paths["read_changes"]: 0}
        self.accountant("invoice_edit_command", record, "2026-12-27")
        self.wait(path, due("2026-12-27"))
        check("lost replies", list(self.proxy.lost), [self.paths["read_changes"]])

        number = erp_server.new("U")
        content = erp_server.PDF + number.encode()
        uploaded = self.accountant("upload_command", self.settings["company"], f"{number}.pdf",
                                   base64.b64encode(content).decode(), capture=True)
        upload = json.loads(uploaded.splitlines()[-1])["upload"]

        def state():
            return json.loads(self.accountant("upload_state_command", upload, capture=True).splitlines()[-1])

        time.sleep(3)
        check("upload that is not allowed", state(), {"accepted": False, "document": None})
        digest = hashlib.sha256(content).hexdigest()
        self.call("PUT", "/api/erp-connection/requests", {"revision": self.revision(), "uploads": True})
        self.wait("/api/documents", lambda found: digest in [doc["pdf_sha256"] for doc in found])
        deadline = time.monotonic() + 30
        while not (found := state())["accepted"] and time.monotonic() < deadline:
            time.sleep(0.5)
        [document] = [doc for doc in self.call("GET", "/api/documents") if doc["pdf_sha256"] == digest]
        check("result in the ERP", found, {"accepted": True, "document": document["id"]})
        check("uploaded invoice", document["status"], "pending")
        self.open_work(document["id"])

    def open_work(self, document):
        """The ERP learns that there is no open work to show, and gets it once somebody turns it on."""
        def shown():
            return json.loads(self.proxy.accepted.get(self.paths["send_overview"], b"{}"))

        self.wait("/api/erp-connection", lambda _found: shown().get("overview", 0) is None)
        self.call("PUT", "/api/erp-connection/overview", {
            "revision": self.revision(), "enabled": True, "address": "https://billcraft.example.com"})
        self.wait("/api/erp-connection", lambda found: found["connection"]["live"]["overview"]["delivery"]["condition"] == "sent"
                  if found["connection"]["live"]["overview"]["delivery"] else False)
        inbox = next(section for section in shown()["overview"]["sections"] if section["id"] == "inbox")
        # The ERP can also have sent files of an earlier run.
        check("open work in the ERP", (inbox["count"], document in [entry["id"] for entry in inbox["entries"]]),
              (len(inbox["entries"]), True))


    def vendors(self, vendor):
        """The vendor stays the same on both sides, and people decide what they have to."""
        record, mine = self.settings["vendor"], f"/api/vendors/{vendor}"

        def in_erp(name=None):
            status, reply = erp_server.send("read_vendors", body={"company": self.settings["company"], "ids": [record]})
            check("suppliers of the ERP: status", status, 200)
            values = reply["vendors"][0]["vendor"]["values"]
            return values[name] if name else values

        def soon(description, read, expected):
            deadline = time.monotonic() + 60
            while (found := read()) != expected and time.monotonic() < deadline:
                time.sleep(0.3)
            check(description, found, expected)

        def in_billcraft(name):
            return next(row for row in self.call("GET", "/api/vendors") if row["id"] == vendor)[name]

        def page(method, **values):
            output = self.accountant("suppliers_command", self.settings["company"], method, json.dumps(values), capture=True)
            return json.loads(output.splitlines()[-1])["result"]

        def compared():
            """What a person sees on the page of the ERP after a new comparison."""
            page("search", waiting=0, billcraft=0)
            deadline = time.monotonic() + 60
            while (found := page("state"))["waiting"] and time.monotonic() < deadline:
                time.sleep(0.3)
            check("list of BillCraft", (found["state"], found["problem"], found["waiting"]), ("on", None, False))
            return found

        before = in_erp("name")
        # An earlier run can have left one of them.
        iban, other_iban = sorted(("AT611904300234573201", "DE89370400440532013000"), key=lambda one: one == in_erp("iban"))
        email = f"{erp_server.new('office')}@example.com"
        self.call("PATCH", mine, {"name": "Example vendor", "contact_email": email, "iban": iban, "postal_address": "Hauptstraße 1, 4020 Linz"})
        self.call("PUT", "/api/erp-connection/requests", {"revision": self.revision(), "vendors": True})
        soon("vendor sync on the page of the ERP", lambda: page("state")["state"], "on")
        check("ERP before the start", in_erp("email") == email, False)
        [entry] = compared()["entries"]
        check("vendor before the start", (entry["condition"], entry["supplier"]["id"]), ("start", record))
        asked = json.dumps([{"vendor": vendor, "version": entry["version"]}]) if self.plugin.endswith("erpnext") else [
            {"vendor": vendor, "version": entry["version"]}]
        check("start in the ERP", page("start", chosen=asked), {"changed": False})
        # Both sides had other values before. A person takes the email from BillCraft, and the rest from the ERP.
        def conflicts():
            return [detail for entry in compared()["entries"] for detail in entry["details"] if detail["step"] == "conflict"]

        soon("start in BillCraft", lambda: [entry["condition"] for entry in compared()["entries"]], ["decide"])
        for detail in conflicts():
            chosen = {name: detail[name] for name in ("field", "billcraft", "erp")}
            saved = page("save" if detail["field"] == "contact_email" else "keep", vendor=vendor, **chosen)
            check(f"decision about {detail['field']}", saved, {"changed": False})
            soon(f"{detail['field']} after the decision", lambda: detail["field"] in [left["field"] for left in conflicts()], False)
        soon("email of BillCraft in the ERP", lambda: in_erp("email"), email)
        soon("name of the ERP in BillCraft", lambda: in_billcraft("name"), in_erp("name"))

        name = erp_server.new("Energy")
        self.accountant("rename_vendor_command", record, name)
        soon("new name in BillCraft", lambda: in_billcraft("name"), name)
        self.proxy.requests.clear()
        self.call("PATCH", mine, {"website": f"https://{name.lower()}.example.com"})
        soon("new website in the ERP", lambda: in_erp("website"), f"https://{name.lower()}.example.com")
        time.sleep(3)
        check("updates of the ERP", len(self.proxy.keys(self.paths["update_vendor"])), 1)

        check("bank account before a person confirms it", in_erp("iban") == iban, False)
        [entry] = compared()["entries"]
        [detail] = entry["details"]
        check("bank account to confirm", (detail["field"], detail["step"], detail["billcraft"]), ("bank", "to_erp", iban))
        page("save", vendor=vendor, **{name: detail[name] for name in ("field", "billcraft", "erp")})
        check("confirmed bank account", in_erp("iban"), iban)
        soon("nothing left to decide", lambda: compared()["entries"], [])

        # A vendor and a supplier that only one side has.
        third = self.call("POST", "/api/vendors", {"name": erp_server.new("Water"), "iban": other_iban})
        [loose] = [row for row in compared()["vendors"] if row["name"] == third["name"]]
        created = page("create_supplier", vendor=loose["id"], version=loose["version"])
        check("supplier created in the ERP", (created["changed"], created["left"]), (False, ["bank"]))
        soon("link of the new supplier", lambda: [row["condition"] for row in compared()["entries"] if row["vendor"] == loose["id"]], ["start"])
        single = page("state")["without"]["suppliers"][0]
        check("create in BillCraft", page("create_vendor", record=single["id"], version=single["version"]), {"changed": False})
        soon("vendor created in BillCraft", lambda: single["name"] in [row["name"] for row in self.call("GET", "/api/vendors")], True)
        # The next run searches for it.
        self.accountant("rename_vendor_command", record, before)


def run(transfer):
    settings, proxy, paths = transfer.settings, transfer.proxy, transfer.paths
    transfer.connect()
    print("connection: passed", flush=True)

    tag = transfer.call("POST", "/api/tags", {"name": "House"})["id"]
    first, second = (erp_server.new("R") for _ in range(2))
    document, digest = transfer.add_invoice(first, tag)
    vendor = next(doc["vendor_id"] for doc in transfer.call("GET", "/api/documents") if doc["id"] == document)
    check("preview without mappings", transfer.preview(document)["status"], "blocked")
    transfer.map("vendor", vendor, "Example", settings["vendor"])
    transfer.map("tag", tag, "House", settings["tag"])
    view = transfer.send(document)
    found = transfer.in_erp(document, first)
    total = {"amount": "120.10", "currency": settings["currency"], "scale": 2}
    check("draft in the ERP", {name: found[name] for name in ("id", "state", "vendor", "tags", "invoice_number", "invoice_date", "total")},
          {"id": view["record"], "state": "draft", "vendor": settings["vendor"], "tags": [settings["tag"]],
           "invoice_number": first, "invoice_date": "2026-12-01", "total": total})
    check("PDF in the ERP", [file["sha256"] for file in found["attachments"]], [digest])
    if not (view["url"] or "").startswith(f"https://{HOST}/"):
        raise packages.CheckFailed(f"link to the ERP: {view['url']}")
    print("mappings, draft and PDF: passed", flush=True)

    # The ERP stores the draft and the PDF, but BillCraft gets neither reply.
    proxy.requests.clear()
    proxy.lose = {paths["upsert_invoice"]: LOST_REPLY, paths["attach_original"]: 0}
    other, digest = transfer.add_invoice(second, tag)
    view = transfer.send(other)
    check("successful writes without a reply", set(proxy.lost), {paths["upsert_invoice"], paths["attach_original"]})
    for name in ("upsert_invoice", "attach_original"):
        check(f"{name} after a lost reply: different keys", len(set(proxy.keys(paths[name]))), 1)
    check("draft lookup after a timeout", set(proxy.keys(paths["lookup_invoice_write"])),
          set(proxy.keys(paths["upsert_invoice"])))
    # This fails if there are two.
    found = transfer.in_erp(other, second)
    check("draft after a timeout", (found["id"], [file["sha256"] for file in found["attachments"]]), (view["record"], [digest]))
    stored = (proxy.lost[paths["upsert_invoice"]]["invoice"]["id"], proxy.lost[paths["attach_original"]]["attachment"])
    check("records of the lost replies", stored, (found["id"], found["attachments"][0]))
    print("timeout without a duplicate: passed", flush=True)

    record = transfer.in_erp(document, first)["id"]
    transfer.accountant("invoice_edit_command", record, "2026-12-30")
    view = transfer.check_link(document, "edited")
    changed = [(edit["field"], edit["after"]) for edit in view["edits"]]
    if ("due_date", "2026-12-30") not in changed:
        raise packages.CheckFailed(f"edit in the ERP: BillCraft shows {view['edits']}")
    check("edited draft: BillCraft can update it without a decision", view["can_send"], False)
    check("edited draft: due date in the ERP", transfer.in_erp(document, first)["due_date"], "2026-12-30")
    print("edit in the ERP: passed", flush=True)

    posted_record = transfer.in_erp(other, second)["id"]
    transfer.accountant("invoice_post_command", posted_record)
    view = transfer.check_link(other, "posted")
    check("posted invoice: state", view["state"], "posted")
    print("posting in the ERP: passed", flush=True)

    # A credit note. The ERP stores this one without a reply, too.
    proxy.requests.clear()
    proxy.lose, proxy.lost = {paths["upsert_credit_note"]: LOST_REPLY}, {}
    third = erp_server.new("C")
    credit, digest = transfer.add_invoice(third, tag, type="refund", amount=30, invoice_details={
        "fields": {"credited_invoice": second}})
    view = transfer.send(credit)
    check("credit note after a lost reply: different keys", len(set(proxy.keys(paths["upsert_credit_note"]))), 1)
    check("credit note sent as an invoice", proxy.keys(paths["upsert_invoice"]), [])
    found = transfer.in_erp(credit, third)
    check("credit note in the ERP", {name: found[name] for name in ("id", "state", "kind", "credited_invoice", "total")},
          {"id": view["record"], "state": "draft", "kind": "credit_note", "credited_invoice": second,
           "total": {**total, "amount": "30.00"}})
    check("PDF of the credit note", [file["sha256"] for file in found["attachments"]], [digest])
    transfer.accountant("invoice_edit_command", found["id"], "2026-12-30")
    changed = [(edit["field"], edit["after"]) for edit in transfer.check_link(credit, "edited")["edits"]]
    check("edited credit note", changed, [("due_date", "2026-12-30")])
    transfer.accountant("invoice_post_command", found["id"])
    check("posted credit note", transfer.check_link(credit, "posted", "edited")["state"], "posted")
    print("credit note: passed", flush=True)

    # One invoice for two houses.
    group = transfer.call("POST", "/api/tag-groups", {"name": "Building"})["id"]
    first_part, second_part = (transfer.call("POST", "/api/tags", {"name": name, "group_id": group})["id"] for name in ("North", "South"))
    for part, target in ((first_part, "tag"), (second_part, "other_tag")):
        transfer.map("tag", part, "House", settings[target])
    fourth = erp_server.new("D")
    divided, digest = transfer.add_invoice(fourth)
    transfer.call("POST", f"/api/documents/{divided}/shares", {"basis": "percent", "parts": [
        {"tag": first_part, "share": "66.67"}, {"tag": second_part, "share": "33.33"}]})
    view = transfer.send(divided)
    stored = transfer.in_erp(divided, fourth)
    expected = {settings["tag"]: "80.07", settings["other_tag"]: "40.03"}
    check("parts in the ERP", {share["tag"]: share["total"]["amount"] for share in stored["shares"]}, expected)
    check("PDF of the divided invoice", [file["sha256"] for file in stored["attachments"]], [digest])
    transfer.accountant("invoice_post_command", stored["id"])
    check("posted divided invoice", transfer.check_link(divided, "posted")["state"], "posted")
    print("divided invoice: passed", flush=True)

    transfer.assign_credit(credit, found["id"], other, posted_record, {**total, "amount": "30.00"})
    print("assignment of the credit note and its undoing: passed", flush=True)

    if "booked_transactions" in paths:
        transfer.bank_payment(credit, found["id"], "refunded")
        print("bank refund of the credit note and retraction: passed", flush=True)
        transfer.bank_payment(other, posted_record)
        print("bank payment and retraction: passed", flush=True)

    if "read_changes" in paths:
        transfer.from_the_erp(document, record)
        print("live connection: passed", flush=True)

    if "update_vendor" in paths:
        transfer.vendors(vendor)
        print("vendor sync: passed", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("binary", type=Path, help="BillCraft built with the package-test feature")
    parser.add_argument("packages", type=Path, help="directory containing the built ZIP files")
    parser.add_argument("plugin", help="plugin ID of the ERP")
    parser.add_argument("settings", type=Path, help="file written by the module's start script")
    args = parser.parse_args()
    try:
        binary, folder = args.binary.resolve(strict=True), args.packages.resolve(strict=True)
        settings = json.loads(args.settings.read_text())
        path, manifest = next(item for item in packages.read_packages(folder).items() if item[1]["id"] == args.plugin)
        paths = {endpoint["name"]: endpoint["path"] for endpoint in manifest["endpoints"]}
        erp_server.SETTINGS.update(settings)
        erp_server.ENDPOINTS.update((endpoint["name"], endpoint) for endpoint in manifest["endpoints"])
        packages.require_test_build(binary)
        proxy = Proxy(settings["base_url"])
        env = {packages.ENDPOINTS: json.dumps({f"https://{HOST}": proxy.origin})}
        with tempfile.TemporaryDirectory(prefix="billcraft-erp-transfer-") as data:
            with billcraft_server.run(binary, data, env) as client:
                source = call(client, "POST", "/api/plugin-sources", {
                    "name": "Built packages", "source_type": "local", "location": str(folder)})["id"]
                plugin = packages.install(client, source, path.name, manifest, False)
                run(Transfer(client, settings, proxy, paths, plugin["id"]))
    except (ValueError, OSError, StopIteration, packages.CheckFailed, billcraft_server.ServerError,
            subprocess.CalledProcessError) as error:
        sys.exit(f"error: {error!r}" if not str(error) else f"error: {error}")


if __name__ == "__main__":
    main()
