"""The live connection to BillCraft. test.py runs this in the container of start.py."""

import json
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import admin
import frappe
from test_changes import BOOKED, ChangeTests
from test_native import BASE, SETTINGS, NativeTests, new, send
from test_routing import API, UPLOAD, RoutingTests

from billcraft_connector import changes, live

CHANGE, CONNECTION = live.CHANGE, live.CONNECTION


class LiveTests(unittest.TestCase):
    commit, draft, create, update = NativeTests.commit, NativeTests.draft, NativeTests.create, NativeTests.update
    doc, read, posted, pay = NativeTests.doc, NativeTests.read, NativeTests.posted, NativeTests.pay
    book, new_bank, refused = NativeTests.book, NativeTests.new_bank, NativeTests.refused
    route, reset = RoutingTests.route, RoutingTests.reset
    request, upload, retry = RoutingTests.request, RoutingTests.upload, RoutingTests.retry
    content, notify = RoutingTests.content, ChangeTests.notify
    setUpClass = classmethod(RoutingTests.setUpClass.__func__)

    def setUp(self):
        RoutingTests.setUp(self)
        # The checks of the server protocol leave a connection.
        self.reset()

    def poll(self, position, wait=0, accepts=(), **options):
        body = {"company": SETTINGS["company"], "reader": "test", "position": position, "wait": wait,
                "accepts": list(accepts), **options}  # fmt: skip
        status, reply = send("changes", body=body)
        self.assertEqual(status, 200, reply)
        frappe.db.rollback()
        return reply

    def connect(self, accepts=()):
        self.commit()
        return self.poll(None, accepts=accepts)["position"]

    def note(self, invoice):
        changes.record(SETTINGS["company"], invoice=invoice)

    def elsewhere(self, action):
        """Run something in a transaction of its own."""

        def run():
            frappe.init("127.0.0.1")
            frappe.connect()
            try:
                action()
            finally:
                frappe.destroy()

        thread = threading.Thread(target=run)
        thread.start()
        return thread

    def answer(self, request, outcome="done", document=None, reason=None):
        result = {"request": request["id"], "outcome": outcome, "document": document, "reason": reason}
        status, reply = send("results", body={"company": SETTINGS["company"], "results": [result]})
        self.assertEqual(status, 200, reply)
        frappe.db.rollback()

    # Changes

    def test_nothing_is_stored_before_billcraft_connects(self):
        self.note("early")
        self.commit()
        self.assertEqual(frappe.db.count(CHANGE), 0)
        position = self.connect()
        self.note("later")
        self.commit()
        self.assertEqual(self.poll(position)["invoices"], ["later"])

    def test_a_late_commit_is_not_skipped(self):
        position = self.connect()
        stored, finish = threading.Event(), threading.Event()

        def slow():
            self.note("slow")
            stored.set()
            finish.wait(30)
            frappe.db.commit()

        thread = self.elsewhere(slow)
        self.assertTrue(stored.wait(30))
        self.note("fast")
        self.commit()
        found = self.poll(position)
        self.assertEqual(found["invoices"], ["fast"])
        finish.set()
        thread.join()
        found = self.poll(found["position"])
        self.assertEqual(found["invoices"], ["slow"])
        self.assertEqual(self.poll(found["position"])["invoices"], [])
        self.assertEqual(frappe.db.count(CHANGE), 0)

    def test_a_rolled_back_change_is_not_reported(self):
        position = self.connect()
        self.note("never")
        frappe.db.rollback()
        self.assertEqual(self.poll(position)["invoices"], [])

    def test_simultaneous_bookings_all_arrive(self):
        position = self.connect()
        number = iter(range(1000))

        def book():
            for _ in range(10):
                self.note(f"i{next(number)}")
                frappe.db.commit()

        threads = [self.elsewhere(book) for _ in range(6)]
        found = []
        while any(thread.is_alive() for thread in threads) or not found or batch["invoices"]:
            batch = self.poll(position)
            position = batch["position"]
            found += batch["invoices"]
        self.assertCountEqual(found, [f"i{n}" for n in range(60)])

    def test_a_large_reconciliation_arrives_in_parts(self):
        position = self.connect()
        for number in range(live.ROWS + 20):
            changes.record(SETTINGS["company"], invoice=f"i{number}")
            changes.record(SETTINGS["company"], booking=frappe._dict(bank_account=self.bank, date=BOOKED))
        self.commit()
        found = []
        while (batch := self.poll(position))["position"] != position:
            self.assertLessEqual(len(batch["invoices"]), live.ROWS)
            self.assertLessEqual(len(batch["bank_periods"]), 1)
            position = batch["position"]
            found += batch["invoices"]
        self.assertCountEqual(found, [f"i{number}" for number in range(live.ROWS + 20)])

    @property
    def bank(self):
        if not hasattr(LiveTests, "_bank"):
            LiveTests._bank = self.new_bank().name
        return LiveTests._bank

    def test_a_list_that_grows_or_ages_too_much_starts_again(self):
        def abandon():
            frappe.db.set_value(CONNECTION, {"company": SETTINGS["company"]}, "seen", time.time() - live.MAX_AGE - 1)

        def grow():
            live.MAX_ROWS, before = 0, live.MAX_ROWS
            self.addCleanup(setattr, live, "MAX_ROWS", before)

        for reason in (abandon, grow):
            position = self.connect()
            self.note("old")
            self.commit()
            live.tidy()
            self.assertEqual(frappe.db.count(CHANGE), 1)
            reason()
            self.commit()
            live.tidy()
            self.note("ignored")
            self.commit()
            self.assertEqual(frappe.db.count(CHANGE), 0)
            self.assertTrue(self.poll(position)["reset"])

    def test_a_change_is_not_also_sent_as_a_notification(self):
        self.notify()
        position = self.connect()
        self.note("a")
        self.commit()
        changes.deliver(SETTINGS["company"])
        self.assertEqual(self.billcraft.changes, [])
        # BillCraft stopped, and the notification reaches another way.
        frappe.db.set_value(CONNECTION, {"company": SETTINGS["company"]}, "seen", time.time() - live.ACTIVE - 1)
        self.commit()
        self.billcraft.credentials.clear()
        changes.deliver(SETTINGS["company"])
        # It failed, but BillCraft can still fetch the change.
        self.assertEqual(self.poll(position)["invoices"], ["a"])
        self.billcraft.credentials.add("bc_test")
        self.note("b")
        frappe.db.set_value(CONNECTION, {"company": SETTINGS["company"]}, "seen", time.time() - live.ACTIVE - 1)
        self.commit()
        changes.deliver(SETTINGS["company"])
        changes.deliver(SETTINGS["company"])
        self.assertEqual([change["invoices"] for change in self.billcraft.changes], [["b"]])
        # The notification can have reached another BillCraft than this one.
        self.assertEqual(self.poll(None)["invoices"], [])
        position = self.connect()
        self.note("c")
        self.away()
        changes.deliver(SETTINGS["company"])
        self.assertEqual(self.poll(position)["invoices"], ["c"])

    def away(self, seconds=live.ACTIVE + 1):
        """BillCraft has not asked for some time."""
        frappe.db.set_value(CONNECTION, {"company": SETTINGS["company"]}, "seen", time.time() - seconds)
        self.commit()

    def test_a_full_list_still_becomes_notifications(self):
        self.notify()
        self.connect()
        self.note("a")
        self.away()
        with patch.object(live, "MAX_ROWS", 0):
            live.tidy()
        changes.deliver(SETTINGS["company"])
        self.assertEqual([change["invoices"] for change in self.billcraft.changes], [["a"]])
        self.assertEqual(frappe.db.count(CHANGE), 0)

    def test_everything_is_read_once_more_after_the_first_connection(self):
        """A long import can have begun before it."""
        position = self.connect()
        self.assertFalse(self.poll(position)["reset"])
        frappe.db.set_value(CONNECTION, {"company": SETTINGS["company"]}, "again_at", time.time() - 1)
        self.commit()
        found = self.poll(position)
        self.assertTrue(found["reset"])
        self.assertFalse(self.poll(found["position"])["reset"])
        # An ordinary reset does not cause it again.
        self.assertEqual(frappe.db.get_value(CONNECTION, {"company": SETTINGS["company"]}, "again_at"), 0)

    def test_a_copy_of_billcraft_takes_over_after_a_minute(self):
        position = self.connect()
        self.note("a")
        self.commit()
        first = self.poll(position)
        copy = {"company": SETTINGS["company"], "reader": "copy", "position": position, "wait": 0, "accepts": []}
        self.refused(409, send("changes", body=copy))
        self.away(live.RESERVED + 1)
        # The copy has not saved the last batch, so it gets it again.
        self.assertEqual(self.poll(position, reader="copy")["invoices"], ["a"])
        self.poll(first["position"].replace(":1", ":2"), reader="copy")
        self.refused(409, send("changes", body={**copy, "reader": "test"}))
        # The first one returns with a position that the copy has already passed.
        self.away(live.RESERVED + 1)
        self.assertTrue(self.poll(first["position"])["reset"])

    def test_only_the_service_account_can_use_the_list(self):
        person = admin.account(new("person") + "@example.com", "Accounts Manager")
        self.commit()
        body = {"company": SETTINGS["company"], "reader": "x", "position": None, "wait": 0, "accepts": []}
        self.refused(403, send("changes", body=body, authorization=person))
        body = {"company": SETTINGS["company"], "results": []}
        self.refused(403, send("results", body=body, authorization=person))

    # Waiting

    def test_waiting_requests_leave_room_for_people(self):
        """With 2 workers of 4 threads, as in the Runtipi app."""
        other = admin.account(new("other") + "@example.com", admin.ROLE)
        permission = frappe.get_all("User Permission", {"allow": "Company"}, pluck="name", order_by="creation desc")[0]
        frappe.db.set_value("User Permission", permission, "for_value", SETTINGS["other_company"])
        self.commit()
        companies = [(SETTINGS["company"], None), (SETTINGS["other_company"], other)]
        ends = []

        def wait(company, authorization):
            body = {"company": company, "reader": "test", "position": None, "wait": 0, "accepts": []}
            body["position"] = send("changes", body=body, authorization=authorization)[1]["position"]
            started = time.monotonic()
            reply = send("changes", body={**body, "wait": 8}, authorization=authorization)
            ends.append(time.monotonic() - started)
            return reply

        def ping(_):
            started = time.monotonic()
            urlopen(API + "method/ping", timeout=30).close()
            return time.monotonic() - started

        with ThreadPoolExecutor(20) as pool:
            waiting = [pool.submit(wait, *company) for company in companies]
            time.sleep(3)
            # No transaction stays open meanwhile.
            frappe.db.rollback()
            root = admin.root()
            opened = 0
            for _ in range(40):
                [[count]] = root.sql(
                    "select count(*) from information_schema.innodb_trx where trx_mysql_thread_id != connection_id()")
                opened += count > 0
                time.sleep(0.05)
            # Only the short looks once a second.
            self.assertLess(opened, 10)
            times = list(pool.map(ping, range(60)))
            for found in waiting:
                self.assertEqual(found.result()[0], 200)
        self.assertLess(max(times), 3)
        self.assertGreater(min(ends), 7)

    def test_only_a_few_requests_wait(self):
        position = self.connect()
        # Two other companies wait already.
        for name in ("A", "B"):
            doc = frappe.get_doc({"doctype": CONNECTION, "company": new(name), "waiting_until": time.time() + 60})
            doc.db_insert()
        self.commit()
        started = time.monotonic()
        self.poll(position, 10)
        self.assertLess(time.monotonic() - started, 3)
        frappe.db.sql(f"update `tab{CONNECTION}` set waiting_until = %s where company != %s",
                      (time.time() - 1, SETTINGS["company"]))  # fmt: skip
        self.commit()
        started = time.monotonic()
        self.poll(position, 3)
        self.assertGreater(time.monotonic() - started, 2.5)

    # Uploads that BillCraft fetches

    def fetch(self, request):
        query = urlencode({"company": SETTINGS["company"], "request": request["id"]})
        with urlopen(Request(f"{BASE}upload?{query}", headers={"Authorization": SETTINGS["authorization"]})) as reply:
            self.assertEqual(reply.headers["Content-Type"], "application/pdf")
            return reply.read()

    def test_billcraft_fetches_uploads_without_an_address(self):
        self.route(address="", credential="")
        content = self.content()
        status, first = self.upload(content)
        self.assertEqual((status, first["status"]), (200, "Not Sent"), first)
        self.assertIn("not connected", first["reason"])
        position = self.connect()
        # BillCraft does not allow uploads yet.
        self.assertEqual(self.poll(position)["requests"], [])
        self.assertIn("does not accept", self.retry(first["name"])["reason"])
        found = self.poll(position, accepts=["upload"])
        [request] = found["requests"]
        self.assertEqual((request["kind"], request["input"]["file_name"]), ("upload", "../R 1.pdf"))
        self.assertEqual(self.fetch(request), content)
        # Not again until BillCraft answers, but after a reset.
        self.assertEqual(self.poll(found["position"], accepts=["upload"])["requests"], [])
        self.assertIn("fetches the file now", self.retry(first["name"])["reason"])
        found = self.poll(self.connect(["upload"]), accepts=["upload"])
        self.assertEqual(found["requests"], [request])
        for outcome in ("done", "refused"):
            self.answer(request, outcome, "doc-1")
            doc = frappe.get_doc(UPLOAD, first["name"])
            self.assertEqual((doc.status, doc.document), ("Accepted", "doc-1"))
        status, reply = self.request("method/billcraft_connector.uploads.status", {"name": first["name"]})
        self.assertEqual(reply["message"]["status"], "Accepted")
        self.assertEqual(self.billcraft.requests, [])
        self.assertFalse(frappe.db.exists("Notification Log", {"document_name": first["name"]}))

    def test_the_person_hears_about_a_late_result(self):
        self.route(address="", credential="")
        _, sent = self.upload(self.content())
        frappe.db.set_value(UPLOAD, sent["name"], "sent_at", frappe.utils.add_to_date(frappe.utils.now(), hours=-1))
        self.commit()
        [request] = self.poll(self.connect(["upload"]), accepts=["upload"])["requests"]
        self.answer(request, "refused", None, "rejected")
        told = frappe.get_doc("Notification Log", {"document_name": sent["name"]})
        self.assertEqual(told.for_user, frappe.db.get_value(UPLOAD, sent["name"], "owner"))
        self.assertIn("Only PDFs", told.subject)
        # The person can be gone by then.
        _, sent = self.upload(self.content())
        frappe.db.set_value(UPLOAD, sent["name"], "owner", "nobody@example.com")
        self.commit()
        [request] = self.poll(self.connect(["upload"]), accepts=["upload"])["requests"]
        self.answer(request, "refused", None, "rejected")
        self.assertEqual(frappe.db.get_value(UPLOAD, sent["name"], "status"), "Failed")

    def test_another_attempt_does_not_overwrite_a_result(self):
        self.route(address="", credential="")
        _, sent = self.upload(self.content())
        locked = threading.Event()

        def finish():
            doc = frappe.get_doc(UPLOAD, sent["name"], for_update=True)
            locked.set()
            time.sleep(2)
            doc.db_set("status", "Accepted")
            frappe.db.commit()

        thread = self.elsewhere(finish)
        self.assertTrue(locked.wait(30))
        self.assertEqual(self.retry(sent["name"])["status"], "Accepted")
        thread.join()

    def test_the_person_sees_why_billcraft_took_no_file(self):
        self.route(address="", credential="")
        position = self.connect(["upload"])
        for outcome, reason, expected, text in [
            ("known", "pending", "Already in BillCraft", "waiting in the inbox"),
            ("known", "surprise", "Already in BillCraft", "ignored and deleted"),
            ("refused", "rejected", "Failed", "Only PDFs"),
            ("refused", "missing", "Failed", "missing or has changed"),
            ("refused", "unavailable", "Failed", "Try again later"),
            ("not_allowed", None, "Failed", "does not accept uploads"),
            ("unsupported", None, "Failed", "cannot fetch uploads"),
        ]:
            _, sent = self.upload(self.content())
            found = self.poll(position, accepts=["upload"])
            position = found["position"]
            self.answer(found["requests"][0], outcome, "doc", reason)
            doc = frappe.get_doc(UPLOAD, sent["name"])
            self.assertEqual(doc.status, expected)
            self.assertIn(text, doc.reason)
        # Another attempt is a new request.
        self.retry(sent["name"])
        [again] = self.poll(position, accepts=["upload"])["requests"]
        self.assertNotEqual(again["id"], found["requests"][0]["id"])
        frappe.delete_doc(UPLOAD, sent["name"])
        self.commit()
        query = {"company": SETTINGS["company"], "request": again["id"]}
        self.refused(409, send("upload", query))

    def test_invoices_are_refused_without_an_address(self):
        settings = self.route(address="", credential="")
        self.assertFalse(settings.check_connection()["live"]["active"])
        self.connect(["upload"])
        self.assertEqual(settings.check_connection()["live"].pop("active"), True)
        text = RoutingTests.assert_refused(self, lambda: RoutingTests.invoice(self).insert())
        self.assertNotIn("href", text)
        status, reply = self.request("method/billcraft_connector.routing.routed_companies", {})
        self.assertEqual(reply["message"]["inboxes"], {SETTINGS["company"]: None})
        for values in ({"address": ""}, {"credential": ""}):
            with self.assertRaises(frappe.ValidationError):
                self.route(**values)


if __name__ == "__main__":
    SETTINGS.update(json.loads(sys.argv.pop(1)))
    admin.connect()
    names = sys.argv[1:] or ["LiveTests"]
    # The imported classes have their own scripts.
    suite = unittest.defaultTestLoader.loadTestsFromNames(names, sys.modules["__main__"])
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
