"""Links between existing invoices on the BillCraft page. test.py runs this in the container of start.py."""

import json
import sys
import unittest
import unittest.mock
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import admin
import frappe
from frappe.permissions import add_user_permission
from test_live import LiveTests
from test_native import SETTINGS, NativeTests, new, send
from test_page import PageTests
from test_routing import API, INVOICE, PERSON, RoutingTests

from billcraft_connector import links, live

KINDS = ["find_unlinked", "link_invoice"]


class LinkTests(unittest.TestCase):
    commit, user, invoice = NativeTests.commit, PageTests.user, RoutingTests.invoice
    poll, setUpClass = LiveTests.poll, classmethod(RoutingTests.setUpClass.__func__)

    def setUp(self):
        RoutingTests.setUp(self)
        self.reset()
        self.position = self.poll(None, accepts=KINDS)["position"]

    def reset(self):
        RoutingTests.reset(self)
        frappe.db.delete(links.LINK)
        self.commit()

    def call(self, method, data=None, authorization=None, company=None):
        """The status, and the result or the messages."""
        self.commit()
        url, values = f"{API}method/billcraft_connector.links.{method}", {"company": company or SETTINGS["company"], **(data or {})}
        body = None if data is None else json.dumps(values).encode()
        url = f"{url}?{urlencode(values)}" if data is None else url
        headers = {"Authorization": authorization or self.person, "Content-Type": "application/json"}
        try:
            with urlopen(Request(url, body, headers), timeout=100) as reply:
                return reply.status, json.loads(reply.read()).get("message")
        except HTTPError as error:
            with error:
                return error.code, str(json.loads(error.read()).get("_server_messages"))
        finally:
            frappe.db.rollback()

    def state(self, **options):
        status, found = self.call("state", **options)
        self.assertEqual(status, 200, found)
        return found

    def requests(self):
        found = self.poll(self.position, accepts=KINDS)
        self.position = found["position"]
        return found["requests"]

    def answer(self, request, outcome="done", reason=None, **more):
        result = {"request": request["id"], "outcome": outcome, "document": None, "reason": reason, **more}
        status, reply = send("results", body={"company": SETTINGS["company"], "results": [result]})
        self.assertEqual(status, 200, reply)
        frappe.db.rollback()

    def stored(self, **values):
        invoice = self.invoice(due_date="2026-12-31", posting_date="2026-12-01", set_posting_time=1, **values).insert()
        self.commit()
        return invoice

    def entry(self, document, *invoices, **changes):
        """What BillCraft sends about its invoice, with the values of the first of these."""
        first = invoices[0] if invoices else None
        return {
            "id": document, "version": "v1", "vendor": "Vendor", "vendor_record": SETTINGS["vendor"], "kind": "invoice",
            "invoice_number": first.bill_no if first else "none", "invoice_date": "2026-12-01", "due_date": "2026-12-31",
            "total": {"amount": "10", "currency": first.currency if first else "EUR", "scale": 0}, "url": None, "obstacle": None,
            "matches": [{"record": row.billcraft_id, "basis": "invoice_number", "linked": False} for row in invoices], **changes,
        }  # fmt: skip

    def share(self, *entries, linked=(), **changes):
        """BillCraft answers the request for its invoices."""
        self.assertEqual(self.call("search", {"skip": changes.get("skip", 0)})[0], 200)
        [request] = self.requests()
        data = {"version": 1, "count": len(entries), "skip": 0, "linked": list(linked), "entries": list(entries), **changes}
        self.answer(request, data=data)
        return request

    def link(self, entry, **options):
        """What the person confirms after the comparison."""
        match = entry["matches"][0]
        values = {"document": entry["id"], "version": entry["version"], "record": match["record"], "revision": match["revision"]}
        return self.call("link", values, **options)

    def test_matches_are_listed_with_every_difference(self):
        one, first, second = self.stored(), self.stored(), self.stored()
        foreign = self.stored(supplier=admin.supplier(new("Vendor")).name, bill_no=one.bill_no)
        request = self.share(
            self.entry("one", one, total={"amount": "10.00", "currency": one.currency, "scale": 2}),
            self.entry("several", first, second, due_date=None), self.entry("none"),
            self.entry("foreign", foreign, obstacle="vendor", vendor_record=None))  # fmt: skip
        self.assertEqual(request["input"]["skip"], 0)
        self.assertLessEqual({row.billcraft_id for row in (one, first, second, foreign)}, set(request["input"]["records"]))
        found = self.state()
        self.assertEqual((found["state"], found["allowed"], found["count"], found["waiting"], found["next"]), ("on", True, 4, False, None))
        by_id = {entry["id"]: entry for entry in found["entries"]}
        [match] = by_id["one"]["matches"]
        self.assertEqual((match["name"], match["state"], match["differences"], match["basis"]), (one.name, "draft", [], "invoice_number"))
        self.assertEqual([(row["name"], row["differences"]) for row in by_id["several"]["matches"]],
                         [(first.name, ["due_date"]), (second.name, ["invoice_number", "due_date"])])  # fmt: skip
        self.assertEqual(by_id["none"]["matches"], [])
        self.assertEqual((by_id["foreign"]["obstacle"], by_id["foreign"]["matches"][0]["differences"]), ("vendor", ["vendor"]))
        # Cancelled and deleted invoices are no matches any more.
        one.submit().cancel()
        frappe.delete_doc(INVOICE, second.name)
        by_id = {entry["id"]: entry for entry in self.state()["entries"]}
        self.assertEqual((by_id["one"]["matches"], len(by_id["several"]["matches"]), by_id["one"]["hidden"]), ([], 1, 0))

    def test_a_link_and_a_lost_reply(self):
        invoice = self.stored()
        self.share(self.entry("doc", invoice), self.entry("other", invoice))
        before = frappe.db.get_value(INVOICE, invoice.name, "modified")
        entry = self.state()["entries"][0]
        self.assertEqual(self.link(entry), (200, {"changed": False}))
        # Nobody can ask for a second link meanwhile.
        self.assertIn("already linking", self.link(entry)[1])
        self.assertIn("already linking", self.link(self.state()["entries"][1])[1])
        self.assertEqual(self.state()["entries"][0]["asked"]["state"], "waiting")
        [request] = self.requests()
        self.assertEqual((request["kind"], request["input"]), ("link_invoice", {
            "document": "doc", "version": "v1", "record": invoice.billcraft_id, "revision": entry["matches"][0]["revision"],
            "person": frappe.utils.get_fullname(PERSON)}))  # fmt: skip
        # BillCraft linked it, but its reply got lost. After a reset, it gets the same request again.
        self.position = self.poll(None, accepts=KINDS)["position"]
        [again] = self.requests()
        self.assertEqual(again, request)
        self.answer(again, "known", document="doc")
        self.answer(again, "refused", "invoice_linked")
        found = self.state()
        self.assertEqual(([entry["id"] for entry in found["entries"]], found["count"]), (["other"], 1))
        self.assertTrue(found["entries"][0]["matches"][0]["linked"])
        [done] = found["links"]
        self.assertEqual((done["state"], done["name"], done["title"]), ("linked", invoice.name, invoice.bill_no))
        self.assertNotIn(invoice.name, [row["name"] for row in found["missing"]["invoices"]])
        # The invoice in ERPNext stays as it was.
        self.assertEqual(frappe.db.get_value(INVOICE, invoice.name, "modified"), before)
        self.assertEqual(self.requests(), [])

    def test_nothing_is_linked_after_a_change(self):
        invoice = self.stored()
        self.share(self.entry("doc", invoice))
        entry = self.state()["entries"][0]
        invoice.bill_no = new("R")
        invoice.save()
        self.assertEqual(self.link(entry), (200, {"changed": True}))
        fresh = self.state()["entries"][0]
        self.assertEqual((fresh["matches"][0]["invoice_number"], fresh["matches"][0]["differences"]), (invoice.bill_no, ["invoice_number"]))
        # BillCraft sent another version of its invoice.
        self.share(self.entry("doc", invoice, version="v2"))
        self.assertEqual(self.link(fresh), (200, {"changed": True}))
        self.assertFalse(frappe.db.count(links.LINK))
        # A match that already belongs to another invoice.
        self.share(self.entry("doc", invoice, matches=[{"record": invoice.billcraft_id, "basis": "document", "linked": True}]))
        self.assertEqual(self.link(self.state()["entries"][0]), (200, {"changed": True}))
        frappe.delete_doc(INVOICE, invoice.name)
        self.assertEqual(self.link(fresh), (200, {"changed": True}))

    def test_a_refusal_is_explained_and_the_list_is_renewed(self):
        invoice = self.stored()
        self.share(self.entry("doc", invoice), skip=50, count=60)
        self.assertEqual(self.state()["next"], 51)
        self.link(self.state()["entries"][0])
        [request] = self.requests()
        self.answer(request, "refused", "record_linked")
        found = self.state()
        self.assertEqual((found["links"][0]["state"], found["links"][0]["reason"], found["waiting"]), ("failed", "record_linked", True))
        [search] = self.requests()
        self.assertEqual((search["kind"], search["input"]["skip"]), ("find_unlinked", 50))
        self.answer(search, "refused", "unavailable")
        found = self.state()
        self.assertEqual((found["problem"], found["waiting"], found["due"], len(found["entries"])), ("unavailable", False, False, 1))
        self.assertEqual(self.link(found["entries"][0]), (200, {"changed": False}))

    def test_people_need_the_rights(self):
        invoice = self.stored()
        self.share(self.entry("doc", invoice))
        entry = self.state()["entries"][0]
        _, auditor = self.user("Auditor")
        self.assertFalse(self.state(authorization=auditor)["allowed"])
        self.assertEqual(self.link(entry, authorization=auditor)[0], 403)
        _, stranger = self.user("Stock User")
        for method, data in (("state", None), ("search", {"skip": 0})):
            self.assertEqual(self.call(method, data, authorization=stranger)[0], 403)
            self.assertEqual(self.call(method, data, company=SETTINGS["other_company"])[0], 403)
        email, limited = self.user("Accounts User")
        add_user_permission("Supplier", self.supplier, email)
        self.assertEqual(self.state(authorization=limited), {"state": "limited"})
        self.assertEqual(self.call("search", {"skip": 0}, authorization=limited)[0], 403)
        self.assertEqual(self.link(entry, authorization=limited)[0], 403)
        self.assertFalse(frappe.db.count(links.LINK))

    def test_a_link_does_not_wait_for_ever(self):
        def ask(**options):
            invoice = self.stored()
            self.share(self.entry("doc", invoice))
            self.assertEqual(self.link(self.state()["entries"][0], **options), (200, {"changed": False}))
            return invoice

        def failed():
            self.assertEqual(self.requests(), [])
            row = frappe.get_last_doc(links.LINK, {"status": "Failed"}, order_by="changed_at desc")
            self.assertFalse(frappe.db.exists(live.CHANGE, {"kind": "link_invoice"}))
            return row.reason

        ask()
        self.poll(self.position, accepts=["upload", "find_unlinked"])
        self.assertEqual(failed(), "not_allowed")
        # The person has lost the right, or is no longer there.
        email, authorization = self.user("Accounts User")
        ask(authorization=authorization)
        frappe.get_doc("User", email).remove_roles("Accounts User")
        self.commit()
        self.assertEqual(failed(), "no_right")
        email, authorization = self.user("Accounts User")
        ask(authorization=authorization)
        frappe.db.set_value("User", email, "enabled", 0)
        frappe.clear_document_cache("User", email)
        self.commit()
        self.assertEqual(failed(), "no_right")
        # The history does not keep anybody from being deleted.
        frappe.delete_doc("User", email)
        # BillCraft stays away.
        ask()
        frappe.db.set_value(live.CONNECTION, {"company": SETTINGS["company"]}, "seen", 1)
        self.commit()
        live.tidy()
        self.assertEqual(frappe.get_all(links.LINK, {"status": "Waiting"}), [])

    def test_an_invoice_that_the_person_cannot_see_is_only_counted(self):
        invoice = self.stored()
        self.commit()
        with unittest.mock.patch.object(type(invoice), "has_permission", return_value=False):
            records, hidden = links.read(SETTINGS["company"], [invoice.billcraft_id])
        self.assertEqual((records, hidden), ({}, {invoice.billcraft_id}))

    def test_billcraft_decides_whether_links_are_possible(self):
        invoice = self.stored()
        self.share(self.entry("doc", invoice))
        entry = self.state()["entries"][0]
        self.poll(self.position, accepts=["upload"])
        self.assertEqual(self.state(), {"state": "off"})
        self.assertFalse(frappe.db.get_value(live.CONNECTION, {"company": SETTINGS["company"]}, "unlinked"))
        self.assertIn("does not allow links", self.link(entry)[1])
        self.assertIn("does not allow links", self.call("search", {"skip": 0})[1])
        # A list that this page would misunderstand.
        self.poll(self.position, accepts=KINDS)
        self.share(version=2)
        self.assertEqual((self.state()["problem"], self.state()["checked"]), ("unsupported", None))
        RoutingTests.reset(self)
        self.assertEqual(self.state(), {"state": "hidden"})

    def test_invoices_without_a_document(self):
        linked, plain, credit = self.stored(), self.stored(), self.stored(is_return=1)
        opening = self.stored(is_opening="Yes", bill_no=new("R"))
        known = self.stored(billcraft_document=new("doc"))
        self.share(linked=[linked.billcraft_id])
        found = self.state()["missing"]
        names = {row["name"]: row for row in found["invoices"]}
        self.assertLessEqual({plain.name, credit.name}, names.keys())
        self.assertFalse({linked.name, opening.name, known.name} & names.keys())
        self.assertEqual(names[credit.name]["total"]["amount"], "10.0")

    def test_one_search_at_a_time(self):
        for skip in (0, 50, 50, 100):
            self.assertEqual(self.call("search", {"skip": skip})[0], 200)
        [request] = self.requests()
        self.assertEqual(request["input"]["skip"], 100)
        self.assertTrue(self.state()["waiting"])


if __name__ == "__main__":
    SETTINGS.update(json.loads(sys.argv.pop(1)))
    admin.connect()
    names = sys.argv[1:] or ["LinkTests"]
    # The imported classes have their own scripts.
    suite = unittest.defaultTestLoader.loadTestsFromNames(names, sys.modules["__main__"])
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
