#!/usr/bin/env python3
"""Check a running ERP server module against docs/erp-server-protocol.md.

The same checks run against every ERP. The module's `dev/start` script starts a disposable server with
synthetic data and writes the settings file that this script reads. Never use a real ERP, because the
checks create and post invoices.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess
import time
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

ROOT = Path(__file__).resolve().parents[1]
# ERPNext refuses a PDF that it cannot parse. The last line is a comment, so tests can append content.
PDF = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj 2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
       b"trailer<</Root 1 0 R/Size 3>>\nstartxref\n0\n%%EOF\n%")
SNAPSHOT = {"id", "revision", "state", "document", "url", "vendor", "tags", "invoice_number", "invoice_date",
            "posting_date", "due_date", "service_period", "total", "subtotal", "taxes", "payment", "attachments",
            "kind", "credited_invoice"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


OPENER = build_opener(NoRedirect)
SETTINGS = {}
ENDPOINTS = {}


def new(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def send(operation, query=None, body=None, key=None, headers=None, authorization=None):
    """Return the status and the parsed reply. BillCraft sends requests in the same way."""
    endpoint = ENDPOINTS[operation]
    url = SETTINGS["base_url"].rstrip("/") + endpoint["path"]
    if query:
        unknown = set(query) - set(endpoint.get("queryFields", []))
        assert not unknown, f"{operation} does not declare {unknown}"
        url += "?" + urlencode(query)
    sent = {"Authorization": SETTINGS["authorization"] if authorization is None else authorization,
            **({"Idempotency-Key": key} if key else {}), **(headers or {})}
    if not sent["Authorization"]:
        del sent["Authorization"]
    if isinstance(body, dict):
        body = json.dumps(body, sort_keys=True).encode()
        sent["Content-Type"] = "application/json"
    request = Request(url, data=body, method=endpoint["method"], headers=sent)
    try:
        with OPENER.open(request, timeout=60) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        with error:
            return error.code, error.read().decode(errors="replace")


class ServerTests(unittest.TestCase):
    maxDiff = None

    def ok(self, operation, *args, **kwargs):
        status, reply = send(operation, *args, **kwargs)
        self.assertEqual(status, 200, f"{operation}: {str(reply)[:500]}")
        self.assertIsInstance(reply, dict)
        return reply

    def refused(self, statuses, operation, *args, **kwargs):
        status, reply = send(operation, *args, **kwargs)
        self.assertIn(status, statuses, f"{operation}: {str(reply)[:500]}")
        self.assertNotIn("Traceback", str(reply))

    def money(self, amount):
        return {"amount": amount, "currency": SETTINGS["currency"], "scale": 2}

    def draft(self, **changes):
        return {
            "company": SETTINGS["company"], "document": new("doc"), "document_sha256": "a" * 64, "expected": None,
            "vendor": SETTINGS["vendor"], "tags": [SETTINGS["tag"]], "invoice_number": new("R"),
            "invoice_date": "2026-12-01", "posting_date": None, "due_date": "2026-12-15",
            "service_period": {"from": "2026-11-01", "through": "2026-11-30"},
            "total": self.money("120.10"), "subtotal": None, "taxes": [], "payment": None, **changes}

    def create(self, **changes):
        draft = self.draft(**changes)
        return draft, self.ok("upsert_invoice", body=draft, key=new("key"))["invoice"]

    def credit(self, **changes):
        """Create a credit note. Its amounts are positive, like those of an invoice."""
        draft = self.draft(**{"credited_invoice": None, **changes})
        return draft, self.ok("upsert_credit_note", body=draft, key=new("key"))["invoice"]

    def read(self, invoice, **query):
        return self.ok("read_invoice", {"company": SETTINGS["company"], "id": invoice, **query})["invoice"]

    def upload(self, draft, invoice, content, key=None, digest=None, **query):
        digest = digest or hashlib.sha256(content).digest()
        return dict(
            operation="attach_original", body=content, key=key or new("key"),
            query={"company": SETTINGS["company"], "document": draft["document"], "invoice": invoice,
                   "file_name": "R-1.pdf", **query},
            headers={"Content-Type": "application/pdf",
                     "Content-Digest": f"sha-256=:{base64.b64encode(digest).decode()}:"})

    def accountant(self, action, *values):
        subprocess.run([*SETTINGS[f"invoice_{action}_command"], *values], check=True, stdout=subprocess.DEVNULL)

    def find(self, draft):
        return self.ok("find_invoices", {
            "company": SETTINGS["company"], "document": draft["document"],
            "invoice_number": draft["invoice_number"], "credit_notes": "1"})["matches"]

    def test_health(self):
        found = self.ok("health", {"company": SETTINGS["company"]})
        self.assertEqual(found["state"], "ready")
        self.assertTrue(found["provider_version"])
        self.assertRegex(found["observed_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|\+00:00)$")

    def test_the_companies_of_the_account_are_listed(self):
        found = self.ok("list_companies")["companies"]
        self.assertTrue(all(company["name"] for company in found))
        ids = [company["id"] for company in found]
        self.assertIn(SETTINGS["company"], ids)
        self.assertNotIn(SETTINGS["other_company"], ids)
        self.refused({401, 403}, "list_companies", authorization="")

    def test_accounts_and_companies_are_checked(self):
        query = {"company": SETTINGS["company"]}
        for authorization in ["", SETTINGS["authorization"] + "x"]:
            self.refused({401, 403}, "health", query, authorization=authorization)
            self.refused({401, 403}, "upsert_invoice", body=self.draft(), key=new("key"), authorization=authorization)
        for company in [SETTINGS["other_company"], "no-such-company", "999999"]:
            status, reply = send("health", {"company": company})
            self.assertEqual((status, json.loads(reply)["code"]), (403, "company"))
            self.refused({403}, "upsert_invoice", body=self.draft(company=company), key=new("key"))
            self.refused({403}, "search_records", {"company": company, "kind": "vendor", "text": ""})
        self.refused({403}, "upsert_invoice", body=self.draft(), key=new("key"),
                     authorization=SETTINGS["readonly_authorization"])

    def test_a_draft_holds_the_reviewed_values(self):
        draft, sent = self.create()
        found = self.read(sent["id"])
        self.assertEqual(set(found), SNAPSHOT)
        self.assertEqual(found["revision"], sent["revision"])
        self.assertEqual(found["state"], "draft")
        for name in ("document", "vendor", "tags", "invoice_number", "invoice_date", "due_date", "total",
                     "service_period"):
            self.assertEqual(found[name], draft[name], name)
        self.assertEqual(found["attachments"], [])
        self.assertEqual((found["kind"], found["credited_invoice"]), ("invoice", None))
        if found["url"] is not None:
            self.assertTrue(found["url"].startswith("https://"))

    def test_totals_with_tax_stay_exact(self):
        for total, net, tax, rate in [("120.10", "100.08", "20.02", "20"), ("0.03", "0.02", "0.01", "20"),
                                      ("1234567.89", "1028806.58", "205761.31", "20"), ("10.00", "10.00", "0.00", "0")]:
            line = {"rate": rate, "taxable": self.money(net), "amount": self.money(tax)}
            _, sent = self.create(total=self.money(total), subtotal=self.money(net), taxes=[line])
            self.assertEqual(self.read(sent["id"])["total"], self.money(total))

    def test_amounts_can_have_fewer_digits_than_the_currency(self):
        for amount, scale, stored in [("119.5", 1, "119.50"), ("120", 0, "120.00")]:
            total = {"amount": amount, "currency": SETTINGS["currency"], "scale": scale}
            _, sent = self.create(total=total)
            self.assertEqual(self.read(sent["id"])["total"], self.money(stored))

    def test_invalid_drafts_leave_nothing(self):
        for changes in [
            {"vendor": "no-such-vendor"}, {"tags": ["no-such-tag"]}, {"total": self.money("1.234")},
            {"total": {**self.money("1.00"), "currency": "XXX"}}, {"total": self.money("1e2")},
            {"vendor": SETTINGS["other_company_vendor"]},
        ]:
            with self.subTest(changes=changes):
                draft, key = self.draft(**changes), new("key")
                self.refused({400}, "upsert_invoice", body=draft, key=key)
                query = {"company": SETTINGS["company"], "document": draft["document"]}
                self.assertEqual(self.ok("lookup_invoice_write", query, key=key), {"invoice": None})
                found = self.ok("find_invoices", {**query, "invoice_number": draft["invoice_number"]})
                self.assertEqual(found, {"matches": []})
        self.refused({400}, "upsert_invoice", body=self.draft())  # no key

    def test_keys_apply_once(self):
        draft, key = self.draft(), new("key")
        query = {"company": SETTINGS["company"], "document": draft["document"]}
        self.assertEqual(self.ok("lookup_invoice_write", query, key=key), {"invoice": None})
        first = self.ok("upsert_invoice", body=draft, key=key)
        self.assertEqual(self.ok("upsert_invoice", body=draft, key=key), first)
        self.assertEqual(self.ok("lookup_invoice_write", query, key=key), first)
        other = {**query, "document": new("doc")}
        self.assertEqual(self.ok("lookup_invoice_write", other, key=key), {"invoice": None})
        # The same key for another request, and another key for the same document.
        self.refused({409}, "upsert_invoice", body={**draft, "invoice_number": new("R")}, key=key)
        self.refused({409}, "upsert_invoice", body=draft, key=new("key"))
        # A replay returns the first reply even after an update.
        update = {**draft, "expected": first["invoice"], "invoice_number": new("R")}
        second = self.ok("upsert_invoice", body=update, key=new("key"))
        self.assertNotEqual(second["invoice"]["revision"], first["invoice"]["revision"])
        self.assertEqual(self.ok("upsert_invoice", body=draft, key=key), first)
        self.assertEqual(self.read(first["invoice"]["id"])["invoice_number"], update["invoice_number"])

    def test_simultaneous_requests_create_one_invoice(self):
        with ThreadPoolExecutor(4) as pool:
            draft, key = self.draft(), new("key")
            same = list(pool.map(lambda _: send("upsert_invoice", body=draft, key=key), range(4)))
            self.assertEqual([status for status, _ in same], [200] * 4, same)
            self.assertEqual(len({reply["invoice"]["id"] for _, reply in same}), 1)
            draft = self.draft()
            keys = list(pool.map(lambda _: send("upsert_invoice", body=draft, key=new("key")), range(4)))
            self.assertEqual(sorted(status for status, _ in keys), [200, 409, 409, 409], keys)

    def test_updates_need_the_current_revision_and_a_draft(self):
        draft, sent = self.create()
        update = {**draft, "expected": sent, "total": self.money("99.90"), "tags": []}
        stale = {**update, "expected": {**sent, "revision": "other"}}
        self.refused({409}, "upsert_invoice", body=stale, key=new("key"))
        self.refused({409}, "upsert_invoice", body={**update, "document": new("doc")}, key=new("key"))
        changed = self.ok("upsert_invoice", body=update, key=new("key"))["invoice"]
        self.assertEqual(changed["id"], sent["id"])
        found = self.read(sent["id"])
        self.assertEqual((found["total"], found["tags"], found["revision"]),
                         (self.money("99.90"), [], changed["revision"]))
        self.refused({409}, "upsert_invoice", body=update, key=new("key"))
        self.accountant("post", sent["id"])
        posted = self.read(sent["id"])
        self.assertEqual(posted["state"], "posted")
        self.assertNotEqual(posted["revision"], changed["revision"])
        late = {**update, "expected": {"id": sent["id"], "revision": posted["revision"]}}
        self.refused({409}, "upsert_invoice", body=late, key=new("key"))
        self.refused({409}, **self.upload(draft, sent["id"], PDF + b"late"))

    def test_a_replay_keeps_an_edit_in_the_erp(self):
        draft, create, change = self.draft(), new("key"), new("key")
        created = self.ok("upsert_invoice", body=draft, key=create)
        update = {**draft, "expected": created["invoice"], "total": self.money("99.90")}
        updated = self.ok("upsert_invoice", body=update, key=change)
        self.accountant("edit", updated["invoice"]["id"], "2026-12-28")
        edited = self.read(updated["invoice"]["id"])
        self.assertEqual(edited["due_date"], "2026-12-28")
        self.assertNotEqual(edited["revision"], updated["invoice"]["revision"])
        # The saved reply comes before the check of `expected`, which is outdated by now.
        self.assertEqual(self.ok("upsert_invoice", body=update, key=change), updated)
        self.assertEqual(self.ok("upsert_invoice", body=draft, key=create), created)
        self.assertEqual([match["invoice"] for match in self.find(draft)], [edited])
        # The same content with a new key is a new update, based on the version before the edit.
        late = {**update, "expected": updated["invoice"]}
        self.refused({409}, "upsert_invoice", body=late, key=new("key"))
        self.assertEqual(self.read(edited["id"]), edited)

    def test_an_update_replaces_the_tag(self):
        draft, sent = self.create()
        update = {**draft, "expected": sent, "tags": [SETTINGS["other_tag"]]}
        self.assertEqual(self.ok("upsert_invoice", body=update, key=new("key"))["invoice"]["id"], sent["id"])
        self.assertEqual(self.read(sent["id"])["tags"], [SETTINGS["other_tag"]])

    def test_cancelled_and_deleted_invoices_are_not_updated(self):
        draft, sent = self.create()
        self.accountant("post", sent["id"])
        self.accountant("cancel", sent["id"])
        cancelled = self.read(sent["id"])
        self.assertEqual(cancelled["state"], "cancelled")
        # With the current revision, only the state can stop the update.
        expected = {name: cancelled[name] for name in ("id", "revision")}
        self.refused({409}, "upsert_invoice", body={**draft, "expected": expected}, key=new("key"))
        self.assertEqual([match["invoice"] for match in self.find(draft)], [cancelled])

        draft, sent = self.create()
        self.accountant("delete", sent["id"])
        self.assertIsNone(self.read(sent["id"]))
        self.refused({409}, "upsert_invoice", body={**draft, "expected": sent}, key=new("key"))
        self.assertEqual(self.find(draft), [])

    def test_originals_are_verified_and_stored_once(self):
        draft, sent = self.create()
        content, key = PDF + new("file").encode() + b"\x00\xff", new("key")
        digest = hashlib.sha256(content).hexdigest()
        self.refused({400}, **self.upload(draft, sent["id"], content, digest=b"\0" * 32))
        self.refused({409}, **self.upload(draft, sent["id"], content, document=new("doc")))
        first = self.ok(**self.upload(draft, sent["id"], content, key))
        self.assertEqual(first["attachment"]["sha256"], digest)
        self.assertEqual(self.ok(**self.upload(draft, sent["id"], content, key)), first)
        self.assertEqual(self.ok(**self.upload(draft, sent["id"], content)), first)
        other = self.ok(**self.upload(draft, sent["id"], content + b"other"))
        found = self.read(sent["id"])
        self.assertCountEqual(found["attachments"], [first["attachment"], other["attachment"]])
        self.assertEqual(found["revision"], sent["revision"])

    def test_a_large_original_is_accepted(self):
        draft, sent = self.create()
        content = PDF + b"\0" * (25 * 1024 * 1024 - len(PDF))
        self.ok(**self.upload(draft, sent["id"], content))
        self.refused({400, 413}, **self.upload(draft, sent["id"], content + b"\0"))

    def test_missing_invoices_are_null(self):
        for invoice in ["no-such-invoice", "999999999"]:
            self.assertIsNone(self.read(invoice))

    def test_invoices_are_found_by_document_or_number(self):
        number = new("R")
        draft, first = self.create(invoice_number=number)
        _, second = self.create(invoice_number=number, vendor=SETTINGS["other_vendor"])

        def find(document, text, **vendor):
            query = {"company": SETTINGS["company"], "document": document, "invoice_number": text, **vendor}
            return [(match["basis"], match["invoice"]["id"]) for match in self.ok("find_invoices", query)["matches"]]

        by_document = ("document", first["id"])
        self.assertEqual(find(draft["document"], new("R")), [by_document])
        self.assertEqual(find(draft["document"], f" {number.lower()} "), [by_document, ("invoice_number", second["id"])])
        self.assertEqual(find(new("doc"), number, vendor=SETTINGS["vendor"]), [("invoice_number", first["id"])])
        self.assertEqual(find(new("doc"), number.replace("R-", "%")), [])

    def test_a_credit_note_holds_the_reviewed_values(self):
        line = {"rate": "20", "taxable": self.money("100.08"), "amount": self.money("20.02")}
        for changes in [{}, {"credited_invoice": new("R")},
                        {"subtotal": self.money("100.08"), "taxes": [line], "credited_invoice": new("R")}]:
            with self.subTest(changes=changes):
                draft, sent = self.credit(**changes)
                found = self.read(sent["id"])
                self.assertEqual(set(found), SNAPSHOT)
                self.assertEqual((found["kind"], found["state"], found["revision"]),
                                 ("credit_note", "draft", sent["revision"]))
                for name in ("document", "vendor", "tags", "invoice_number", "invoice_date", "due_date", "total",
                             "service_period", "credited_invoice"):
                    self.assertEqual(found[name], draft[name], name)
                if draft["taxes"]:
                    self.assertEqual((found["subtotal"], found["taxes"]), (draft["subtotal"], draft["taxes"]))
                self.assertEqual([match["invoice"] for match in self.find(draft)], [found])

    def test_a_credit_note_is_updated_until_it_is_posted(self):
        draft, sent = self.credit()
        update = {**draft, "expected": sent, "total": self.money("99.90"), "credited_invoice": new("R")}
        changed = self.ok("upsert_credit_note", body=update, key=new("key"))["invoice"]
        found = self.read(sent["id"])
        self.assertEqual((changed["id"], found["total"], found["credited_invoice"], found["revision"]),
                         (sent["id"], update["total"], update["credited_invoice"], changed["revision"]))
        number = {**update, "expected": changed, "credited_invoice": None}
        other = self.ok("upsert_credit_note", body=number, key=new("key"))["invoice"]
        self.assertNotEqual(other["revision"], changed["revision"])
        self.assertIsNone(self.read(sent["id"])["credited_invoice"])
        self.accountant("edit", sent["id"], "2026-12-28")
        edited = self.read(sent["id"])
        self.assertEqual((edited["due_date"], edited["total"]), ("2026-12-28", update["total"]))
        self.refused({409}, "upsert_credit_note", body={**number, "expected": other}, key=new("key"))
        self.ok(**self.upload(draft, sent["id"], PDF))
        self.accountant("post", sent["id"])
        posted = self.read(sent["id"])
        self.assertEqual((posted["kind"], posted["state"], posted["total"]), ("credit_note", "posted", update["total"]))
        settlement = {"open": update["total"], "credited": self.money("0.00")}
        self.assertEqual(self.read(sent["id"], credit_notes="1")["settlement"], settlement)
        # An adapter that does not ask for credit notes doesn't know refunds.
        self.assertNotIn("settlement", posted)
        late = {**number, "expected": {"id": sent["id"], "revision": posted["revision"]}}
        self.refused({409}, "upsert_credit_note", body=late, key=new("key"))

    def test_a_repeated_credit_note_is_created_once(self):
        draft, key = self.draft(credited_invoice=None), new("key")
        query = {"company": SETTINGS["company"], "document": draft["document"]}
        first = self.ok("upsert_credit_note", body=draft, key=key)
        self.assertEqual(self.ok("upsert_credit_note", body=draft, key=key), first)
        self.assertEqual(self.ok("lookup_invoice_write", query, key=key), first)
        self.assertEqual(len(self.find(draft)), 1)
        # The kind belongs to the request, and a document is stored once, whatever its kind is.
        self.refused({409}, "upsert_invoice", body=draft, key=key)
        self.refused({409}, "upsert_invoice", body=draft, key=new("key"))

    def test_an_update_never_changes_the_kind(self):
        for create, other in [(self.create, "upsert_credit_note"), (self.credit, "upsert_invoice")]:
            draft, sent = create()
            before = self.read(sent["id"])
            body = {**draft, "credited_invoice": None, "expected": sent}
            self.refused({409}, other, body=body, key=new("key"))
            self.assertEqual(self.read(sent["id"]), before)

    def test_invalid_credit_notes_leave_nothing(self):
        for changes in [{"total": self.money("-1.00")}, {"credited_invoice": " "}, {"credited_invoice": 1},
                        {"vendor": "no-such-vendor"}]:
            with self.subTest(changes=changes):
                draft = self.draft(**{"credited_invoice": None, **changes})
                self.refused({400}, "upsert_credit_note", body=draft, key=new("key"))
                self.assertEqual(self.find(draft), [])
        self.refused({400}, "upsert_credit_note", body=self.draft(), key=new("key"))
        self.refused({403}, "upsert_credit_note", body=self.draft(credited_invoice=None), key=new("key"),
                     authorization=SETTINGS["readonly_authorization"])

    def divided(self, totals=("72.06", "48.04"), percents=("60", "40"), **changes):
        """A draft that is divided among two records."""
        draft = {"kind": "invoice", "credited_invoice": None, "tags": [], **changes}
        shares = [{"tag": SETTINGS[tag], "percent": percent, "total": self.money(total),
                   "taxes": [None for _ in draft.get("taxes", [])]}
                  for tag, percent, total in zip(("tag", "other_tag"), percents, totals)]
        return self.draft(**{"shares": shares, **draft})

    def parts(self, draft):
        return sorted(({"tag": share["tag"], "total": share["total"]} for share in draft["shares"]),
                      key=lambda share: share["tag"])

    def test_an_invoice_is_divided_among_records(self):
        line = {"rate": "20", "taxable": self.money("100.08"), "amount": self.money("20.02")}
        taxed = {"subtotal": self.money("100.08"), "taxes": [line]}
        for kind in ("invoice", "credit_note"):
            # The second one has amounts that the rounded percentages would not give.
            for changes in ({}, {"totals": ("20.00", "100.10"), "percents": ("16.65", "83.35")}, taxed):
                with self.subTest(kind=kind, changes=changes):
                    draft = self.divided(kind=kind, **changes)
                    for share, tax in zip(draft["shares"], ("12.01", "8.01")):
                        share["taxes"] = [self.money(tax) for _ in draft["taxes"]]
                    key = new("key")
                    sent = self.ok("upsert_divided_invoice", body=draft, key=key)
                    self.assertEqual(self.ok("upsert_divided_invoice", body=draft, key=key), sent)
                    sent = sent["invoice"]
                    found = self.read(sent["id"])
                    self.assertEqual(set(found), SNAPSHOT | {"shares"})
                    self.assertEqual((found["kind"], found["revision"], found["total"]), (kind, sent["revision"], draft["total"]))
                    self.assertEqual(sorted(found["tags"]), sorted([SETTINGS["tag"], SETTINGS["other_tag"]]))
                    self.assertEqual(found["shares"], self.parts(draft))
                    if draft["taxes"]:
                        self.assertEqual((found["subtotal"], found["taxes"]), (draft["subtotal"], draft["taxes"]))
                    self.accountant("post", sent["id"])
                    posted = self.read(sent["id"])
                    self.assertEqual((posted["state"], posted["shares"]), ("posted", self.parts(draft)))

    def test_the_shares_of_a_draft_can_change(self):
        draft = self.divided()
        sent = self.ok("upsert_divided_invoice", body=draft, key=new("key"))["invoice"]
        changed = self.divided(("20.00", "100.10"), ("16.65", "83.35"), **{
            name: draft[name] for name in ("document", "invoice_number")}, expected=sent)
        sent = self.ok("upsert_divided_invoice", body=changed, key=new("key"))["invoice"]
        self.assertEqual(self.read(sent["id"])["shares"], self.parts(changed))
        # Without shares, one record has the whole invoice again.
        plain = {**self.draft(), "document": draft["document"], "expected": sent}
        sent = self.ok("upsert_invoice", body=plain, key=new("key"))["invoice"]
        found = self.read(sent["id"])
        self.assertEqual((set(found), found["tags"], found["total"]), (SNAPSHOT, plain["tags"], plain["total"]))
        again = {**changed, "expected": sent}
        sent = self.ok("upsert_divided_invoice", body=again, key=new("key"))["invoice"]
        self.assertEqual(self.read(sent["id"])["shares"], self.parts(changed))
        # Several tags can have the same record.
        for share in again["shares"]:
            share["tag"] = SETTINGS["tag"]
        sent = self.ok("upsert_divided_invoice", body={**again, "expected": sent}, key=new("key"))["invoice"]
        found = self.read(sent["id"])
        self.assertEqual((found["tags"], found["shares"]),
                         ([SETTINGS["tag"]], [{"tag": SETTINGS["tag"], "total": draft["total"]}]))

    def test_invalid_shares_leave_nothing(self):
        for changes in [{"totals": ("72.06", "48.05")}, {"shares": []}, {"shares": None}, {"kind": "other"},
                        {"shares": [{"tag": "no-such-tag", "percent": "100", "total": self.money("120.10"), "taxes": []}]},
                        {"tags": [SETTINGS["tag"]]}]:
            with self.subTest(changes=changes):
                draft = self.divided(**changes)
                self.refused({400}, "upsert_divided_invoice", body=draft, key=new("key"))
                self.assertEqual(self.find(draft), [])
        self.refused({403}, "upsert_divided_invoice", body=self.divided(), key=new("key"),
                     authorization=SETTINGS["readonly_authorization"])

    def test_both_kinds_are_found_by_number(self):
        number = new("R")
        _, invoice = self.create(invoice_number=number)
        note, credit = self.credit(invoice_number=number)

        def find(document, **options):
            query = {"company": SETTINGS["company"], "document": document, "invoice_number": number, **options}
            return [(match["invoice"]["id"], match["invoice"]["kind"]) for match in self.ok("find_invoices", query)["matches"]]

        both = [(invoice["id"], "invoice"), (credit["id"], "credit_note")]
        self.assertCountEqual(find(new("doc"), credit_notes="1"), both)
        # An adapter that does not ask for credit notes would take them for invoices.
        self.assertEqual(find(new("doc")), both[:1])
        self.assertEqual(find(note["document"]), both[:1])

    def test_records_are_searched_in_pages(self):
        for kind, expected in [("vendor", SETTINGS["vendor"]), ("tag_target", SETTINGS["tag"])]:
            seen, cursor = [], None
            for _ in range(100):
                query = {"company": SETTINGS["company"], "kind": kind, "text": "", **({"cursor": cursor} if cursor else {})}
                page = self.ok("search_records", query)
                self.assertLessEqual(len(page["items"]), 25)
                seen += page["items"]
                cursor = page["next_cursor"]
                if cursor is None:
                    break
            ids = [item["id"] for item in seen]
            self.assertIsNone(cursor)
            self.assertEqual(len(ids), len(set(ids)))
            self.assertIn(expected, ids)
            self.assertNotIn(SETTINGS["other_company_vendor"], ids)
            label = next(item["label"] for item in seen if item["id"] == expected)
            found = self.ok("search_records", {"company": SETTINGS["company"], "kind": kind, "text": label[1:].upper()})
            self.assertIn(expected, [item["id"] for item in found["items"]])
            none = self.ok("search_records", {"company": SETTINGS["company"], "kind": kind, "text": "%_%"})
            self.assertEqual(none, {"items": [], "next_cursor": None})

    def test_ids_survive_a_rename(self):
        def records(ids, kind="vendor", operation="resolve_vendor"):
            body = {"company": SETTINGS["company"], "kind": kind, "ids": ids}
            return self.ok(operation, body=body)["records"]

        vendor = SETTINGS["other_vendor"]
        label = new("Renamed vendor")
        subprocess.run([*SETTINGS["rename_vendor_command"], vendor, label], check=True, stdout=subprocess.DEVNULL)
        [found] = records([vendor, "no-such-vendor", SETTINGS["other_company_vendor"]])
        self.assertEqual((found["id"], found["label"]), (vendor, label))
        [tag] = records([SETTINGS["tag"]], "tag_target", "resolve_tags")
        self.assertEqual(tag["id"], SETTINGS["tag"])


class LiveTests(ServerTests):
    """The live connection. The module reserves it for one reader, so all tests are the same one."""
    READER = new("reader")

    @classmethod
    def setUpClass(cls):
        # Another reader can have used this ERP right before, for example in an earlier run.
        for _ in range(35):
            body = {"company": SETTINGS["company"], "reader": cls.READER, "position": None, "wait": 0, "accepts": []}
            if send("read_changes", body=body)[0] != 409:
                break
            time.sleep(2)

    def ask(self, position, wait=0, accepts=(), **changes):
        return {"company": SETTINGS["company"], "reader": self.READER, "position": position, "wait": wait,
                "accepts": list(accepts), **changes}

    def poll(self, position, wait=0, accepts=()):
        return self.ok("read_changes", body=self.ask(position, wait, accepts))

    def connect(self):
        """Read everything that other tests have left."""
        found = self.poll(None)
        self.assertEqual((found["reset"], found["bank_periods"], found["invoices"], found["requests"]),
                         (True, [], [], []))
        position = found["position"]
        while (found := self.poll(position))["position"] != position:
            position = found["position"]
        return position

    def test_a_waiting_request_ends_with_the_change(self):
        _, invoice = self.create()
        position = self.connect()
        with ThreadPoolExecutor() as pool:
            waiting = pool.submit(lambda: (self.poll(position, 25), time.monotonic()))
            time.sleep(2)
            self.assertFalse(waiting.done())
            self.accountant("edit", invoice["id"], "2026-12-28")
            edited = time.monotonic()
            found, answered = waiting.result()
        self.assertLess(answered - edited, 3)
        self.assertEqual((found["reset"], found["invoices"]), (False, [invoice["id"]]))
        # The answer got lost, so BillCraft asks with the old position.
        again = self.poll(position)
        self.assertEqual(again["invoices"], [invoice["id"]])
        self.assertEqual(self.poll(again["position"])["invoices"], [])

    def test_a_match_names_the_month_of_the_booking(self):
        _, invoice = self.create()
        self.accountant("post", invoice["id"])
        position = self.connect()
        result = subprocess.run([*SETTINGS["bank_payment_command"], invoice["id"], "2026-12-11"], check=True,
                                stdout=subprocess.PIPE, text=True).stdout
        booked = json.loads(result.splitlines()[-1])
        found = self.poll(position)
        self.assertEqual(found["bank_periods"], [
            {"bank_account": booked["account"], "from": "2026-12-11", "through": "2026-12-11"}])
        self.assertIn(invoice["id"], found["invoices"])

    def test_a_request_without_a_change_ends_in_time(self):
        position, start = self.connect(), time.monotonic()
        found = self.poll(position, 3)
        self.assertGreater(time.monotonic() - start, 2.5)
        self.assertLess(time.monotonic() - start, 6)
        self.assertEqual(found, {"position": position, "reset": False, "bank_periods": [], "invoices": [],
                                 "requests": []})

    def test_a_new_request_ends_the_older_one(self):
        position = self.connect()
        with ThreadPoolExecutor() as pool:
            waiting = pool.submit(lambda: (self.poll(position, 25), time.monotonic()))
            time.sleep(1.5)
            start = time.monotonic()
            self.poll(position)
            found, ended = waiting.result()
        self.assertLess(ended - start, 4)
        self.assertEqual(found["position"], position)

    def test_an_unknown_position_starts_again(self):
        position = self.connect()
        for unknown in ("", "x", "x:1", position + "1", position.replace(":", ":-"), None):
            self.assertTrue(self.poll(unknown)["reset"], unknown)
        # The other positions belong to an older list now.
        self.assertTrue(self.poll(position)["reset"])

    def test_a_second_billcraft_is_refused(self):
        position = self.connect()
        self.refused({409}, "read_changes", body=self.ask(position, reader=new("reader")))
        self.assertFalse(self.poll(position)["reset"])

    def test_open_work_comes_from_the_reader(self):
        self.connect()
        entry = {"id": "1", "kind": "review", "title": "Example", "invoice_number": "R-1", "invoice_date": "2026-12-01",
                 "month": None, "amount": {"amount": "1.00", "currency": "EUR", "scale": 2}, "due": None,
                 "url": "https://billcraft.example.com/#/open/x/inbox/1"}
        found = {"version": 1, "made_at": "2026-12-31T10:00:00Z", "sections": [
            {"id": "inbox", "count": 1, "url": None, "entries": [entry]},
            {"id": "later", "count": 1, "url": None, "entries": [{**entry, "kind": "later", "later": True}]}]}
        body = {"company": SETTINGS["company"], "reader": self.READER, "overview": found}
        self.ok("send_overview", body=body)
        self.ok("send_overview", body={**body, "overview": None})
        self.refused({409}, "send_overview", body={**body, "reader": new("reader")})
        unsafe = {**found, "sections": [{**found["sections"][0], "url": "javascript:alert(1)"}]}
        for changes in ({"overview": 1}, {"overview": {**found, "version": 2}}, {"overview": unsafe}, {"reader": None}):
            self.refused({400}, "send_overview", body={**body, **changes})
        self.refused({400}, "send_overview", body={"company": SETTINGS["company"], "reader": self.READER})
        self.refused({403}, "send_overview", body={**body, "company": SETTINGS["other_company"]})
        self.refused({403}, "send_overview", body=body, authorization=SETTINGS["readonly_authorization"])

    def test_live_requests_are_checked(self):
        self.connect()
        for company in [SETTINGS["other_company"], "no-such-company", 1, None]:
            self.refused({403}, "read_changes", body=self.ask(None, company=company))
            self.refused({403}, "answer_requests", body={"company": company, "results": []})
        for authorization, statuses in ((SETTINGS["readonly_authorization"], {403}), ("", {401, 403})):
            self.refused(statuses, "read_changes", body=self.ask(None), authorization=authorization)
            self.refused(statuses, "read_upload", {"company": SETTINGS["company"], "request": "x"},
                         authorization=authorization)
        for changes in ({"reader": ""}, {"reader": None}, {"position": 1}, {"wait": -1}, {"wait": "1"}, {"wait": True},
                        {"accepts": "upload"}, {"accepts": ["'"]}):
            self.refused({400}, "read_changes", body={**self.ask(None), **changes})
        result = {"request": "1", "outcome": "done", "document": None, "reason": None}
        for results in (None, [None], [{**result, "request": 1}], [{**result, "outcome": None}],
                        [{**result, "document": 1}]):
            self.refused({400}, "answer_requests", body={"company": SETTINGS["company"], "results": results})
        # BillCraft repeats a result if the answer got lost. By then, the request can be gone.
        for request in ("1", "no-such-request"):
            self.ok("answer_requests", body={"company": SETTINGS["company"], "results": [{**result, "request": request}]})
            # Not a 404, which means that the module is missing.
            self.refused({409}, "read_upload", {"company": SETTINGS["company"], "request": request})


class VendorTests(LiveTests):
    """The vendor sync. It uses the live connection, and therefore the same reader."""
    SYNC = ("find_vendors", "start_vendors", "keep_erp_value", "link_vendor", "create_vendor")
    ADDRESS = {"street": "Hauptstraße 1", "street2": "Top 2", "postal_code": "4020", "city": "Linz", "region": "", "country": "AT"}

    def vendor(self, id=None):
        [found] = self.ok("read_vendors", body={"company": SETTINGS["company"], "ids": [id or SETTINGS["vendor"]]})["vendors"]
        return found["vendor"]

    def change(self, **values):
        found = self.vendor()
        body = {"company": SETTINGS["company"], "expected": {"id": found["id"], "revision": found["revision"]}, "values": values}
        return self.ok("update_vendor", body=body)["vendor"]

    def test_suppliers_are_read_and_listed(self):
        found = self.vendor()
        self.assertEqual(set(found), {"id", "revision", "active", "changed_at", "changed_by", "url", "values", "other_accounts"})
        self.assertEqual(set(found["values"]), {"name", "vat_id", "email", "website", "address", "iban", "bic"})
        self.assertEqual((found["id"], found["active"], set(found["values"]["address"])), (SETTINGS["vendor"], True, set(self.ADDRESS)))
        self.assertIsNone(self.vendor("999999999"))
        self.assertIsNone(self.vendor(SETTINGS["other_company_vendor"]))
        listed, cursor = [], None
        while True:
            page = self.ok("list_vendors", {"company": SETTINGS["company"], **({"cursor": cursor} if cursor else {})})
            listed += [item["id"] for item in page["items"]]
            if not (cursor := page["next_cursor"]):
                break
        self.assertEqual(len(listed), len(set(listed)))
        self.assertIn(SETTINGS["vendor"], listed)
        self.assertNotIn(SETTINGS["other_company_vendor"], listed)

    def test_only_synced_details_change_and_only_while_the_sync_is_on(self):
        self.poll(None, accepts=self.SYNC)
        name = self.vendor()["values"]["name"]
        found = self.change(address=self.ADDRESS, email="office@example.com")
        self.assertEqual((found["values"]["address"], found["values"]["email"], found["values"]["name"]),
                         (self.ADDRESS, "office@example.com", name))
        self.assertEqual(self.vendor(), found)
        # An empty country means that BillCraft does not know it.
        self.assertEqual(self.change(address={**self.ADDRESS, "city": "Wels", "country": ""})["values"]["address"]["country"], "AT")
        found = self.vendor()
        body = {"company": SETTINGS["company"], "expected": {"id": found["id"], "revision": found["revision"]}}
        for values in ({}, None, {"iban": "AT611904300234573201"}, {"name": "Other", "bic": "BKAUATWW"}, {"active": False}, {"name": 1}):
            self.refused({400}, "update_vendor", body={**body, "values": values})
        self.refused({409}, "update_vendor", body={**body, "expected": {**body["expected"], "revision": "x"}, "values": {"email": ""}})
        self.refused({409}, "update_vendor", body={**body, "expected": {"id": "999999999", "revision": "x"}, "values": {"email": ""}})
        self.refused({400, 417, 422}, "update_vendor", body={**body, "values": {"address": {**self.ADDRESS, "country": "XX"}}})
        self.refused({403}, "update_vendor", body={**body, "values": {"email": ""}}, authorization=SETTINGS["readonly_authorization"])
        self.poll(None, accepts=["upload"])
        self.refused({403}, "update_vendor", body={**body, "values": {"email": ""}})
        self.assertEqual(self.vendor(), found)

    def test_a_changed_supplier_is_reported_without_an_echo(self):
        def settled(position):
            while (found := self.poll(position, accepts=self.SYNC))["position"] != position:
                position = found["position"]
            return position
        position = settled(self.poll(None, accepts=self.SYNC)["position"])
        name = new("Supplier")
        subprocess.run([*SETTINGS["rename_vendor_command"], SETTINGS["other_vendor"], name], check=True, stdout=subprocess.DEVNULL)
        found = self.poll(position, accepts=self.SYNC)
        self.assertEqual(found["vendors"], [SETTINGS["other_vendor"]])
        self.assertEqual(self.vendor(SETTINGS["other_vendor"])["values"]["name"], name)
        position = settled(found["position"])
        self.change(website=f"https://{name.lower()}.example.com")
        self.assertEqual(self.poll(position, accepts=self.SYNC)["position"], position)


# Only their helpers are inherited.
for tests in (LiveTests, VendorTests):
    for name in dir(tests.__base__):
        if name.startswith("test_"):
            setattr(tests, name, None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plugin", help="plugin ID, whose manifest declares the endpoints")
    parser.add_argument("settings", type=Path, help="file written by the module's start script")
    parser.add_argument("tests", nargs="*", help="only these, for example LiveTests or ServerTests.test_health")
    args = parser.parse_args()
    manifest = json.loads((ROOT / "src" / args.plugin / "manifest.json").read_text())
    ENDPOINTS.update((endpoint["name"], endpoint) for endpoint in manifest["endpoints"])
    SETTINGS.update(json.loads(args.settings.read_text()))
    unittest.main(argv=["test-erp-server", *args.tests], verbosity=2)


if __name__ == "__main__":
    main()
