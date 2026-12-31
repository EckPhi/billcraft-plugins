"""Bank bookings on the BillCraft page, as the browser asks for them."""
from unittest.mock import patch

from odoo import fields
from odoo.tests import HttpCase, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from ..bank import STATEMENT
# Not the classes themselves, because Odoo would run their tests again.
from . import test_connector, test_page

DATE = "2026-12-11"


@tagged("post_install", "-at_install")
class TestMatching(AccountTestInvoicingCommon, HttpCase):
    for _name in ("_user", "_key", "_tax", "new"):
        locals()[_name] = test_connector.TestConnector.__dict__[_name]
    for _name in ("money", "draft", "send", "create_bill", "read", "posted_bill", "payable", "bank_journal", "bank", "shares", "settled"):
        locals()[_name] = getattr(test_connector.TestConnector, _name)
    page = test_page.TestPage.call
    del _name

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Shorter invoice numbers are not looked for.
        cls.count = 1000
        cls.company = cls.env.company
        cls.usd = cls.company.currency_id
        cls.other_company = cls.setup_other_company()["company"]
        cls.key = cls._key(cls._user("billcraft", "billcraft_connector.group_connector"))
        cls.person = cls._user("person", "base.group_user", "account.group_account_user")
        cls.vendor = cls.env["res.partner"].create({"name": "Müller & Co", "is_company": True})
        cls.tax = cls._tax(20)
        cls.journal = cls.bank_journal(cls)

    def call(self, method, name, **options):
        self.authenticate(None, None)
        return test_connector.TestConnector.call(self, method, name, **options)

    def ask(self, method, login="person", **params):
        return self.page(method, login, company_id=self.company.id, **params)

    def book(self, amount, text="Transfer", journal=None, **values):
        return self.env[STATEMENT].create({
            "date": DATE, "journal_id": (journal or self.journal).id, "amount": -amount, "payment_ref": text, **values})

    def shown(self, booking, **options):
        found = self.ask("bank", limit=500, **options)
        self.assertIsInstance(found, dict, found)
        return next((row for row in found["bookings"] if row["id"] == str(booking.id)), None)

    def prepare(self, booking, *bills, **options):
        return self.ask("bank/prepare", booking=str(booking.id), invoices=[str(bill.id) for bill in bills], **options)

    def match(self, booking, *bills, plan=None, **options):
        if not plan:
            plan = self.prepare(booking, *bills)
            self.assertIsInstance(plan, dict, plan)
        return self.ask("bank/match", booking=str(booking.id), invoices=[str(bill.id) for bill in bills], token=plan["token"], **options)

    def undo(self, booking, **options):
        return self.ask("bank/undo", match=str(booking.id), **options)

    def test_a_payment_that_waits_for_its_booking(self):
        """Somebody paid another bill of the same amount in Odoo before the bank booking arrived."""
        paid, bill = self.posted_bill("100.00"), self.posted_bill("100.00")
        method = self.journal.outbound_payment_method_line_ids[:1]
        method.payment_account_id = self.env["account.account"].create({
            "name": "Outstanding", "code": "199999", "account_type": "asset_current", "reconcile": True})
        payment = self.env["account.payment.register"].with_context(active_model="account.move", active_ids=paid.ids).create({
            "journal_id": self.journal.id, "payment_method_line_id": method.id, "payment_date": DATE})._create_payments()
        self.assertTrue(payment.move_id)
        booking = self.book(100, partner_name=self.vendor.name)
        found = self.shown(booking)
        self.assertEqual((found["payments"], found["chosen"]), ([payment.name], []))
        self.assertEqual([row["id"] for row in found["candidates"]], [str(bill.id)])
        payment.action_draft()
        payment.action_cancel()
        self.assertEqual(self.shown(booking)["payments"], [])

    def test_a_reviewed_booking_needs_more_rights(self):
        self.company.set_to_review_documents = True
        self._user("basic", "base.group_user", "account.group_account_basic")
        bill = self.posted_bill("100.00")
        booking = self.book(100, bill.ref)
        booking.move_id.review_state = "supervised"
        self.assertIn("supervised", self.match(booking, bill, login="basic"))
        self.assertFalse(booking.is_reconciled)

    def test_an_exact_match_and_its_undoing_reach_billcraft(self):
        bill = self.posted_bill("120.10")
        booking = self.book(120.10, f"SEPA {bill.ref} thank you", partner_name="Mueller")
        found = self.shown(booking)
        self.assertEqual(found["chosen"], [str(bill.id)])
        self.assertEqual(found["candidates"][0]["reasons"], ["number", "vendor", "amount"])
        self.assertEqual((found["title"], found["date"], found["amount"]), ("Mueller", DATE, {"amount": "120.10", "currency": "USD"}))
        plan = self.prepare(booking, bill)
        self.assertEqual((plan["paid"]["amount"], plan["rest"]["amount"], plan["date"]), ("120.10", "0.00", DATE))
        self.assertEqual(self.match(booking, bill, plan=plan), {})
        self.assertIsNone(self.shown(booking))
        self.assertTrue(booking.is_reconciled)
        self.assertEqual(booking.move_id.state, "posted")
        self.assertEqual(self.shares(self.journal), [(bill.id, DATE, "-120.10", "-120.10")])
        self.assertEqual(self.settled(bill), ("0.00", "0.00"))
        [row] = self.ask("bank", limit=50)["matched"]
        self.assertEqual((row["id"], row["invoices"], row["amount"]["amount"]), (str(booking.id), [bill.ref], "120.10"))
        # The same request again, for example after a lost reply.
        self.assertIn("already matched", self.match(booking, bill, plan=plan))

        self.assertEqual(self.undo(booking), {})
        self.assertEqual(self.shown(booking)["chosen"], [str(bill.id)])
        self.assertEqual(self.shares(self.journal), [])
        self.assertEqual(self.shares(self.journal, "retracted"), [(bill.id, DATE, "-120.10", "-120.10")])
        self.assertEqual(self.settled(bill), ("120.10", "0.00"))
        self.assertFalse(self.ask("bank", limit=50)["matched"])
        self.assertIn("no longer there", self.undo(booking))
        self.assertEqual(self.match(booking, bill), {})
        self.assertEqual(self.shares(self.journal), [(bill.id, DATE, "-120.10", "-120.10")])

    def test_a_partial_payment_and_the_rest(self):
        bill = self.posted_bill("100.00")
        first, second = self.book(40, bill.ref, partner_id=self.vendor.id), self.book(75)
        self.assertEqual(self.shown(first)["chosen"], [str(bill.id)])
        self.assertEqual(self.match(first, bill), {})
        self.assertEqual(self.settled(bill), ("60.00", "0.00"))
        # More than the bill needs. The rest stays open.
        plan = self.prepare(second, bill)
        self.assertEqual((plan["paid"]["amount"], plan["rest"]["amount"]), ("60.00", "15.00"))
        self.assertEqual(self.match(second, bill, plan=plan), {})
        self.assertEqual(self.settled(bill), ("0.00", "0.00"))
        self.assertEqual(self.shown(second)["open"]["amount"], "15.00")
        self.assertEqual(self.shares(self.journal), [(bill.id, DATE, "-40.00", "-40.00"), (bill.id, DATE, "-60.00", "-60.00")])
        other = self.posted_bill("15.00")
        self.assertEqual(self.match(second, other), {})
        self.assertIsNone(self.shown(second))
        self.assertEqual(len(self.shares(self.journal)), 3)
        # Odoo undoes the whole booking.
        self.assertEqual(self.undo(second), {})
        self.assertEqual((self.settled(bill)[0], self.settled(other)[0]), ("60.00", "15.00"))
        self.assertEqual(self.shown(second)["open"]["amount"], "75.00")

    def test_one_payment_for_several_bills(self):
        first, second = self.posted_bill("30.00"), self.posted_bill("12.50")
        booking = self.book(42.5, f"{first.ref}, {second.ref}", partner_name="Müller & Co")
        self.assertEqual(set(self.shown(booking)["chosen"]), {str(first.id), str(second.id)})
        self.assertEqual(self.match(booking, first, second), {})
        self.assertEqual(self.shares(self.journal), [(first.id, DATE, "-30.00", "-30.00"), (second.id, DATE, "-12.50", "-12.50")])
        self.assertIn("too small", self.prepare(self.book(5), self.posted_bill("5.00"), self.posted_bill("6.00")))
        mine = self.posted_bill("5.00")
        vendor = self.vendor
        type(self).vendor = self.env["res.partner"].create({"name": "Another", "is_company": True})
        self.addCleanup(setattr, type(self), "vendor", vendor)
        self.assertIn("same vendor", self.prepare(self.book(20), mine, self.posted_bill("5.00")))

    def test_two_bills_with_the_same_amount(self):
        bills = self.posted_bill("77.00") | self.posted_bill("77.00")
        found = self.shown(self.book(77, partner_name="MÜLLER"))
        self.assertEqual({int(row["id"]) for row in found["candidates"]}, set(bills.ids))
        self.assertEqual(found["chosen"], [])

    def test_the_iban_of_the_vendor_is_a_reason(self):
        bill = self.posted_bill("61.30")
        self.env["res.partner.bank"].create({"partner_id": self.vendor.id, "account_number": "AT61 1904 3002 3457 3201"})
        found = self.shown(self.book(61.3, "x", account_number="AT611904300234573201"))
        self.assertEqual((found["candidates"][0]["reasons"], found["chosen"]), (["iban", "amount"], [str(bill.id)]))

    def test_a_foreign_currency(self):
        euro = self.env.ref("base.EUR")
        euro.active = True
        for name, rate in (("2026-01-01", 0.8), ("2026-12-10", 0.9)):
            self.env["res.currency.rate"].create({
                "name": name, "rate": rate, "currency_id": euro.id, "company_id": self.company.id})
        bill = self.posted_bill("200.00", "EUR")
        dollars = self.book(250, bill.ref)
        [row] = [row for row in self.shown(dollars)["candidates"] if row["id"] == str(bill.id)]
        self.assertFalse(row["payable"])
        self.assertIn("different currencies", self.prepare(dollars, bill))
        journal = self.bank_journal()
        journal.currency_id = euro
        # The first payment leaves cents for the second, so the rounding of both has to fit.
        first, second = self.book(33.33, bill.ref, journal), self.book(200, bill.ref, journal)
        self.assertEqual(self.match(first, bill), {})
        self.assertEqual(self.match(second, bill), {})
        self.assertEqual(self.settled(bill), ("0.00", "0.00"))
        self.assertEqual(self.shares(journal), [(bill.id, DATE, "-166.67", "-166.67"), (bill.id, DATE, "-33.33", "-33.33")])
        self.assertEqual(self.shown(second)["open"], {"amount": "33.33", "currency": "EUR"})
        self.assertEqual(self.undo(second), {})
        self.assertEqual(self.settled(bill), ("166.67", "0.00"))

    def test_a_booking_in_dollars_with_the_original_amount_in_euros(self):
        euro = self.env.ref("base.EUR")
        euro.active = True
        self.env["res.currency.rate"].create({"name": "2026-01-01", "rate": 0.8, "currency_id": euro.id, "company_id": self.company.id})
        bill = self.posted_bill("80.00", "EUR")
        booking = self.book(98, bill.ref, foreign_currency_id=euro.id, amount_currency=-80)
        self.assertEqual(self.shown(booking)["open"], {"amount": "80.00", "currency": "EUR"})
        self.assertEqual(self.match(booking, bill), {})
        self.assertEqual(self.settled(bill), ("0.00", "0.00"))
        self.assertEqual(self.shares(self.journal), [(bill.id, DATE, "-98.00", "-80.00")])

    def test_a_payment_without_a_bill(self):
        self.assertEqual(self.shown(self.book(9876.54, "Salary"))["candidates"], [])
        self.assertIsNone(self.shown(self.book(-5)))

    def test_a_closed_period_keeps_everything_open(self):
        bill, booking = self.posted_bill("10.00"), self.book(10)
        plan = self.prepare(booking, bill)
        # Odoo does not close a period with open bookings, but one can arrive later.
        with patch.object(self.env.registry["res.company"], "_validate_locks", lambda *_args: None):
            self.company.sudo().hard_lock_date = fields.Date.to_date("2026-12-31")
        self.assertIsInstance(self.match(booking, bill, plan=plan), str)
        self.assertEqual(self.settled(bill)[0], "10.00")

    def test_a_changed_bill_has_to_be_checked_again(self):
        bill, booking = self.posted_bill("50.00"), self.book(30)
        plan = self.prepare(booking, bill)
        self.assertEqual(self.match(self.book(10), bill), {})
        self.assertIn("has changed", self.match(booking, bill, plan=plan))
        self.assertEqual(self.settled(bill)[0], "40.00")

    def test_only_with_the_rights_of_the_person(self):
        bill, booking = self.posted_bill("10.00"), self.book(10)
        plan = self.prepare(booking, bill)
        self._user("clerk", "base.group_user", "account.group_account_invoice")
        self._user("reader", "base.group_user", "account.group_account_readonly")
        for login in ("clerk", "reader"):
            self.assertFalse(self.ask("bank", login, limit=50)["allowed"])
            self.assertIn("accounting rights", self.match(booking, bill, plan=plan, login=login))
        self.assertIsInstance(self.ask("bank", "billcraft", limit=50), str)
        self.assertIsInstance(self.match(booking, bill, plan=plan, login="billcraft"), str)
        self.assertEqual(self.page("bank", company_id=self.other_company.id, limit=50), "You cannot use this company.")
        self.assertEqual(self.settled(bill)[0], "10.00")
        self.assertEqual(self.match(booking, bill), {})
        self.assertIn("accounting rights", self.undo(booking, login="clerk"))
        self.assertEqual(self.settled(bill)[0], "0.00")

    def test_the_screen_of_another_module_opens_at_the_booking(self):
        booking = self.book(10)
        self.assertFalse(self.ask("bank", limit=50)["screen"])

        def om_action_reconcile(line):
            return {"type": "ir.actions.client", "tag": "om_bank_reconciliation", "params": {"st_line_id": line.id}}
        with patch.object(self.env.registry[STATEMENT], "om_action_reconcile", om_action_reconcile, create=True):
            self.assertTrue(self.ask("bank", limit=50)["screen"])
            self.assertEqual(self.ask("bank/screen", booking=str(booking.id))["params"], {"st_line_id": booking.id})
