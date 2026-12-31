"""Credit notes on the BillCraft page, as the browser asks for them."""
from unittest.mock import patch

from odoo import Command
from odoo.tests import HttpCase, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from ..bank import STATEMENT
# Not the classes themselves, because Odoo would run their tests again.
from . import test_connector, test_matching, test_page

DATE = "2026-12-11"


@tagged("post_install", "-at_install")
class TestCreditNotes(AccountTestInvoicingCommon, HttpCase):
    for _name in ("_user", "_key", "_tax", "new"):
        locals()[_name] = test_connector.TestConnector.__dict__[_name]
    for _name in ("money", "draft", "send", "create_bill", "read", "posted_bill", "payable", "bank_journal", "assigned", "side"):
        locals()[_name] = getattr(test_connector.TestConnector, _name)
    page = test_page.TestPage.call
    call, ask = test_matching.TestMatching.call, test_matching.TestMatching.ask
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

    def credit(self, amount, names=None, post=True, currency=None, vendor=None, **values):
        """A credit note as BillCraft creates it, with the number of a bill."""
        note = self.env["account.move"].create({
            "move_type": "in_refund", "partner_id": (vendor or self.vendor).id, "currency_id": (currency or self.usd).id,
            "invoice_date": "2026-12-05", "date": "2026-12-05", "ref": self.new("C"), "billcraft_credited_invoice": names,
            "invoice_line_ids": [Command.create({"name": "Credit", "price_unit": amount, "tax_ids": []})], **values})
        if post:
            note.action_post()
        return note

    def state(self, **options):
        found = self.ask("credits", **{"limit": 500, "recent": 100, **options})
        self.assertIsInstance(found, dict, found)
        return found

    def shown(self, note, **options):
        return next((row for row in self.state(**options)["notes"] if row["id"] == str(note.id)), None)

    def shares(self, pairs):
        return [{"id": str(bill.id), "amount": amount} for bill, amount in pairs]

    def prepare(self, note, *pairs, **options):
        return self.ask("credits/prepare", note=str(note.id), shares=self.shares(pairs), **options)

    def assign(self, note, *pairs, plan=None, **options):
        if not plan:
            plan = self.prepare(note, *pairs)
            self.assertIsInstance(plan, dict, plan)
        return self.ask("credits/assign", note=str(note.id), shares=self.shares(pairs), token=plan["token"], **options)

    def undo(self, note, bill, **options):
        return self.ask("credits/undo", assignment=f"{note.id}-{bill.id}", **options)

    def done(self, note):
        return sorted((int(row["invoice"]["id"]), row["amount"]["amount"], row["id"])
                      for row in self.state()["assigned"] if row["note"]["id"] == str(note.id))

    def left(self, *moves):
        return [move.amount_residual for move in moves]

    def test_a_named_bill_is_suggested_assigned_and_undone(self):
        bill, other = self.posted_bill("100.00"), self.posted_bill("50.00")
        note = self.credit(30, f" {bill.ref.lower()} ")
        found = self.shown(note)
        self.assertEqual((found["named"], found["chosen"], found["refunds"], found["payments"]), ("open", [str(bill.id)], [], []))
        self.assertEqual([(row["id"], row["named"], row["obstacle"]) for row in found["candidates"]],
                         [(str(bill.id), True, None), (str(other.id), False, None)])
        self.assertEqual((found["open"]["amount"], found["total"]["amount"], found["vendor"]), ("30.00", "30.00", self.vendor.name))
        # Nothing is assigned until a person confirms it.
        self.assertEqual((self.left(note, bill), self.done(note)), ([30, 100], []))
        plan = self.prepare(note, (bill, "30"))
        self.assertEqual((plan["assigned"]["amount"], plan["rest"]["amount"], plan["invoices"][0]["left"]["amount"]), ("30", "0.00", "70.00"))
        self.assertEqual(self.assign(note, (bill, "30"), plan=plan), {})
        self.assertEqual(self.left(note, bill), [0, 70])
        self.assertIsNone(self.shown(note))
        self.assertEqual(self.done(note), [(bill.id, "30.00", f"{note.id}-{bill.id}")])
        self.assertEqual(self.assigned(note), [self.side(bill, "30.00")])
        # The same request again, for example after a lost reply.
        self.assertIn("no longer open", self.assign(note, (bill, "30"), plan=plan))

        self.assertEqual(self.undo(note, bill), {})
        self.assertEqual((self.left(note, bill), self.done(note), self.assigned(note)), ([30, 100], [], []))
        self.assertIn("no longer there", self.undo(note, bill))
        self.assertEqual(self.assign(note, (bill, "30")), {})
        self.assertEqual(self.left(note, bill), [0, 70])

    def test_one_credit_note_for_several_bills_and_a_part_of_it(self):
        first, second = self.posted_bill("10.10"), self.posted_bill("50.00")
        note = self.credit(100)
        found = self.shown(note)
        self.assertEqual((found["named"], found["credited"], found["chosen"], len(found["candidates"])), (None, None, [], 2))
        plan = self.prepare(note, (first, "10.1"), (second, "20.05"))
        self.assertEqual((plan["assigned"]["amount"], plan["rest"]["amount"]), ("30.15", "69.85"))
        self.assertEqual(self.assign(note, (first, "10.1"), (second, "20.05"), plan=plan), {})
        self.assertEqual(self.left(note, first, second), [69.85, 0, 29.95])
        self.assertEqual([row[:2] for row in self.done(note)], [(first.id, "10.10"), (second.id, "20.05")])
        self.assertEqual(self.assigned(note), [self.side(first, "10.10"), self.side(second, "20.05")])
        # Another part for the same bill, and each bill can be undone alone.
        self.assertEqual(self.assign(note, (second, "1")), {})
        self.assertEqual([row[:2] for row in self.done(note)], [(first.id, "10.10"), (second.id, "21.05")])
        self.assertEqual(self.undo(note, second), {})
        self.assertEqual(self.left(note, first, second), [89.9, 0, 50])

    def test_several_credit_notes_for_one_bill(self):
        bill = self.posted_bill("100.00")
        one, two = self.credit(30, bill.ref), self.credit(80, bill.ref)
        self.assertEqual(self.assign(one, (bill, "30")), {})
        self.assertIn("smaller open amount", self.prepare(two, (bill, "80")))
        self.assertEqual(self.assign(two, (bill, "70")), {})
        self.assertEqual(self.left(bill, two), [0, 10])
        self.assertEqual((self.shown(two)["named"], self.shown(two)["chosen"]), ("paid", []))

    def test_numbers_that_do_not_name_one_bill(self):
        self.assertEqual(self.shown(self.credit(5, "R-UNKNOWN"))["named"], "unknown")
        first, second = self.posted_bill("40.00"), self.posted_bill("41.00")
        note = self.credit(5, first.ref)
        # Another vendor has the same number.
        stranger = self.posted_bill("40.00")
        stranger.button_draft()
        stranger.write({"partner_id": self.env["res.partner"].create({"name": "Another", "is_company": True}).id, "ref": first.ref})
        stranger.action_post()
        self.assertEqual((self.shown(note)["named"], self.shown(note)["chosen"]), ("open", [str(first.id)]))
        self.assertIn("another vendor", self.prepare(note, (stranger, "5")))
        second.ref = first.ref.upper()
        found = self.shown(note)
        self.assertEqual((found["named"], found["chosen"]), ("several", []))
        self.assertEqual({row["id"] for row in found["candidates"] if row["named"]}, {str(first.id), str(second.id)})
        # A paid one also counts, because the credit note can belong to it.
        self.assertEqual(self.assign(self.credit(41), (second, "41")), {})
        self.assertEqual(self.shown(note)["named"], "several")

    def test_installments(self):
        term = self.env["account.payment.term"].create({"name": "Two", "line_ids": [
            Command.create({"value": "percent", "value_amount": 50, "nb_days": days}) for days in (10, 40)]})
        bill = self.posted_bill("100.00")
        bill.button_draft()
        bill.write({"invoice_payment_term_id": term.id, "invoice_date_due": False})
        bill.action_post()
        self.assertEqual(len(self.payable(bill)), 2)
        note = self.credit(80, bill.ref, invoice_payment_term_id=term.id)
        self.assertEqual(self.assign(note, (bill, "70")), {})
        self.assertEqual(self.left(bill, note), [30, 10])
        self.assertEqual(self.payable(bill).sorted("date_maturity").mapped("amount_residual"), [0, -30])
        self.assertEqual(self.done(note), [(bill.id, "70.00", f"{note.id}-{bill.id}")])
        self.assertEqual(self.undo(note, bill), {})
        self.assertEqual(self.left(bill, note), [100, 80])

    def test_a_draft_only_says_what_posting_does(self):
        bill = self.posted_bill("100.00")
        draft = self.credit(30, bill.ref, post=False, billcraft_document=self.new("doc"))
        [found] = [row for row in self.state()["drafts"] if row["id"] == str(draft.id)]
        self.assertEqual((found["at_once"], found["open"]["amount"], found["credited"]), (None, "30.00", bill.ref))
        self.assertIn("no longer open", self.prepare(draft, (bill, "30")))
        draft.reversed_entry_id = bill
        [found] = [row for row in self.state()["drafts"] if row["id"] == str(draft.id)]
        self.assertEqual(found["at_once"], bill.ref)
        draft.action_post()
        self.assertEqual((self.left(draft, bill), len(self.done(draft))), ([0, 70], 1))
        # Odoo's own assignment can be undone here, too. The link still names the bill.
        self.assertEqual(self.undo(draft, bill), {})
        self.assertEqual((self.left(draft, bill), self.shown(draft)["chosen"]), ([30, 100], [str(bill.id)]))

    def test_amounts_and_records_that_are_refused(self):
        bill, note = self.posted_bill("100.00"), self.credit(30)
        for value in ("0", "-5", "1.001", "x", "", "1e1", "NaN", 5, None):
            self.assertIn("enter an amount", self.prepare(note, (bill, value)), value)
        self.assertIn("Choose bills", self.prepare(note))
        self.assertIn("Choose bills", self.prepare(note, (bill, "10"), (bill, "10")))
        self.assertIn("larger than the open amount", self.prepare(note, (bill, "30.01")))
        self.assertIn("no longer there", self.prepare(bill, (bill, "30")))
        self.assertIn("no longer there", self.prepare(note, (note, "30")))

    def test_a_foreign_currency_with_another_rate(self):
        euro = self.env.ref("base.EUR")
        euro.active = True
        for day, rate in (("2026-01-01", 0.8), ("2026-12-04", 0.9)):
            self.env["res.currency.rate"].create({"name": day, "rate": rate, "currency_id": euro.id, "company_id": self.company.id})
        bill, note = self.posted_bill("200.00", "EUR"), None
        note = self.credit(50, bill.ref, currency=euro)
        self.assertEqual((self.shown(note)["open"], self.shown(note)["chosen"]), ({"amount": "50.00", "currency": "EUR"}, [str(bill.id)]))
        self.assertEqual(self.assign(note, (bill, "20.01")), {})
        self.assertEqual(self.left(note, bill), [29.99, 179.99])
        self.assertEqual(self.done(note)[0][1], "20.01")
        # What is still open in dollars has the rate of each record, so the exchange difference is booked for this part only.
        for move, rate, sign in ((note, 0.9, 1), (bill, 0.8, -1)):
            self.assertAlmostEqual(self.payable(move).amount_residual, sign * move.amount_residual / rate, delta=0.02)
        self.assertEqual(self.assign(note, (bill, "29.99")), {})
        self.assertEqual(self.left(note, bill), [0, 150])
        self.assertTrue(self.payable(note).reconciled)
        self.assertAlmostEqual(self.payable(bill).amount_residual, -150 / 0.8, delta=0.02)
        self.assertEqual(self.undo(note, bill), {})
        self.assertEqual(self.left(note, bill), [50, 200])
        dollars = self.posted_bill("100.00")
        [row] = [row for row in self.shown(note)["candidates"] if row["id"] == str(dollars.id)]
        self.assertEqual(row["obstacle"], "currency")
        self.assertIn("another currency", self.prepare(note, (dollars, "10")))

    def test_a_refund_and_a_waiting_payment_are_pointed_to(self):
        bill = self.posted_bill("100.00")
        note = self.credit(30, bill.ref)
        booking = self.env[STATEMENT].create({
            "date": DATE, "journal_id": self.journal.id, "amount": 30, "payment_ref": "Refund", "partner_name": "Mueller"})
        found = self.shown(note)
        self.assertEqual([(row["id"], row["entry"], row["title"]) for row in found["refunds"]],
                         [(str(booking.id), booking.move_id.id, "Mueller")])
        # Assigning would use the money twice, so a person has to choose.
        self.assertEqual((found["named"], found["chosen"]), ("open", []))
        booking.unlink()
        self.assertEqual(self.shown(note)["chosen"], [str(bill.id)])
        # With an accounting module and without an outstanding account, Odoo books the payment only with its bank booking.
        method = self.journal.outbound_payment_method_line_ids[:1]
        method.payment_account_id = False
        with patch.object(self.env.registry["account.move"], "_get_invoice_in_payment_state", lambda _self: "in_payment"):
            payment = self.env["account.payment.register"].with_context(active_model="account.move", active_ids=bill.ids).create({
                "journal_id": self.journal.id, "payment_method_line_id": method.id, "payment_date": DATE})._create_payments()
            self.assertFalse(payment.move_id)
            found = self.shown(note)
            self.assertEqual((found["named"], found["chosen"], found["candidates"][0]["obstacle"]), ("blocked", [], "payment"))
            self.assertIn("waits for its bank booking", self.prepare(note, (bill, "30")))

    def test_a_changed_bill_has_to_be_checked_again(self):
        bill = self.posted_bill("100.00")
        note, other = self.credit(30), self.credit(30)
        plan = self.prepare(note, (bill, "30"))
        self.assertEqual(self.assign(other, (bill, "10")), {})
        self.assertIn("has changed", self.assign(note, (bill, "30"), plan=plan))
        self.assertEqual(self.left(note, bill), [30, 90])

    def test_only_with_the_rights_of_the_person(self):
        bill = self.posted_bill("100.00")
        note = self.credit(30, bill.ref)
        plan = self.prepare(note, (bill, "30"))
        self._user("reader", "base.group_user", "account.group_account_readonly")
        self.assertFalse(self.state(login="reader")["allowed"])
        self.assertIn("accounting rights", self.assign(note, (bill, "30"), plan=plan, login="reader"))
        for method, values in (("credits", {"limit": 5, "recent": 5}), ("credits/assign", {
                "note": str(note.id), "shares": self.shares([(bill, "30")]), "token": plan["token"]})):
            self.assertIsInstance(self.ask(method, "billcraft", **values), str)
            self.assertEqual(self.page(method, company_id=self.other_company.id, **values), "You cannot use this company.")
        self.assertEqual(self.left(note, bill), [30, 100])
        # Odoo lets everybody who posts bills use their outstanding debits.
        self._user("clerk", "base.group_user", "account.group_account_invoice")
        self.assertEqual(self.assign(note, (bill, "30"), login="clerk"), {})
        self.assertIn("accounting rights", self.undo(note, bill, login="reader"))
        self.assertEqual(self.left(note, bill), [0, 70])
        self.assertEqual(self.undo(note, bill, login="clerk"), {})
        self.assertEqual(self.left(note, bill), [30, 100])
