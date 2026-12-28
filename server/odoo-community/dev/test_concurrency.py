#!/usr/bin/env python3
"""Simultaneous requests over HTTP, each in its own database transaction.

Usage: test_concurrency.py <settings.json written by start.sh>
"""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sys
from threading import Barrier
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import uuid

REQUESTS = 6
# How often a request is sent while Odoo is busy.
ATTEMPTS = 10
SETTINGS = json.loads(Path(sys.argv[1]).read_text())
COMPANY = SETTINGS["company"]


def new(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def call(name, query=None, data=None, **headers):
    request = Request(f"{SETTINGS['base_url']}/billcraft/v1/{name}?{urlencode(query or {})}", data=data, headers={
        "Authorization": SETTINGS["authorization"], **{key.replace("_", "-"): value for key, value in headers.items()}})
    try:
        with urlopen(request, timeout=60) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


def save(draft, key=None):
    return call("draft", data=json.dumps(draft).encode(), Content_Type="application/json",
                Idempotency_Key=key or new("key"))


def upload(document, invoice, content):
    """Odoo gives up after five conflicts. Like BillCraft, repeat the upload with the same key then."""
    key = new("key")
    digest = base64.b64encode(hashlib.sha256(content).digest()).decode()
    for _ in range(ATTEMPTS):
        reply = call("original", {"company": COMPANY, "document": document, "invoice": invoice, "file_name": "R.pdf"},
                     content, Content_Type="application/pdf", Content_Digest=f"sha-256=:{digest}:", Idempotency_Key=key)
        if reply[0] != 503:
            break
    return reply


def together(*actions):
    barrier = Barrier(len(actions))

    def run(action):
        barrier.wait()
        return action()

    with ThreadPoolExecutor(len(actions)) as pool:
        return list(pool.map(run, actions))


def new_draft(**changes):
    return {"company": COMPANY, "document": new("doc"), "document_sha256": "a" * 64, "expected": None,
            "vendor": SETTINGS["vendor"], "tags": [SETTINGS["tag"]], "invoice_number": new("R"),
            "invoice_date": "2026-12-01", "posting_date": None, "due_date": None, "service_period": None,
            "total": {"amount": "120.10", "currency": SETTINGS["currency"], "scale": 2}, "subtotal": None,
            "taxes": [], "payment": None, **changes}


def bills(draft):
    query = {"company": COMPANY, "document": draft["document"], "invoice_number": draft["invoice_number"]}
    return [match["invoice"] for match in call("invoices", query)[1]["matches"]]


class ConcurrencyTests(unittest.TestCase):
    def test_the_same_key_creates_one_bill(self):
        draft, key = new_draft(), new("key")
        replies = together(*[lambda: save(draft, key)] * REQUESTS)
        self.assertEqual(replies, [(200, replies[0][1])] * REQUESTS)
        self.assertEqual([bill["id"] for bill in bills(draft)], [replies[0][1]["invoice"]["id"]])

    def test_different_keys_create_one_bill(self):
        draft = new_draft()
        replies = together(*[lambda: save(draft)] * REQUESTS)
        self.assertEqual(sorted(status for status, _ in replies), [200] + [409] * (REQUESTS - 1))
        self.assertEqual(len(bills(draft)), 1)

    def test_one_of_several_updates_wins(self):
        draft = new_draft()
        invoice = save(draft)[1]["invoice"]
        updates = [{**draft, "expected": invoice, "invoice_number": new("R")} for _ in range(REQUESTS)]
        replies = together(*[lambda update=update: save(update) for update in updates])
        self.assertEqual(sorted(status for status, _ in replies), [200] + [409] * (REQUESTS - 1))
        [won] = [update for update, (status, _) in zip(updates, replies) if status == 200]
        self.assertEqual(bills(draft)[0]["invoice_number"], won["invoice_number"])

    def test_the_same_file_is_stored_once(self):
        draft = new_draft()
        invoice = save(draft)[1]["invoice"]["id"]
        # Large enough to show that a repeated attempt has the whole body.
        content = b"%PDF-1.7 " + bytes(5_000_000)
        replies = together(*[lambda: upload(draft["document"], invoice, content)] * REQUESTS)
        self.assertEqual(replies, [(200, replies[0][1])] * REQUESTS)
        self.assertEqual(bills(draft)[0]["attachments"], [replies[0][1]["attachment"]])

    def test_an_upload_does_not_disturb_an_update(self):
        draft = new_draft()
        invoice = save(draft)[1]["invoice"]
        update = {**draft, "expected": invoice, "invoice_number": new("R")}
        replies = together(lambda: save(update), lambda: upload(draft["document"], invoice["id"], b"%PDF-1.7"))
        self.assertEqual([status for status, _ in replies], [200, 200], replies)
        [bill] = bills(update)
        self.assertEqual((bill["invoice_number"], len(bill["attachments"])), (update["invoice_number"], 1))


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
