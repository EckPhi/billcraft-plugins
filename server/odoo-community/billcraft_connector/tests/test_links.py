"""Links between existing bills on the BillCraft page, as the browser and BillCraft ask for them."""
from unittest.mock import patch

from odoo import Command
from odoo.tests import HttpCase, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

# Not the classes themselves, because Odoo would run their tests again.
from . import test_live, test_page

KINDS = ["find_unlinked", "link_invoice"]


@tagged("post_install", "-at_install")
class TestLinks(AccountTestInvoicingCommon, HttpCase):
    for _name in ("_user", "_key", "new"):
        locals()[_name] = test_live.TestLive.__dict__[_name]
    poll, connection = test_live.TestLive.poll, test_live.TestLive.__dict__["connection"]
    post, page = test_page.TestPage.post, test_page.TestPage.call
    del _name

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.count = 0
        cls.company = cls.env.company
        cls.other_company = cls.setup_other_company()["company"]
        cls.key = cls._key(cls._user("billcraft", "billcraft_connector.group_connector"))
        cls.person = cls._user("person", "base.group_user", "account.group_account_invoice")
        cls.vendor = cls.env["res.partner"].create({"name": "Vendor", "is_company": True})

    def setUp(self):
        super().setUp()
        self.startPatcher(patch.object(self.env.cr, "rollback", self.env.cr.flush))
        self.position = self.poll(None, accepts=KINDS)["position"]

    def call(self, method, login="person", company=None, **params):
        return self.page(method, login, company_id=(company or self.company).id, **params)

    def state(self, **options):
        found = self.call("links", **options)
        self.assertIsInstance(found, dict, found)
        return found

    def requests(self):
        found = self.poll(self.position, accepts=KINDS)
        self.position = found["position"]
        return found["requests"]

    def answer(self, request, outcome="done", reason=None, **more):
        self.post("results", {"company": str(self.company.id), "results": [
            {"request": request["id"], "outcome": outcome, "document": None, "reason": reason, **more}]})

    def bill(self, vendor=None, **values):
        return self.env["account.move"].create({
            "move_type": "in_invoice", "partner_id": (vendor or self.vendor).id, "ref": self.new("R"), "invoice_date": "2026-12-01",
            "invoice_payment_term_id": False, "invoice_date_due": "2026-12-31",
            "invoice_line_ids": [Command.create({"name": "Test", "price_unit": 10, "tax_ids": []})], **values})

    def entry(self, document, *bills, **changes):
        """What BillCraft sends about its invoice, with the values of the first of these."""
        return {
            "id": document, "version": "v1", "vendor": "Vendor", "vendor_record": str(self.vendor.id), "kind": "invoice",
            "invoice_number": bills[0].ref if bills else "none", "invoice_date": "2026-12-01", "due_date": "2026-12-31",
            "total": {"amount": "10", "currency": self.company.currency_id.name, "scale": 0}, "url": None, "obstacle": None,
            "matches": [{"record": str(bill.id), "basis": "invoice_number", "linked": False} for bill in bills], **changes}

    def share(self, *entries, linked=(), **changes):
        """BillCraft answers the request for its invoices."""
        self.assertEqual(self.call("links/search", skip=changes.get("skip", 0)), {})
        [request] = self.requests()
        self.answer(request, data={
            "version": 1, "count": len(entries), "skip": 0, "linked": list(linked), "entries": list(entries), **changes})
        return request

    def link(self, entry, **options):
        """What the person confirms after the comparison."""
        match = entry["matches"][0]
        return self.call("links/link", document=entry["id"], version=entry["version"], record=match["record"],
                         revision=match["revision"], **options)

    @property
    def rows(self):
        return self.env["billcraft.link"].sudo().search([])

    def test_matches_are_listed_with_every_difference(self):
        one, first, second = self.bill(), self.bill(), self.bill()
        foreign = self.bill(self.env["res.partner"].create({"name": "Another"}), ref=one.ref)
        request = self.share(
            self.entry("one", one), self.entry("several", first, second, due_date=None), self.entry("none"),
            self.entry("foreign", foreign, obstacle="vendor", vendor_record=None))
        self.assertEqual(request["input"]["skip"], 0)
        self.assertLessEqual({str(id) for id in (one | first | second | foreign).ids}, set(request["input"]["records"]))
        found = self.state()
        self.assertEqual((found["state"], found["allowed"], found["count"], found["waiting"], found["next"]), ("on", True, 4, False, None))
        by_id = {entry["id"]: entry for entry in found["entries"]}
        [match] = by_id["one"]["matches"]
        self.assertEqual((match["record"], match["state"], match["differences"], match["vendor"]), (str(one.id), "draft", [], "Vendor"))
        self.assertEqual([(row["record"], row["differences"]) for row in by_id["several"]["matches"]],
                         [(str(first.id), ["due_date"]), (str(second.id), ["invoice_number", "due_date"])])
        self.assertEqual(by_id["none"]["matches"], [])
        self.assertEqual((by_id["foreign"]["obstacle"], by_id["foreign"]["matches"][0]["differences"]), ("vendor", ["vendor"]))
        # Cancelled and deleted bills are no matches any more.
        one.button_cancel()
        second.unlink()
        by_id = {entry["id"]: entry for entry in self.state()["entries"]}
        self.assertEqual((by_id["one"]["matches"], len(by_id["several"]["matches"]), by_id["one"]["hidden"]), ([], 1, 0))

    def test_a_link_and_a_lost_reply(self):
        bill = self.bill()
        bill.action_post()
        self.share(self.entry("doc", bill), self.entry("other", bill))
        before = bill._billcraft_content()
        entry = self.state()["entries"][0]
        self.assertEqual(self.link(entry), {"changed": False})
        # Nobody can ask for a second link meanwhile.
        self.assertIn("already linking", self.link(entry))
        self.assertIn("already linking", self.link(self.state()["entries"][1]))
        self.assertEqual(self.state()["entries"][0]["asked"]["state"], "waiting")
        [request] = self.requests()
        self.assertEqual((request["kind"], request["input"]), ("link_invoice", {
            "document": "doc", "version": "v1", "record": str(bill.id), "revision": before["revision"], "person": "person"}))
        # BillCraft linked it, but its reply got lost. After a reset, it gets the same request again.
        self.position = self.poll(None, accepts=KINDS)["position"]
        [again] = self.requests()
        self.assertEqual(again, request)
        self.answer(again, "known")
        self.answer(again, "refused", "invoice_linked")
        found = self.state()
        self.assertEqual(([entry["id"] for entry in found["entries"]], found["count"]), (["other"], 1))
        self.assertTrue(found["entries"][0]["matches"][0]["linked"])
        [done] = found["links"]
        self.assertEqual((done["state"], done["name"], done["title"], done["person"]), ("linked", bill.name, bill.ref, "person"))
        self.assertNotIn(str(bill.id), [row["record"] for row in found["missing"]["invoices"]])
        # The bill in Odoo stays as it was.
        self.assertEqual(bill._billcraft_content(), before)
        self.assertEqual(self.requests(), [])

    def test_nothing_is_linked_after_a_change(self):
        bill = self.bill()
        self.share(self.entry("doc", bill))
        entry = self.state()["entries"][0]
        bill.ref = self.new("R")
        self.assertEqual(self.link(entry), {"changed": True})
        fresh = self.state()["entries"][0]
        self.assertEqual((fresh["matches"][0]["invoice_number"], fresh["matches"][0]["differences"]), (bill.ref, ["invoice_number"]))
        # BillCraft sent another version of its invoice.
        self.share(self.entry("doc", bill, version="v2"))
        self.assertEqual(self.link(fresh), {"changed": True})
        self.assertFalse(self.rows)
        # A match that already belongs to another invoice.
        self.share(self.entry("doc", bill, matches=[{"record": str(bill.id), "basis": "document", "linked": True}]))
        self.assertEqual(self.link(self.state()["entries"][0]), {"changed": True})
        bill.unlink()
        self.assertEqual(self.link(fresh), {"changed": True})

    def test_a_refusal_is_explained_and_the_list_is_renewed(self):
        self.share(self.entry("doc", self.bill()), skip=50, count=60)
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
        self.assertEqual(self.link(found["entries"][0]), {"changed": False})

    def test_people_need_the_rights(self):
        bill = self.bill()
        self.share(self.entry("doc", bill))
        entry = self.state()["entries"][0]
        self._user("reader", "base.group_user", "account.group_account_readonly")
        self._user("stranger", "base.group_user")
        self.assertFalse(self.state(login="reader")["allowed"])
        self.assertIn("not allowed", self.link(entry, login="reader"))
        for method, params in (("links", {}), ("links/search", {"skip": 0})):
            self.assertIsInstance(self.call(method, login="stranger", **params), str)
            self.assertIsInstance(self.call(method, company=self.other_company, **params), str)
        self.assertIsInstance(self.link(entry, login="stranger"), str)
        self.assertFalse(self.rows)

    def test_a_link_does_not_wait_for_ever(self):
        def ask(login="person"):
            self.share(self.entry("doc", self.bill()))
            self.assertEqual(self.link(self.state()["entries"][0], login=login), {"changed": False})

        def failed():
            self.assertEqual(self.requests(), [])
            self.assertFalse(self.env["billcraft.change"].sudo().search([("kind", "=", "link_invoice")]))
            return self.rows[0].reason

        ask()
        self.poll(self.position, accepts=["upload", "find_unlinked"])
        self.assertEqual(failed(), "not_allowed")
        # The person has lost the right, or is no longer there.
        first = self._user("first", "base.group_user", "account.group_account_invoice")
        ask("first")
        first.group_ids = [Command.set([self.env.ref("base.group_user").id])]
        self.assertEqual(failed(), "no_right")
        second = self._user("second", "base.group_user", "account.group_account_invoice")
        ask("second")
        second.active = False
        self.assertEqual(failed(), "no_right")
        # BillCraft stays away.
        ask()
        self.connection.seen = 1
        with patch.object(self.env.cr, "commit", self.env.cr.flush):
            self.env["billcraft.connection"]._billcraft_tidy()
        self.assertEqual(self.rows[0].reason, "unavailable")
        self.assertFalse(self.rows.filtered(lambda row: row.state == "waiting"))

    def test_a_bill_that_the_person_cannot_see_is_only_counted(self):
        bill, secret = self.bill(), self.bill()
        self.share(self.entry("doc", bill, secret))
        entry = self.state()["entries"][0]
        self.env["ir.access"].create({
            "name": "Not this one", "model_id": self.env.ref("account.model_account_move").id, "operation": "crud",
            "domain": f"[('id', '!=', {secret.id})]"})
        found = self.state()
        [shown] = found["entries"]
        self.assertEqual(([match["record"] for match in shown["matches"]], shown["hidden"]), ([str(bill.id)], 1))
        self.assertNotIn(secret.sudo().ref, str(found))
        entry["matches"].reverse()
        self.assertIsInstance(self.link(entry), str)
        self.assertFalse(self.rows)

    def test_billcraft_decides_whether_links_are_possible(self):
        self.share(self.entry("doc", self.bill()))
        entry = self.state()["entries"][0]
        self.poll(self.position, accepts=["upload"])
        self.assertEqual(self.state(), {"state": "off"})
        self.assertFalse(self.connection.unlinked)
        self.assertIn("does not allow links", self.link(entry))
        self.assertIn("does not allow links", self.call("links/search", skip=0))
        # A list that this page would misunderstand.
        self.poll(self.position, accepts=KINDS)
        self.share(version=2)
        self.assertEqual((self.state()["problem"], self.state()["checked"]), ("unsupported", None))
        self.connection.unlink()
        self.assertEqual(self.state(), {"state": "hidden"})

    def test_bills_without_a_document(self):
        linked, plain, refund = self.bill(), self.bill(), self.bill(move_type="in_refund")
        known = self.bill(billcraft_document="known")
        self.share(linked=[str(linked.id)])
        shown = {row["record"]: row for row in self.state()["missing"]["invoices"]}
        self.assertLessEqual({str(plain.id), str(refund.id)}, shown.keys())
        self.assertFalse({str(linked.id), str(known.id)} & shown.keys())
        self.assertEqual(shown[str(refund.id)]["total"]["amount"], "10.00")

    def test_one_search_at_a_time(self):
        for skip in (0, 50, 50, 100):
            self.assertEqual(self.call("links/search", skip=skip), {})
        [request] = self.requests()
        self.assertEqual(request["input"]["skip"], 100)
        self.assertTrue(self.state()["waiting"])
