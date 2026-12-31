#!/usr/bin/env python3
"""Simultaneous requests over HTTP, each in its own database transaction.

Usage: test_concurrency.py <settings.json written by start.sh> [LiveTests]

With `--workers=3` in ODOO_SERVER_OPTIONS of start.sh, LiveTests also covers Odoo with worker processes.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.cookiejar import CookieJar
import json
from pathlib import Path
import subprocess
import sys
from threading import Barrier
import time
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen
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


class MatchingTests(unittest.TestCase):
    """Two people on the BillCraft page. Each has a session."""

    def setUp(self):
        admin = SETTINGS["invoice_post_command"]
        self.base_url, self.password = admin[2], admin[3]
        self.people = [self.sign_in(), self.sign_in()]
        self.company = int(COMPANY)

    def sign_in(self):
        opener = build_opener(HTTPCookieProcessor(CookieJar()))
        self.ask(opener, "/web/session/authenticate", db="billcraft", login="admin", password=self.password)
        return opener

    def ask(self, opener, path, **params):
        body = json.dumps({"jsonrpc": "2.0", "params": params}).encode()
        with opener.open(Request(self.base_url + path, body, {"Content-Type": "application/json"}), timeout=60) as response:
            return json.load(response)

    def page(self, person, action, **params):
        return self.ask(self.people[person], f"/billcraft/page/bank/{action}", company_ids=[self.company],
                        company_id=self.company, **params)

    def rpc(self, model, method, *args, **options):
        reply = self.ask(self.people[0], "/web/dataset/call_kw", model=model, method=method, args=args, kwargs=options)
        self.assertNotIn("error", reply)
        return reply["result"]

    def bill(self):
        _, reply = save(new_draft())
        subprocess.run([*SETTINGS["invoice_post_command"], reply["invoice"]["id"]], check=True)
        return reply["invoice"]["id"]

    def booking(self):
        journal, = self.rpc("account.journal", "search", [("type", "=", "bank"), ("company_id", "=", self.company)], limit=1)
        [found] = self.rpc("account.bank.statement.line", "create", [
            {"date": "2026-12-11", "journal_id": journal, "amount": -120.1, "payment_ref": new("Transfer")}])
        return str(found)

    def at_once(self, *pairs):
        """Both have checked the amounts before either of them confirms."""
        plans = [self.page(person, "prepare", booking=booking, invoices=[bill])["result"]
                 for person, (booking, bill) in enumerate(pairs)]
        return together(*(lambda person=person, booking=booking, bill=bill: self.page(
            person, "match", booking=booking, invoices=[bill], token=plans[person]["token"])
            for person, (booking, bill) in enumerate(pairs)))

    def open_amounts(self, *bills):
        return sorted(row["amount_residual"] for row in self.rpc("account.move", "read", [int(id) for id in bills], ["amount_residual"]))

    def test_one_booking_pays_one_bill(self):
        booking, bills = self.booking(), (self.bill(), self.bill())
        answers = self.at_once(*((booking, bill) for bill in bills))
        self.assertEqual(sum("result" in answer for answer in answers), 1, answers)
        self.assertEqual(self.open_amounts(*bills), [0, 120.1])

    def test_one_bill_is_paid_once(self):
        bill = self.bill()
        answers = self.at_once((self.booking(), bill), (self.booking(), bill))
        self.assertEqual(sum("result" in answer for answer in answers), 1, answers)
        self.assertEqual(self.open_amounts(bill), [0])


def sql(text):
    return subprocess.run(SETTINGS["sql_command"], input=text, check=True, stdout=subprocess.PIPE, text=True).stdout


def change(bill, before=""):
    """A change of a bill, in a transaction of its own."""
    sql(f"BEGIN; INSERT INTO billcraft_change (company_id, bill_number, journal_number, attempts, position)"
        f" VALUES ({COMPANY}, {bill}, 0, 0, 0); {before} COMMIT;")


class LiveTests(unittest.TestCase):
    def setUp(self):
        sql("DELETE FROM billcraft_connection; DELETE FROM billcraft_change;")

    tearDown = setUp

    def poll(self, position, wait=0):
        body = {"company": COMPANY, "reader": "test", "position": position, "wait": wait, "accepts": []}
        status, reply = call("changes", data=json.dumps(body).encode(), Content_Type="application/json")
        self.assertEqual(status, 200, reply)
        return reply

    def test_a_late_commit_is_not_skipped(self):
        position = self.poll(None)["position"]
        with ThreadPoolExecutor() as pool:
            slow = pool.submit(change, 1, "SELECT pg_sleep(4);")
            time.sleep(1.5)
            change(2)
            first = self.poll(position)
            self.assertEqual(first["invoices"], ["2"])
            slow.result()
        second = self.poll(first["position"])
        self.assertEqual(second["invoices"], ["1"])
        self.assertEqual(self.poll(second["position"])["invoices"], [])

    def test_simultaneous_changes_all_arrive(self):
        position, found = self.poll(None)["position"], []
        with ThreadPoolExecutor(6) as pool:
            changes = [pool.submit(change, number) for number in range(1, 31)]
            while True:
                finished = all(change.done() for change in changes)
                batch = self.poll(position)
                position = batch["position"]
                found += batch["invoices"]
                if finished and not batch["invoices"]:
                    break
        self.assertCountEqual(found, [str(number) for number in range(1, 31)])

    def test_a_waiting_request_leaves_room_for_people(self):
        position = self.poll(None)["position"]

        def ping(_):
            started = time.monotonic()
            urlopen(f"{SETTINGS['base_url']}/web/login", timeout=60).close()
            return time.monotonic() - started

        with ThreadPoolExecutor(20) as pool:
            started = time.monotonic()
            waiting = pool.submit(lambda: (self.poll(position, 8), time.monotonic() - started))
            time.sleep(2)
            for _ in range(5):
                # No transaction stays open meanwhile.
                longest = sql("SELECT coalesce(max(extract(epoch FROM now() - xact_start)), 0) FROM pg_stat_activity"
                              " WHERE datname = 'billcraft' AND pid != pg_backend_pid()")
                self.assertLess(float(longest), 1)
            self.assertLess(max(pool.map(ping, range(30))), 5)
            self.assertGreater(waiting.result()[1], 7)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0], *sys.argv[2:]], verbosity=2)
