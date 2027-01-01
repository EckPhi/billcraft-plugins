"""What the shared scripts/test-erp-server.py cannot see from outside.

Simultaneous requests are in dev/test_concurrency.py, because Odoo's tests share one transaction.
"""
import base64
import hashlib
import json
from datetime import timedelta
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import Form, HttpCase, tagged
from odoo.tests.test_cursor import TestCursor
from odoo.tools import config, mute_logger

from odoo.addons.account.tests.common import AccountTestInvoicingCommon


@tagged("post_install", "-at_install")
class TestConnector(AccountTestInvoicingCommon, HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.count = 0
        cls.company = cls.env.company
        cls.usd = cls.company.currency_id
        cls.other_company = cls.setup_other_company()["company"]
        cls.service = cls._user("billcraft", "billcraft_connector.group_connector")
        cls.key = cls._key(cls.service)
        cls.vendor = cls.env["res.partner"].create({"name": "Müller & Co", "is_company": True})
        cls.tax = cls._tax(20)
        plans = cls.env["account.analytic.plan"].create([{"name": "Buildings"}, {"name": "Projects"}])
        cls.house_a, cls.house_b, cls.project = cls.env["account.analytic.account"].create([
            {"name": "House A", "plan_id": plans[0].id},
            {"name": "House B", "plan_id": plans[0].id},
            {"name": "Project", "plan_id": plans[1].id},
        ])

    @classmethod
    def _user(cls, login, *groups):
        return cls.env["res.users"].with_context(no_reset_password=True).create({
            "name": login, "login": login, "password": login + "-password", "company_id": cls.company.id,
            "company_ids": [Command.set(cls.company.ids)],
            "group_ids": [Command.set([cls.env.ref(group).id for group in groups])]})

    @classmethod
    def _key(cls, user):
        return cls.env["res.users.apikeys"].with_user(user).sudo()._generate("rpc", "test", False)

    @classmethod
    def _tax(cls, amount, **values):
        return cls.env["account.tax"].create({
            "name": cls.new("Purchases"), "amount": amount, "type_tax_use": "purchase", **values})

    def _position_without_tax(self):
        exempt = self._tax(0, original_tax_ids=[Command.link(self.tax.id)])
        return self.env["account.fiscal.position"].create({"name": "Abroad", "tax_ids": [Command.link(exempt.id)]})

    def call(self, method, name, key=None, status=200, **options):
        headers = {"Authorization": f"Bearer {key or self.key}", **options.pop("headers", {})}
        response = self.opener.request(
            method, f"{self.base_url()}/billcraft/v1/{name}", allow_redirects=False, timeout=60,
            headers={name: value for name, value in headers.items() if value is not None}, **options)
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.headers["Content-Type"], "application/json; charset=utf-8")
        self.env.invalidate_all()
        return response.json()

    @classmethod
    def new(cls, prefix):
        cls.count += 1
        return f"{prefix}-{cls.count}"

    def money(self, amount, currency="USD"):
        return {"amount": amount, "currency": currency, "scale": 2}

    def draft(self, **changes):
        return {
            "company": str(self.company.id), "document": self.new("doc"), "document_sha256": "a" * 64,
            "expected": None, "vendor": str(self.vendor.id), "tags": [], "invoice_number": self.new("R"),
            "invoice_date": "2026-12-01", "posting_date": None, "due_date": "2026-12-15", "service_period": None,
            "total": self.money("120.10"), "subtotal": None, "taxes": [], "payment": None, **changes}

    def taxed(self, rate="20", net="100.08", amount="20.02", total="120.10"):
        return {"total": self.money(total), "subtotal": self.money(net),
                "taxes": [{"rate": rate, "taxable": self.money(net), "amount": self.money(amount)}]}

    def send(self, draft, status=200, name="draft", **options):
        reply = self.call("POST", name, json=draft, status=status,
                          headers={"Idempotency-Key": self.new("key")}, **options)
        return self.env["account.move"].browse(int(reply["invoice"]["id"])) if status == 200 else None

    def create_bill(self, **changes):
        return self.send(self.draft(**changes))

    def read(self, bill, credit_notes="1", **options):
        return self.call("GET", "invoice", params={
            "company": str(self.company.id), "id": str(bill.id), "credit_notes": credit_notes}, **options).get("invoice")

    def test_bank_pages_include_only_one_journal_and_the_inclusive_window(self):
        Journal = self.env["account.journal"]
        first = Journal.search([("company_id", "=", self.company.id), ("type", "=", "bank")], limit=1)
        second = Journal.create({"type": "bank", "name": "Second bank", "code": "BNK2", "company_id": self.company.id})
        Statement = self.env["account.bank.statement.line"]
        booked = Statement.create([{
            "date": "2026-12-11", "amount": -1, "journal_id": first.id, "payment_ref": f"Bank payment {i}",
        } for i in range(101)])
        deleted = booked.sorted("id")[49]
        ids = booked.ids
        deleted_id = deleted.id
        deleted.unlink()
        Statement.create([
            {"date": "2026-12-10", "amount": -1, "journal_id": first.id, "payment_ref": "Outside period"},
            {"date": "2026-12-11", "amount": -1, "journal_id": second.id, "payment_ref": "Other journal"},
        ])
        params = {"company": str(self.company.id), "account": str(first.id),
                  "from": "2026-12-11", "through": "2026-12-11"}
        first_page = self.call("GET", "booked_transactions", params=params)
        self.assertEqual(len(first_page["items"]), 50)
        self.assertTrue(first_page["next_cursor"])
        from datetime import date

        from .. import bank

        day = date.fromisoformat(params["from"])
        with patch.object(bank, "booking_fact", wraps=bank.booking_fact) as expanded:
            second = bank.page(self.env, first, day, day, first_page["next_cursor"], allocations=False)
            self.assertEqual(expanded.call_count, 50)
            expanded.reset_mock()
            third = bank.page(self.env, first, day, day, second["next_cursor"], allocations=False)
            self.assertEqual(expanded.call_count, 1)
        self.assertIsNone(third["next_cursor"])
        items = first_page["items"] + second["items"] + third["items"]
        self.assertCountEqual([row["id"] for row in items], list(map(str, ids)))
        self.assertEqual([row["id"] for row in items if row["status"] == "retracted"], [str(deleted_id)])

    def test_exchange_move_on_bill_payable_line_does_not_withhold_settlement(self):
        eur = self.env.ref("base.EUR")
        eur.active = True
        self.env["res.currency.rate"].create([
            {"currency_id": eur.id, "company_id": self.company.id, "name": "2026-12-01", "rate": 0.8},
            {"currency_id": eur.id, "company_id": self.company.id, "name": "2026-12-11", "rate": 1.0},
        ])
        bill = self.create_bill(total=self.money("100.00", "EUR"), posting_date="2026-12-01")
        bill.action_post()
        term = bill.line_ids.filtered(lambda line: line.account_id.account_type == "liability_payable")
        journal = self.env["account.journal"].create({
            "type": "bank", "name": "Foreign bank", "code": "FXBNK", "company_id": self.company.id,
        })
        statement = self.env["account.bank.statement.line"].create({
            "date": "2026-12-11", "journal_id": journal.id, "amount": -100, "payment_ref": "Euro payment",
            "partner_id": self.vendor.id, "foreign_currency_id": eur.id, "amount_currency": -100,
        })
        _, suspense, _ = statement._seek_for_lines()
        suspense.account_id = term.account_id
        self.assertNotEqual(abs(term.balance), abs(suspense.balance))
        (term | suspense).reconcile()
        partials = term.matched_debit_ids | term.matched_credit_ids
        exchange = partials.exchange_move_id
        self.assertTrue(exchange)
        self.assertTrue(any(not partial.exchange_move_id and
                            exchange in (partial.debit_move_id | partial.credit_move_id).move_id
                            for partial in partials))
        self.assertEqual(self.read(bill)["settlement"], {
            "open": self.money("0.00", "EUR"), "credited": self.money("0.00", "EUR"),
        })

    def test_outstanding_payment_keeps_bank_allocation_after_exchange_difference(self):
        eur = self.env.ref("base.EUR")
        eur.active = True
        self.env["res.currency.rate"].create({
            "currency_id": eur.id, "company_id": self.company.id, "name": "2026-12-01", "rate": 0.8,
        })
        journal = self.env["account.journal"].create({
            "type": "bank", "name": "EUR bank", "code": "EURBK", "company_id": self.company.id,
            "currency_id": eur.id,
        })
        outstanding_account = self.env["account.account"].create({
            "name": "Outstanding EUR payments", "code": "EURPAY", "account_type": "asset_current",
            "company_ids": [Command.set(self.company.ids)], "currency_id": eur.id, "reconcile": True,
        })
        method = journal.outbound_payment_method_line_ids[:1]
        method.payment_account_id = outstanding_account
        bill = self.create_bill(total=self.money("100.00", "EUR"), posting_date="2026-12-01")
        bill.action_post()
        payment = self.env["account.payment.register"].with_context(
            active_model="account.move", active_ids=bill.ids,
        ).create({
            "journal_id": journal.id, "payment_method_line_id": method.id, "payment_date": "2026-12-01",
        })._create_payments()
        outstanding = payment.move_id.line_ids.filtered(lambda line: line.account_id == outstanding_account)
        self.assertEqual((outstanding.balance, outstanding.amount_currency), (-125, -100))

        statement = self.env["account.bank.statement.line"].create({
            "date": "2026-12-11", "journal_id": journal.id, "amount": -100,
            "payment_ref": "EUR payment at bank rate", "partner_id": self.vendor.id,
            # The bank books EUR 100 at USD 100, while the payment was posted at USD 125.
            "line_ids": [Command.create({
                "name": "EUR payment at bank rate", "account_id": account.id,
                "partner_id": self.vendor.id, "currency_id": eur.id, "amount_currency": value,
                "debit": max(value, 0), "credit": -min(value, 0),
            }) for account, value in ((journal.default_account_id, -100), (outstanding_account, 100))],
        })
        counterpart = statement.line_ids.filtered(lambda line: line.account_id == outstanding_account)
        self.assertEqual((counterpart.balance, counterpart.amount_currency), (100, 100))
        (outstanding | counterpart).reconcile()

        partials = outstanding.matched_debit_ids | outstanding.matched_credit_ids
        exchange = partials.exchange_move_id
        self.assertTrue(exchange)
        self.assertTrue(any(exchange in (partial.debit_move_id | partial.credit_move_id).move_id
                            for partial in partials))
        self.assertEqual(bill.payment_state, "paid")
        self.assertEqual(self.read(bill)["settlement"]["open"], self.money("0.00", "EUR"))
        reply = self.call("GET", "confirmed_allocations", params={
            "company": str(self.company.id), "account": str(journal.id),
            "from": "2026-12-11", "through": "2026-12-11",
        })
        self.assertEqual(len(reply["items"]), 1, reply)
        [allocation] = reply["items"]
        self.assertEqual((allocation["invoice"], allocation["transaction"]), (str(bill.id), str(statement.id)))
        self.assertEqual(allocation["bank_amount"], self.money("-100.00", "EUR"))
        self.assertEqual(allocation["invoice_amount"], self.money("-100.00", "EUR"))

    def test_bank_statement_payment_can_be_retracted_and_matched_again(self):
        bill = self.create_bill()
        bill.action_post()
        revision = self.read(bill)["revision"]
        payable = bill.line_ids.filtered(lambda line: line.account_id.account_type == "liability_payable")
        journal = self.env["account.journal"].search([
            ("company_id", "=", self.company.id), ("type", "=", "bank")], limit=1)
        statement = self.env["account.bank.statement.line"].create({
            "date": "2026-12-11", "journal_id": journal.id, "amount": -120.10, "payment_ref": "Bank transfer",
            "partner_id": self.vendor.id,
        })
        params = {"company": str(self.company.id), "account": str(journal.id),
                  "from": "2026-12-11", "through": "2026-12-11"}

        def query(name, **changes):
            return self.call("GET", name, params={**params, **changes})

        found = self.call("GET", "search", params={"company": str(self.company.id), "kind": "bank_account",
                                                   "text": journal.name})
        self.assertIn(str(journal.id), [found["id"] for found in found["items"]])
        self.assertEqual(query("coverage")["state"], "unknown")
        [booked] = query("booked_transactions")["items"]
        self.assertEqual((booked["id"], booked["booking_date"]), (str(statement.id), "2026-12-11"))
        self.assertEqual(booked["amount"], self.money("-120.10"))
        self.assertEqual(query("confirmed_allocations")["items"], [])
        self.call("GET", "booked_transactions", status=403, params={**params, "company": str(self.other_company.id)})
        self.call("GET", "confirmed_allocations", status=403, params={**params, "account": "0"})

        def match():
            _, suspense, _ = statement._seek_for_lines()
            suspense.account_id = payable.account_id
            (payable | suspense).reconcile()

        match()
        [linked] = query("confirmed_allocations")["items"]
        self.assertEqual((linked["invoice"], linked["transaction"]), (str(bill.id), str(statement.id)))
        self.assertEqual(linked["bank_amount"], self.money("-120.10"))
        paid = self.read(bill)
        self.assertEqual(paid["settlement"]["open"], self.money("0.00"))
        self.assertEqual(paid["revision"], revision)
        statement.action_undo_reconciliation()
        [removed] = query("confirmed_allocations")["items"]
        self.assertEqual((removed["id"], removed["status"]), (linked["id"], "retracted"))
        self.assertNotEqual(removed["revision"], linked["revision"])
        match()
        [again] = query("confirmed_allocations")["items"]
        self.assertEqual((again["id"], again["status"]), (linked["id"], "confirmed"))

        statement.unlink()
        [deleted_booking] = query("booked_transactions")["items"]
        [deleted_allocation] = query("confirmed_allocations")["items"]
        self.assertEqual((deleted_booking["id"], deleted_booking["status"]), (booked["id"], "retracted"))
        self.assertEqual((deleted_allocation["id"], deleted_allocation["status"]), (linked["id"], "retracted"))

    # Bank payments. Each amount comes from Odoo's own payments and reconciliation.

    def bank_journal(self):
        """A bank journal whose payments wait on an outstanding account for their booking."""
        code = self.new("P")
        journal = self.env["account.journal"].create({
            "type": "bank", "name": f"Bank {code}", "code": code, "company_id": self.company.id})
        methods = journal.outbound_payment_method_line_ids | journal.inbound_payment_method_line_ids
        methods.payment_account_id = self.env["account.account"].create({
            "name": f"Outstanding {code}", "code": f"OUT{self.count}", "account_type": "asset_current",
            "reconcile": True})
        return journal

    def posted_bill(self, amount, currency="USD"):
        bill = self.create_bill(total=self.money(amount, currency))
        bill.action_post()
        return bill

    def payable(self, moves):
        return moves.line_ids.filtered(lambda line: line.account_id.account_type == "liability_payable")

    def pay(self, journal, bills, **values):
        return self.env["account.payment.register"].with_context(
            active_model="account.move", active_ids=bills.ids,
        ).create({"journal_id": journal.id, "payment_date": "2026-12-10", **values})._create_payments()

    def outstanding(self, payment):
        return payment.move_id.line_ids.filtered(lambda line: line.account_id == payment.outstanding_account_id)

    def book(self, journal, date, amount, lines=None):
        """A bank statement line, matched with these open journal items."""
        statement = self.env["account.bank.statement.line"].create({
            "date": date, "journal_id": journal.id, "amount": amount, "payment_ref": self.new("Transfer"),
            "partner_id": self.vendor.id})
        if lines:
            _, suspense, _ = statement._seek_for_lines()
            suspense.account_id = lines.account_id
            (lines | suspense).reconcile()
        return statement

    def bank(self, name, journal, credit_notes="1"):
        return self.call("GET", name, params={"company": str(self.company.id), "account": str(journal.id),
                                              "from": "2026-07-01", "through": "2026-12-31",
                                              "credit_notes": credit_notes})["items"]

    def shares(self, journal, status="confirmed", kind="invoice"):
        """The bill, booking date, bank amount and bill amount of each allocation."""
        return sorted((int(row["invoice"]), row["booking_date"], row["bank_amount"]["amount"],
                       row["invoice_amount"]["amount"])
                      for row in self.bank("confirmed_allocations", journal)
                      if row["status"] == status and row.get("kind", "invoice") == kind)

    def refunds(self, journal, status="confirmed"):
        return self.shares(journal, status, "credit_note")

    def settled(self, bill):
        settlement = self.read(bill).get("settlement")
        return settlement and (settlement["open"]["amount"], settlement["credited"]["amount"])

    def test_a_partial_payment_leaves_the_rest_open(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        self.book(journal, "2026-12-11", -40, self.payable(bill))
        self.assertEqual(self.shares(journal), [(bill.id, "2026-12-11", "-40.00", "-40.00")])
        self.assertEqual(self.settled(bill), ("60.00", "0.00"))

    def test_bookings_in_two_months_keep_their_dates(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        self.book(journal, "2026-07-30", -40, self.payable(bill))
        self.book(journal, "2026-08-02", -60, self.payable(bill))
        self.assertEqual(self.shares(journal), [
            (bill.id, "2026-07-30", "-40.00", "-40.00"), (bill.id, "2026-08-02", "-60.00", "-60.00")])
        self.assertEqual(self.settled(bill), ("0.00", "0.00"))

    def test_one_payment_can_have_several_bookings(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        payment = self.pay(journal, bill)
        first = self.book(journal, "2026-07-30", -40, self.outstanding(payment))
        self.assertEqual(self.shares(journal), [(bill.id, "2026-07-30", "-40.00", "-40.00")])
        self.book(journal, "2026-08-02", -60, self.outstanding(payment))
        self.assertEqual(self.shares(journal), [
            (bill.id, "2026-07-30", "-40.00", "-40.00"), (bill.id, "2026-08-02", "-60.00", "-60.00")])
        first.action_undo_reconciliation()
        self.assertEqual(self.shares(journal), [(bill.id, "2026-08-02", "-60.00", "-60.00")])
        self.assertEqual(self.shares(journal, "retracted"), [(bill.id, "2026-07-30", "-40.00", "-40.00")])

    def test_unlinking_a_payment_retracts_all_its_bookings(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        payment = self.pay(journal, bill)
        self.book(journal, "2026-07-30", -40, self.outstanding(payment))
        self.book(journal, "2026-08-02", -60, self.outstanding(payment))
        self.payable(bill).remove_move_reconcile()
        self.assertEqual(self.shares(journal), [])
        self.assertEqual([row[1] for row in self.shares(journal, "retracted")], ["2026-07-30", "2026-08-02"])
        self.assertEqual(self.settled(bill), ("100.00", "0.00"))

    def test_a_part_of_a_payment_in_another_currency_has_no_known_share(self):
        eur = self.env.ref("base.EUR")
        eur.active = True
        self.env["res.currency.rate"].create({
            "currency_id": eur.id, "company_id": self.company.id, "name": "2026-11-01", "rate": 0.8})
        journal, bill = self.bank_journal(), self.posted_bill("80.00", "EUR")
        payment = self.pay(journal, bill, currency_id=self.usd.id, amount=100)
        self.assertEqual(bill.amount_residual, 0)
        first = self.book(journal, "2026-12-11", -40, self.outstanding(payment))
        self.assertEqual(self.shares(journal), [])
        first.action_undo_reconciliation()
        self.book(journal, "2026-12-12", -100, self.outstanding(payment))
        self.assertEqual(self.shares(journal), [(bill.id, "2026-12-12", "-100.00", "-80.00")])

    def test_one_booking_can_pay_several_bills(self):
        journal, first, second = self.bank_journal(), self.posted_bill("100.00"), self.posted_bill("50.00")
        self.book(journal, "2026-12-11", -150, self.payable(first | second))
        self.assertEqual(self.shares(journal), [
            (first.id, "2026-12-11", "-100.00", "-100.00"), (second.id, "2026-12-11", "-50.00", "-50.00")])

    def test_one_booking_can_cover_a_payment_of_several_bills(self):
        journal, first, second = self.bank_journal(), self.posted_bill("100.00"), self.posted_bill("50.00")
        payment = self.pay(journal, first | second, group_payment=True)
        self.assertEqual(len(payment), 1)
        self.book(journal, "2026-12-11", -150, self.outstanding(payment))
        self.assertEqual(self.shares(journal), [
            (first.id, "2026-12-11", "-100.00", "-100.00"), (second.id, "2026-12-11", "-50.00", "-50.00")])

    def test_bookings_that_share_a_payment_of_several_bills_are_not_split_by_a_guess(self):
        journal, first, second = self.bank_journal(), self.posted_bill("100.00"), self.posted_bill("50.00")
        payment = self.pay(journal, first | second, group_payment=True)
        self.book(journal, "2026-12-11", -90, self.outstanding(payment))
        self.book(journal, "2026-12-12", -60, self.outstanding(payment))
        self.assertEqual(self.shares(journal), [])
        self.assertEqual(self.settled(first), ("0.00", "0.00"))

    def test_an_overpayment_is_not_assigned_to_the_bill(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        self.book(journal, "2026-12-11", -130, self.payable(bill))
        self.assertEqual(self.shares(journal), [(bill.id, "2026-12-11", "-100.00", "-100.00")])
        self.assertEqual(self.settled(bill), ("0.00", "0.00"))

    def test_an_overpaid_payment_only_counts_what_the_bill_uses(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        payment = self.pay(journal, bill, amount=130)
        self.book(journal, "2026-12-11", -130, self.outstanding(payment))
        self.assertEqual(self.shares(journal), [(bill.id, "2026-12-11", "-100.00", "-100.00")])
        self.assertEqual(self.settled(bill), ("0.00", "0.00"))

    def test_a_part_of_an_overpaid_payment_is_not_assigned(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        payment = self.pay(journal, bill, amount=130)
        self.book(journal, "2026-12-11", -40, self.outstanding(payment))
        self.assertEqual(self.shares(journal), [])

    def write_off_account(self):
        return self.env["account.account"].create({
            "name": "Discounts", "code": f"DIS{self.new('')[1:]}", "account_type": "income_other"})

    def pay_with_difference(self, journal, bills, amount):
        """A payment that closes the bills. Odoo books the difference on another account."""
        return self.pay(journal, bills, amount=amount, group_payment=True, payment_difference_handling="reconcile",
                        writeoff_account_id=self.write_off_account().id)

    def test_a_discounted_payment_counts_with_its_cash(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        payment = self.pay_with_difference(journal, bill, 98)
        self.assertEqual(bill.amount_residual, 0)
        self.book(journal, "2026-07-30", -98, self.outstanding(payment))
        self.assertEqual(self.shares(journal), [(bill.id, "2026-07-30", "-98.00", "-98.00")])

    def test_each_booking_of_a_discounted_payment_counts_with_its_cash(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        payment = self.pay_with_difference(journal, bill, 98)
        self.book(journal, "2026-07-30", -40, self.outstanding(payment))
        self.book(journal, "2026-08-02", -58, self.outstanding(payment))
        self.assertEqual(self.shares(journal), [
            (bill.id, "2026-07-30", "-40.00", "-40.00"), (bill.id, "2026-08-02", "-58.00", "-58.00")])

    def test_a_discount_for_several_bills_is_not_split_by_a_guess(self):
        journal, first, second = self.bank_journal(), self.posted_bill("100.00"), self.posted_bill("50.00")
        payment = self.pay_with_difference(journal, first | second, 147)
        self.assertEqual((first.amount_residual, second.amount_residual), (0, 0))
        self.book(journal, "2026-12-11", -147, self.outstanding(payment))
        self.assertEqual(self.shares(journal), [])

    def test_a_discounted_payment_with_an_unapplied_remainder_has_no_known_share(self):
        for amounts in ((-40, -58), (-98,)):
            with self.subTest(amounts=amounts):
                journal, bill, other = self.bank_journal(), self.posted_bill("100.00"), self.posted_bill("102.00")
                payment = self.pay_with_difference(journal, other, 98)
                self.payable(other).remove_move_reconcile()
                terms = self.payable(payment.move_id)
                (self.payable(bill) | terms).reconcile()
                self.assertEqual((bill.amount_residual, terms.amount_residual), (0, 2))
                for amount in amounts:
                    self.book(journal, "2026-12-11", amount, self.outstanding(payment))
                self.assertEqual(self.shares(journal), [])

    def book_with_lines(self, journal, amount, bills, *others, advance=0, unexplained=0):
        """A booking that closes the bills, with further amounts on another account.

        An advance stays open on the payable account, and an unexplained amount on the suspense account.
        """
        statement = self.book(journal, "2026-12-11", amount)
        liquidity, suspense, _ = statement._seek_for_lines()
        payable, account = self.payable(bills), self.write_off_account()
        lines = [(line.account_id, -line.balance) for line in payable] + [(account, value) for value in others]
        lines += [(payable.account_id, advance)] if advance else []
        lines += [(suspense.account_id, unexplained)] if unexplained else []
        statement.move_id.with_context(skip_account_move_synchronization=True, skip_readonly_check=True,
                                           force_delete=True).write({"line_ids": [
            Command.delete(suspense.id), *(Command.create({
                "name": "Match", "account_id": account.id, "partner_id": self.vendor.id, "balance": value,
            }) for account, value in lines)]})
        matched = statement.line_ids.filtered(
            lambda line: line.account_id == payable.account_id and line.balance != advance)
        (payable | matched).reconcile()
        self.assertEqual(set(bills.mapped("amount_residual")), {0})
        return statement

    def test_a_booking_with_a_discount_counts_with_its_cash(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        self.book_with_lines(journal, -98, bill, -2)
        self.assertEqual(self.shares(journal), [(bill.id, "2026-12-11", "-98.00", "-98.00")])

    def test_a_discounted_booking_with_other_money_has_no_known_share(self):
        for rest in ("advance", "unexplained"):
            with self.subTest(rest=rest):
                journal, bill = self.bank_journal(), self.posted_bill("100.00")
                self.book_with_lines(journal, -95, bill, -20, **{rest: 15})
                self.assertEqual(self.shares(journal), [])

    def test_a_booking_with_a_fee_and_a_discount_has_no_known_share(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        self.book_with_lines(journal, -98, bill, 3, -5)
        self.assertEqual(self.shares(journal), [])

    def test_a_booking_with_a_discount_for_several_bills_is_not_split_by_a_guess(self):
        journal, first, second = self.bank_journal(), self.posted_bill("100.00"), self.posted_bill("50.00")
        self.book_with_lines(journal, -147, first | second, -3)
        self.assertEqual(self.shares(journal), [])

    def credit(self, bill, amount):
        note = self.env["account.move"].create({
            "move_type": "in_refund", "partner_id": bill.partner_id.id, "currency_id": bill.currency_id.id, "invoice_date": "2026-12-05",
            "date": "2026-12-05", "ref": self.new("C"),
            "invoice_line_ids": [Command.create({"name": "Credit", "price_unit": amount, "tax_ids": []})]})
        note.action_post()
        return note

    def test_a_credit_note_counts_as_credited_and_not_as_paid(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        self.payable(bill | self.credit(bill, 30)).reconcile()
        self.assertEqual(self.settled(bill), ("70.00", "30.00"))
        self.book(journal, "2026-12-11", -70, self.payable(bill))
        self.assertEqual(self.shares(journal), [(bill.id, "2026-12-11", "-70.00", "-70.00")])
        self.assertEqual(self.settled(bill), ("0.00", "30.00"))

    def test_a_refund_is_reported_for_the_credit_note_until_its_match_is_undone(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        note = self.credit(bill, 30)
        self.assertEqual(self.settled(note), ("30.00", "0.00"))
        booking = self.book(journal, "2026-12-13", 30, self.payable(note))
        found = [(note.id, "2026-12-13", "30.00", "30.00")]
        self.assertEqual((self.refunds(journal), self.shares(journal)), (found, []))
        self.assertEqual((self.settled(note), self.settled(bill)), (("0.00", "0.00"), ("100.00", "0.00")))
        [before] = self.bank("confirmed_allocations", journal)
        # An older adapter would take the credit note for a bill.
        self.assertEqual(self.bank("confirmed_allocations", journal, credit_notes=""), [])
        self.assertNotIn("settlement", self.read(note, credit_notes=""))
        self.assertIn("settlement", self.read(bill, credit_notes=""))

        booking.action_undo_reconciliation()
        self.assertEqual((self.refunds(journal), self.refunds(journal, "retracted")), ([], found))
        [removed] = self.bank("confirmed_allocations", journal)
        self.assertEqual((removed["id"], removed["kind"]), (before["id"], "credit_note"))
        self.assertEqual(self.bank("confirmed_allocations", journal, credit_notes=""), [])
        self.assertEqual(self.settled(note), ("30.00", "0.00"))
        _, suspense, _ = booking._seek_for_lines()
        suspense.account_id = self.payable(note).account_id
        (self.payable(note) | suspense).reconcile()
        self.assertEqual((self.refunds(journal), self.refunds(journal, "retracted")), (found, []))
        note.button_draft()
        self.assertEqual((self.refunds(journal), self.refunds(journal, "retracted")), ([], found))

    def test_partial_and_split_refunds_count_with_their_amounts(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        note = self.credit(bill, 30)
        self.book(journal, "2026-12-13", 10, self.payable(note))
        self.assertEqual((self.refunds(journal), self.settled(note)),
                         ([(note.id, "2026-12-13", "10.00", "10.00")], ("20.00", "0.00")))
        payment = self.pay(journal, note)
        self.assertEqual((payment.payment_type, payment.amount), ("inbound", 20))
        self.book(journal, "2026-12-14", 15, self.outstanding(payment))
        self.book(journal, "2026-12-15", 5, self.outstanding(payment))
        self.assertEqual(self.refunds(journal), [
            (note.id, "2026-12-13", "10.00", "10.00"), (note.id, "2026-12-14", "15.00", "15.00"),
            (note.id, "2026-12-15", "5.00", "5.00")])
        self.assertEqual(self.settled(note), ("0.00", "0.00"))
        payment.action_draft()
        payment.action_cancel()
        self.assertEqual(len(self.refunds(journal, "retracted")), 2)
        self.assertEqual((len(self.refunds(journal)), self.settled(note)), (1, ("20.00", "0.00")))

    def test_one_refund_can_cover_several_credit_notes(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        first, second = self.credit(bill, 30), self.credit(bill, 20)
        self.book(journal, "2026-12-13", 50, self.payable(first | second))
        self.assertEqual(self.refunds(journal), [
            (first.id, "2026-12-13", "30.00", "30.00"), (second.id, "2026-12-13", "20.00", "20.00")])

    def test_a_refund_in_another_currency_counts_in_the_currency_of_the_credit_note(self):
        eur = self.env.ref("base.EUR")
        eur.active = True
        self.env["res.currency.rate"].create({
            "currency_id": eur.id, "company_id": self.company.id, "name": "2026-11-01", "rate": 0.8})
        journal = self.bank_journal()
        note = self.credit(self.posted_bill("80.00", "EUR"), 40)
        payment = self.pay(journal, note, currency_id=self.usd.id, amount=50)
        self.book(journal, "2026-12-13", 50, self.outstanding(payment))
        [found] = self.bank("confirmed_allocations", journal)
        self.assertEqual((found["invoice"], found["kind"], found["bank_amount"], found["invoice_amount"]),
                         (str(note.id), "credit_note", self.money("50.00"), self.money("40.00", "EUR")))
        self.assertEqual(self.settled(note), ("0.00", "0.00"))

    def test_a_refund_with_a_fee_counts_with_its_cash(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        note = self.credit(bill, 30)
        self.book_with_lines(journal, 29, note, 1)
        self.assertEqual(self.refunds(journal), [(note.id, "2026-12-11", "29.00", "29.00")])

    def test_an_assigned_credit_note_is_not_refunded(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        note = self.credit(bill, 30)
        payment = self.pay(journal, bill | note, group_payment=True)
        self.assertEqual((len(payment), payment.amount), (1, 70))
        self.book(journal, "2026-12-13", -70, self.outstanding(payment))
        self.assertEqual((self.shares(journal), self.refunds(journal)),
                         ([(bill.id, "2026-12-13", "-70.00", "-70.00")], []))
        self.assertEqual((self.settled(bill), self.settled(note)), (("0.00", "30.00"), ("0.00", "30.00")))

    def assigned(self, bill):
        """What is assigned to a bill or credit note: the ID, number and amount of each other side."""
        found = self.read(bill).get("assignments")
        return found and sorted((int(row["id"]), row["invoice_number"], row["amount"]["amount"]) for row in found)

    def side(self, bill, amount):
        return bill.id, bill.ref, amount

    def test_assignments_name_both_sides_until_they_are_undone(self):
        first, second = self.posted_bill("100.00"), self.posted_bill("50.00")
        note, other = self.credit(first, 130), self.credit(second, 15)
        self.assertEqual((self.assigned(note), self.assigned(first)), ([], []))
        self.payable(first | note).reconcile()
        self.payable(second | note).reconcile()
        self.assertEqual(self.assigned(note), [self.side(first, "100.00"), self.side(second, "30.00")])
        self.assertEqual((self.assigned(first), self.assigned(second)),
                         ([self.side(note, "100.00")], [self.side(note, "30.00")]))
        self.payable(second | other).reconcile()
        self.assertEqual(self.assigned(second), [self.side(note, "30.00"), self.side(other, "15.00")])
        [row] = self.read(other)["assignments"]
        self.assertEqual((row["url"], row["amount"]), (self.read(second)["url"], self.money("15.00")))

        partials = self.payable(note).matched_debit_ids | self.payable(note).matched_credit_ids
        partials.filtered(lambda partial: self.payable(first) in (partial.debit_move_id | partial.credit_move_id)).unlink()
        self.assertEqual((self.assigned(note), self.assigned(first)), ([self.side(second, "30.00")], []))
        # A draft does not count.
        note.button_draft()
        self.assertNotIn("assignments", self.read(note))
        self.assertEqual(self.assigned(second), [self.side(other, "15.00")])

    def test_a_linked_bill_or_a_booking_for_both_is_no_assignment(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        note = self.credit(bill, 30)
        note.reversed_entry_id = bill
        self.book_each(journal, -70, bill | note)
        self.assertEqual((self.assigned(bill), self.assigned(note)), ([], []))

    def test_assignments_in_two_currencies_use_the_currency_of_each_record(self):
        eur = self.env.ref("base.EUR")
        eur.active = True
        self.env["res.currency.rate"].create({
            "currency_id": eur.id, "company_id": self.company.id, "name": "2026-11-01", "rate": 0.8})
        bill, note = self.posted_bill("80.00", "EUR"), self.credit(self.posted_bill("100.00"), 50)
        self.payable(bill | note).reconcile()
        [on_bill], [on_note] = self.read(bill)["assignments"], self.read(note)["assignments"]
        self.assertEqual((on_bill["amount"], on_note["amount"]), (self.money("40.00", "EUR"), self.money("50.00")))

    def test_an_assignment_in_another_company_is_not_reported(self):
        bill = self.posted_bill("100.00")
        note = self.credit(bill, 30)
        self.payable(bill | note).reconcile()
        self.call("GET", "invoice", status=403, params={
            "company": str(self.other_company.id), "id": str(note.id), "credit_notes": "1"})
        # Branches of a company can settle each other's bills.
        self.env.cr.execute("UPDATE account_move_line SET company_id = %s WHERE move_id = %s",
                            [self.other_company.id, bill.id])
        self.env.cr.execute("UPDATE account_move SET company_id = %s WHERE id = %s", [self.other_company.id, bill.id])
        self.env.invalidate_all()
        self.assertEqual(self.assigned(note), [])

    def test_one_booking_for_a_bill_minus_a_credit_note(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        note = self.credit(bill, 30)
        self.book_each(journal, -70, bill | note)
        self.assertEqual((self.shares(journal), self.refunds(journal)),
                         ([(bill.id, "2026-12-11", "-70.00", "-70.00")], []))
        self.assertEqual((self.settled(bill), self.settled(note)), (("0.00", "30.00"), ("0.00", "30.00")))

    def test_one_booking_for_a_credit_note_minus_a_bill(self):
        journal, bill = self.bank_journal(), self.posted_bill("20.00")
        note = self.credit(bill, 100)
        self.book_each(journal, 80, bill | note)
        self.assertEqual((self.refunds(journal), self.shares(journal)),
                         ([(note.id, "2026-12-11", "80.00", "80.00")], []))
        self.assertEqual((self.settled(note), self.settled(bill)), (("0.00", "20.00"), ("0.00", "20.00")))

    def test_a_booking_for_several_bills_minus_a_credit_note_is_not_split_by_a_guess(self):
        journal, first, second = self.bank_journal(), self.posted_bill("100.00"), self.posted_bill("50.00")
        note = self.credit(first, 30)
        self.book_each(journal, -120, first | second | note)
        self.assertEqual((self.shares(journal), self.refunds(journal)), ([], []))
        self.assertEqual((self.settled(first), self.settled(second), self.settled(note)),
                         (None, None, ("0.00", "30.00")))

    def book_each(self, journal, amount, moves):
        """A booking with one line for each bill and credit note."""
        statement = self.book(journal, "2026-12-11", amount)
        _, suspense, _ = statement._seek_for_lines()
        statement.move_id.with_context(skip_account_move_synchronization=True, skip_readonly_check=True,
                                       force_delete=True).write({"line_ids": [
            Command.delete(suspense.id), *(Command.create({
                "name": str(line.move_id.id), "account_id": line.account_id.id, "partner_id": self.vendor.id,
                "balance": -line.balance}) for line in self.payable(moves))]})
        for line in self.payable(moves):
            (line | statement.line_ids.filtered(lambda own: own.name == str(line.move_id.id))).reconcile()
        self.assertEqual(set(moves.mapped("amount_residual")), {0})
        return statement

    def test_a_refund_is_no_payment_of_the_bill(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        self.book(journal, "2026-12-11", -100, self.payable(bill))
        self.book(journal, "2026-12-13", 30, self.payable(self.credit(bill, 30)))
        self.assertEqual(self.shares(journal), [(bill.id, "2026-12-11", "-100.00", "-100.00")])
        self.assertEqual(self.settled(bill), ("0.00", "0.00"))
        self.assertEqual([row["amount"]["amount"] for row in self.bank("booked_transactions", journal)],
                         ["-100.00", "30.00"])

    def test_a_returned_payment_reopens_the_bill(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        outgoing = self.book(journal, "2026-12-11", -100, self.payable(bill))
        outgoing.action_undo_reconciliation()
        _, suspense, _ = outgoing._seek_for_lines()
        suspense.account_id = self.payable(bill).account_id
        incoming = self.book(journal, "2026-12-14", 100, suspense)
        self.assertEqual(self.shares(journal), [])
        self.assertEqual(self.shares(journal, "retracted"), [(bill.id, "2026-12-11", "-100.00", "-100.00")])
        self.assertEqual([(row["id"], row["status"]) for row in self.bank("booked_transactions", journal)],
                         [(str(outgoing.id), "confirmed"), (str(incoming.id), "confirmed")])
        self.assertEqual(self.settled(bill), ("100.00", "0.00"))

    def test_a_booking_can_be_matched_with_the_forms_of_community(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        booking = self.book(journal, "2026-12-11", -100)
        _, suspense, _ = booking._seek_for_lines()
        booking.move_id.button_draft()
        with Form(booking.move_id, view="account.view_move_form") as form:
            for index in range(len(booking.move_id.line_ids)):
                with form.line_ids.edit(index) as line:
                    if line.account_id == suspense.account_id:
                        line.account_id = self.payable(bill).account_id
        booking.move_id.action_post()
        [offered] = bill.invoice_outstanding_credits_debits_widget["content"]
        bill.js_assign_outstanding_line(offered["id"])
        self.assertEqual(self.shares(journal), [(bill.id, "2026-12-11", "-100.00", "-100.00")])
        self.assertEqual(self.settled(bill), ("0.00", "0.00"))

    def test_reversing_the_entry_of_a_booking_retracts_only_its_allocation(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        booking = self.book(journal, "2026-12-11", -100, self.payable(bill))
        [before] = self.bank("booked_transactions", journal)
        reversal = self.env["account.move.reversal"].with_context(
            active_model="account.move", active_ids=booking.move_id.ids,
        ).create({"journal_id": journal.id, "date": "2026-12-14"})
        reversal.reverse_moves()
        self.assertEqual(reversal.new_move_ids.state, "posted")
        self.assertEqual(self.shares(journal), [])
        self.assertEqual(self.shares(journal, "retracted"), [(bill.id, "2026-12-11", "-100.00", "-100.00")])
        self.assertEqual(self.settled(bill), ("100.00", "0.00"))
        # Odoo's reversal is only a journal entry. The bank has still booked the payment.
        [after] = self.bank("booked_transactions", journal)
        self.assertEqual((after["id"], after["status"], after["revision"]),
                         (str(booking.id), "confirmed", before["revision"]))

    def test_a_booking_that_reverses_another_names_it(self):
        journal = self.bank_journal()
        outgoing = self.book(journal, "2026-12-11", -100)
        incoming = self.env["account.bank.statement.line"].create({
            "date": "2026-12-14", "journal_id": journal.id, "amount": 100, "payment_ref": self.new("Return"),
            "reversed_entry_id": outgoing.move_id.id})
        self.assertEqual({row["id"]: (row["status"], row["reverses"]) for row in self.bank("booked_transactions", journal)},
                         {str(outgoing.id): ("confirmed", None), str(incoming.id): ("reversed", str(outgoing.id))})

    def test_a_payment_without_a_booking_is_not_confirmed(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        self.book(journal, "2026-12-11", -100)
        self.pay(journal, bill)
        self.assertEqual(self.shares(journal), [])
        self.assertEqual(self.settled(bill), ("0.00", "0.00"))

    def test_a_cancelled_payment_retracts_its_allocation(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        payment = self.pay(journal, bill)
        self.book(journal, "2026-12-11", -100, self.outstanding(payment))
        self.assertEqual(len(self.shares(journal)), 1)
        payment.action_draft()
        payment.action_cancel()
        self.assertEqual(self.shares(journal), [])
        self.assertEqual(self.shares(journal, "retracted"), [(bill.id, "2026-12-11", "-100.00", "-100.00")])

    def test_a_bill_reset_to_draft_retracts_its_allocations_until_it_is_posted_again(self):
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        self.book(journal, "2026-12-11", -40, self.payable(bill))
        self.book(journal, "2026-12-12", -60, self.outstanding(self.pay(journal, bill)))
        both = [(bill.id, "2026-12-11", "-40.00", "-40.00"), (bill.id, "2026-12-12", "-60.00", "-60.00")]
        self.assertEqual(self.shares(journal), both)
        bill.button_draft()
        self.assertEqual(self.shares(journal), [])
        self.assertEqual(self.shares(journal, "retracted"), both)
        bill.action_post()
        self.assertEqual(self.shares(journal), both)

    def upload(self, bill, content=b"%PDF-1.7 original", **options):
        digest = base64.b64encode(hashlib.sha256(content).digest()).decode()
        return self.call("POST", "original", data=content, headers={
            "Content-Type": "application/pdf", "Content-Digest": f"sha-256=:{digest}:",
            "Idempotency-Key": self.new("key"),
        }, params={"company": str(self.company.id), "document": bill.billcraft_document, "invoice": str(bill.id),
                   "file_name": "R 1.pdf"}, **options)

    # Values

    def test_a_matching_tax_is_used(self):
        bill = self.create_bill(**self.taxed())
        self.assertEqual(bill.invoice_line_ids.tax_ids, self.tax)
        self.assertRecordValues(bill, [{"amount_untaxed": 100.08, "amount_tax": 20.02, "amount_total": 120.10,
                                        "state": "draft", "billcraft_tax_summary": False}])
        found = self.read(bill)
        self.assertEqual({name: found[name] for name in ("total", "subtotal", "taxes")}, self.taxed())

    def test_other_taxes_keep_the_reviewed_summary(self):
        # Two rates, an unknown rate, and a tax that Odoo would calculate differently.
        two = {**self.taxed(), "taxes": [
            {"rate": "20", "taxable": self.money("50.00"), "amount": self.money("10.00")},
            {"rate": "10", "taxable": self.money("50.08"), "amount": self.money("10.02")}]}
        unknown = {**self.taxed(), "taxes": [{"rate": None, "taxable": None, "amount": self.money("20.02")}]}
        for values in (two, unknown, self.taxed(rate="13"), self.taxed(net="100.09", amount="20.01")):
            bill = self.create_bill(**values)
            self.assertFalse(bill.invoice_line_ids.tax_ids)
            self.assertEqual(bill.amount_total, 120.10)
            found = self.read(bill)
            self.assertEqual({name: found[name] for name in ("total", "subtotal", "taxes")}, values)
        self.assertIn("Subtotal: 100.09", bill.billcraft_reviewed)

    def test_an_ambiguous_or_mapped_tax_is_not_used(self):
        position = self._position_without_tax()
        self.vendor.property_account_position_id = position
        self.assertFalse(self.create_bill(**self.taxed()).invoice_line_ids.tax_ids)
        self.vendor.property_account_position_id = False
        self.assertTrue(self.create_bill(**self.taxed()).invoice_line_ids.tax_ids)
        self._tax(20, description="Not deductible")
        self.assertFalse(self.create_bill(**self.taxed()).invoice_line_ids.tax_ids)

    def test_defaults_do_not_change_the_reviewed_values(self):
        account = self.company_data["default_journal_purchase"].default_account_id
        account.tax_ids = self.tax
        self.env["account.analytic.distribution.model"].create({
            "partner_id": self.vendor.id, "analytic_distribution": {str(self.house_a.id): 100}})
        bill = self.create_bill()
        self.assertEqual(bill.invoice_line_ids.account_id, account)
        self.assertFalse(bill.invoice_line_ids.tax_ids)
        self.assertEqual((bill.amount_total, self.read(bill)["tags"]), (120.10, []))

    def test_rounding(self):
        for amount in ("0.01", "0.07", "1.10", "33.33", "2675.35", "1234567.89", "99999999999.99"):
            self.assertEqual(self.read(self.create_bill(total=self.money(amount)))["total"], self.money(amount))
        for amount in ("1.005", "1e2", "-1.00", ".5", "1234567890123456.00", 1.5):
            self.send(self.draft(total=self.money(amount)), status=400)

    def test_currencies(self):
        eur, kwd = self.env.ref("base.EUR"), self.env.ref("base.KWD")
        (eur | kwd).rate_ids.unlink()
        eur.active, kwd.active = False, True
        total = {"total": self.money("120.10", "EUR")}
        self.send(self.draft(**total), status=400)
        eur.active = True
        self.send(self.draft(**total), status=400)
        # A later rate does not count either.
        self.env["res.currency.rate"].create([
            {"currency_id": eur.id, "name": "2026-12-02", "rate": 0.9},
            {"currency_id": kwd.id, "name": "2026-01-01", "rate": 0.3}])
        self.send(self.draft(**total), status=400)
        bill = self.create_bill(**total, invoice_date="2026-12-03")
        self.assertEqual((bill.currency_id, self.read(bill)["total"]), (eur, total["total"]))
        kwd_total = {"amount": "1.125", "currency": "KWD", "scale": 3}
        self.assertEqual(self.read(self.create_bill(total=kwd_total))["total"], kwd_total)

    def test_dates(self):
        self.vendor.property_supplier_payment_term_id = self.env.ref("account.account_payment_term_30days")
        bill = self.create_bill(posting_date="2026-12-05")
        self.assertRecordValues(bill, [{
            "invoice_date": fields.Date.to_date("2026-12-01"), "date": fields.Date.to_date("2026-12-05"),
            "invoice_date_due": fields.Date.to_date("2026-12-15"), "invoice_payment_term_id": False}])
        # Without a reviewed due date, the vendor's payment term applies.
        self.assertEqual(self.read(self.create_bill(due_date=None))["due_date"], "2026-12-31")
        self.vendor.property_supplier_payment_term_id = False
        found = self.read(self.create_bill(due_date=None))
        self.assertEqual((found["due_date"], found["posting_date"]), (None, "2026-12-01"))
        # A draft can have a date in a closed period. Odoo moves it when a person posts the bill.
        self.company.fiscalyear_lock_date = "2026-12-31"
        self.assertEqual(self.read(self.create_bill(posting_date="2026-12-02"))["posting_date"], "2026-12-02")
        for changes in ({"invoice_date": "2026-02-30"}, {"invoice_date": None}, {"due_date": "20261201"},
                        {"service_period": {"from": "2026-12-02", "through": "2026-12-01"}}):
            self.send(self.draft(**changes), status=400)

    def test_tag_distribution(self):
        tags = [str(self.project.id), str(self.house_a.id)]
        bill = self.create_bill(tags=tags)
        self.assertEqual(bill.invoice_line_ids.analytic_distribution,
                         {f"{self.house_a.id},{self.project.id}": 100})
        self.assertCountEqual(self.read(bill)["tags"], tags)
        bill.action_post()
        # Each plan gets the whole amount.
        self.assertRecordValues(bill.invoice_line_ids.analytic_line_ids, [{
            self.house_a.plan_id._column_name(): self.house_a.id, self.project.plan_id._column_name(): self.project.id,
            "amount": -120.10}])
        self.send(self.draft(tags=[str(self.house_a.id), str(self.house_b.id)]), status=400)

    def test_payment_details_are_only_evidence(self):
        payment = {"payee": "Someone else", "iban": "AT611904300234573201", "bic": None, "reference": "RF18",
                   "remittance": None}
        banks = self.env["res.partner.bank"].search_count([])
        bill = self.create_bill(payment=payment)
        self.assertEqual(self.read(bill)["payment"], payment)
        self.assertEqual(self.env["res.partner.bank"].search_count([]), banks)
        self.assertFalse(bill.partner_bank_id or bill.payment_reference)
        self.assertIn("iban: AT611904300234573201", bill.billcraft_reviewed)

    def test_unusual_text_is_stored_or_refused(self):
        number = "R-ß/ü \\ % _ '\""
        self.assertEqual(self.read(self.create_bill(invoice_number=number))["invoice_number"], number)
        for number in ("a\0b", "\ud800", "", "x" * 300, 7, None):
            self.send(self.draft(invoice_number=number), status=400)
        for body in (b"", b"[]", b"{", b"[" * 100_000, b"\xff"):
            self.call("POST", "draft", data=body, status=400,
                      headers={"Content-Type": "application/json", "Idempotency-Key": "k"})

    # Edits in Odoo

    def test_edits_change_the_revision(self):
        bill = self.create_bill(**self.taxed(rate="13"), service_period={"from": "2026-11-01", "through": "2026-11-30"})
        contact = self.env["res.partner"].create({"name": "Contact", "parent_id": self.vendor.id})
        seen = {self.read(bill)["revision"]}

        def changed(expected, **values):
            bill.write(values)
            found = self.read(bill)
            self.assertNotIn(found["revision"], seen)
            seen.add(found["revision"])
            self.assertEqual({name: found[name] for name in expected}, expected)

        line = bill.invoice_line_ids
        changed({"invoice_number": "New"}, ref="New")
        changed({"due_date": "2027-01-31"}, invoice_date_due="2027-01-31")
        changed({"service_period": {"from": "2026-11-02", "through": "2026-11-30"}}, billcraft_service_from="2026-11-02")
        changed({"tags": [str(self.house_b.id)]},
                invoice_line_ids=[Command.update(line.id, {"analytic_distribution": {str(self.house_b.id): 100}})])
        # The reviewed tax summary no longer applies.
        changed({"total": self.money("50.00"), "subtotal": self.money("50.00"), "taxes": []},
                invoice_line_ids=[Command.update(line.id, {"price_unit": 50})])
        changed({"total": self.money("60.00"), "subtotal": self.money("50.00"), "taxes": [
            {"rate": "20", "taxable": self.money("50.00"), "amount": self.money("10.00")}]},
            invoice_line_ids=[Command.update(line.id, {"tax_ids": [Command.set(self.tax.ids)]})])
        changed({"vendor": str(self.partner_a.id)}, partner_id=self.partner_a.id)
        bill.button_cancel()
        changed({"state": "cancelled"}, narration="cancelled")
        revision = self.read(bill)["revision"]
        # A contact of the same vendor is not another vendor.
        bill.partner_id = self.partner_a
        self.assertEqual(self.read(bill)["revision"], revision)
        bill.partner_id = contact
        self.assertEqual(self.read(bill)["vendor"], str(self.vendor.id))

    def test_messages_and_uploads_do_not_change_the_bill(self):
        bill = self.create_bill()
        before = self.read(bill)
        bill.message_post(body="Hello")
        bill.activity_schedule("mail.mail_activity_data_todo", user_id=self.env.uid)
        attachment = self.upload(bill)["attachment"]
        found = self.read(bill)
        self.assertEqual(found, {**before, "attachments": [attachment]})
        stored = self.env["ir.attachment"].browse(int(attachment["id"]))
        self.assertRecordValues(stored, [{"public": False, "raw": b"%PDF-1.7 original", "name": "R 1.pdf",
                                          "mimetype": "application/pdf", "res_id": bill.id}])
        # New contents are another file.
        stored.raw = b"%PDF-1.7 replaced"
        self.assertEqual(self.read(bill)["attachments"], [])
        self.assertNotEqual(self.upload(bill)["attachment"]["id"], attachment["id"])

    def test_copies_do_not_belong_to_the_document(self):
        bill = self.create_bill(**self.taxed(rate="13"), payment={
            "payee": "A", "iban": None, "bic": None, "reference": None, "remittance": None})
        self.assertRecordValues(bill.copy(), [{
            "billcraft_document": False, "billcraft_payment": False, "billcraft_tax_summary": False}])

    def test_updates(self):
        draft = self.draft(posting_date="2026-12-05", tags=[str(self.house_a.id)], **self.taxed())
        bill = self.send(draft)
        account = bill.invoice_line_ids.account_id.copy()
        bill.invoice_line_ids.write({"account_id": account.id, "name": "Heating"})
        update = {**draft, **self.taxed(rate="13", net="106.28", amount="13.82"), "tags": [],
                  "posting_date": "2026-12-06", "due_date": "2026-12-16", "expected": {name: self.read(bill)[name] for name in ("id", "revision")}}
        self.assertEqual(self.send(update), bill)
        self.assertRecordValues(bill.invoice_line_ids, [{
            "account_id": account.id, "name": "Heating", "price_unit": 120.10, "tax_ids": [],
            "analytic_distribution": False}])
        found = self.read(bill)
        self.assertEqual((found["posting_date"], found["due_date"], found["taxes"][0]["rate"]),
                         ("2026-12-06", "2026-12-16", "13"))

    def accounts(self, count, company=None):
        return self.env["account.account"].create([{
            "name": self.new("Chosen"), "code": self.new("CH").replace("-", ""), "account_type": kind,
            "company_ids": [Command.set((company or self.company).ids)],
        } for kind in ("expense", "income", "expense_direct_cost")[:count]])

    def test_a_vendor_has_an_account_for_bills_and_one_for_credit_notes(self):
        costs, income = self.accounts(2)
        default = self.create_bill().invoice_line_ids.account_id
        self.vendor.billcraft_credit_account_id = income
        # Defaults of the account must not change the reviewed amounts.
        income.tax_ids = self.tax
        self.assertEqual(self.create_bill().invoice_line_ids.account_id, default)
        credit = self.create_credit()[1]
        self.assertEqual((credit.invoice_line_ids.account_id, credit.amount_total), (income, 120.10))
        self.assertFalse(credit.invoice_line_ids.tax_ids)
        self.vendor.billcraft_bill_account_id = costs
        bill = self.create_bill(**self.taxed())
        self.assertEqual((bill.invoice_line_ids.account_id, bill.invoice_line_ids.tax_ids), (costs, self.tax))
        self.assertEqual(self.create_credit()[1].invoice_line_ids.account_id, income)
        # Another company has its own accounts.
        self.assertFalse(self.vendor.with_company(self.other_company).billcraft_bill_account_id)
        with self.assertRaises(UserError):
            self.vendor.billcraft_bill_account_id = self.accounts(1, self.other_company)

    def test_an_archived_account_of_the_vendor_is_refused(self):
        self.vendor.billcraft_bill_account_id = account = self.accounts(1)
        draft = self.draft()
        bill = self.send(draft)
        account.active = False
        self.send(self.draft(), status=400)
        self.create_credit()
        # The line of this draft stays as it is, so the vendor's account does not matter.
        account.active = True
        bill.invoice_line_ids.account_id = other = self.accounts(1)
        account.active = False
        self.assertEqual(self.send({**draft, "due_date": "2026-12-20", "expected": self.expected(bill)}), bill)
        self.assertEqual(bill.invoice_line_ids.account_id, other)

    def expected(self, bill):
        return {name: self.read(bill)[name] for name in ("id", "revision")}

    def test_a_new_vendor_brings_its_account_unless_a_person_has_chosen_one(self):
        first, _income, second = self.accounts(3)
        other, plain = self.env["res.partner"].create([
            {"name": "Other", "is_company": True, "billcraft_bill_account_id": second.id},
            {"name": "Plain", "is_company": True}])
        default = self.create_bill(vendor=str(plain.id)).invoice_line_ids.account_id
        self.vendor.billcraft_bill_account_id = first
        # Nobody has reviewed the default taxes of an account.
        (first | default).tax_ids = self._tax(10)
        second.tax_ids = self._tax(7, price_include_override="tax_included")
        for amounts in ({}, self.taxed()):
            draft = self.draft(**amounts)
            bill = self.send(draft)
            taxes = bill.invoice_line_ids.tax_ids
            for vendor, account in ((other, second), (plain, default), (self.vendor, first)):
                self.send({**draft, "vendor": str(vendor.id), "expected": self.expected(bill)})
                self.assertEqual((bill.commercial_partner_id, bill.invoice_line_ids.account_id), (vendor, account))
                self.assertEqual((bill.invoice_line_ids.tax_ids, bill.amount_total), (taxes, 120.10))
            bill.invoice_line_ids.write({"account_id": second.id, "tax_ids": [Command.set(taxes.ids)]})
            # Without another vendor, a new setting changes nothing. Neither does an amount.
            self.send({**draft, "total": self.money("99.00"), "subtotal": None, "taxes": [], "expected": self.expected(bill)}
                      if not amounts else {**draft, "due_date": "2026-12-20", "expected": self.expected(bill)})
            self.assertEqual(bill.invoice_line_ids.account_id, second)
            self.send({**draft, "vendor": str(plain.id), "expected": self.expected(bill)})
            self.assertEqual(bill.invoice_line_ids.account_id, second)

    def test_the_contact_form_shows_the_accounts(self):
        accountant = self._user("accountant", "base.group_user", "base.group_partner_manager", "account.group_account_invoice")
        income = self.accounts(2)[1]
        with Form(self.vendor.with_user(accountant)) as form:
            form.billcraft_credit_account_id = income
        self.assertEqual(self.vendor.billcraft_credit_account_id, income)

    def create_credit(self, **changes):
        draft = self.draft(**{"credited_invoice": None, **changes})
        return draft, self.send(draft, name="credit_note")

    def test_a_credit_note_is_a_draft_refund_with_positive_amounts(self):
        draft, note = self.create_credit(tags=[str(self.house_a.id)], credited_invoice="R 1", **self.taxed())
        self.assertEqual((note.move_type, note.state, note.amount_total, note.invoice_line_ids.tax_ids),
                         ("in_refund", "draft", 120.10, self.tax))
        found = self.read(note)
        self.assertEqual({name: found[name] for name in ("kind", "credited_invoice", "tags", *self.taxed())},
                         {"kind": "credit_note", "credited_invoice": "R 1", "tags": draft["tags"], **self.taxed()})
        # Without a fitting tax, the reviewed taxes are kept as text.
        _, other = self.create_credit(**self.taxed(rate="13"))
        found = self.read(other)
        self.assertEqual({name: found[name] for name in self.taxed()}, self.taxed(rate="13"))
        other.action_post()
        self.assertEqual(self.read(other)["total"], self.money("120.10"))
        eur = self.env.ref("base.EUR")
        eur.active = True
        self.env["res.currency.rate"].create({"currency_id": eur.id, "name": "2026-01-02", "rate": 0.8731})
        _, foreign = self.create_credit(total=self.money("12.34", "EUR"))
        self.assertEqual((foreign.currency_id, self.read(foreign)["total"]), (eur, self.money("12.34", "EUR")))

    def test_the_credited_bill_is_only_named(self):
        bill = self.posted_bill("100.00")
        draft, note = self.create_credit(total=self.money("30.00"), credited_invoice=bill.ref)
        # Odoo would reconcile a linked bill as soon as someone posts the credit note.
        self.assertEqual((note.billcraft_credited_invoice, note.reversed_entry_id.id), (bill.ref, False))
        note.action_post()
        self.assertEqual(self.settled(bill), ("100.00", "0.00"))
        self.assertEqual(self.settled(note), ("30.00", "0.00"))
        self.payable(bill | note).reconcile()
        self.assertEqual((self.settled(bill), self.settled(note)), (("70.00", "30.00"), ("0.00", "30.00")))

    def test_a_credit_note_made_in_odoo_names_the_bill_that_it_reverses(self):
        bill = self.posted_bill("100.00")
        wizard = self.env["account.move.reversal"].with_context(active_model="account.move", active_ids=bill.ids).create(
            {"journal_id": bill.journal_id.id})
        note = self.env["account.move"].browse(wizard.refund_moves()["res_id"])
        found = self.read(note)
        self.assertEqual((found["kind"], found["credited_invoice"], found["total"]),
                         ("credit_note", bill.ref, self.money("100.00")))

    def test_edits_of_a_credit_note_change_its_revision(self):
        draft, note = self.create_credit(credited_invoice="R 1")
        before = self.read(note)["revision"]
        note.billcraft_credited_invoice = "R 2"
        found = self.read(note)
        self.assertNotEqual(found["revision"], before)
        self.assertEqual(found["credited_invoice"], "R 2")
        expected = {"id": str(note.id), "revision": before}
        self.send({**draft, "expected": expected}, name="credit_note", status=409)
        expected["revision"] = found["revision"]
        self.send({**draft, "expected": expected}, status=409)
        self.send({**draft, "expected": expected, "credited_invoice": None}, name="credit_note")
        self.assertFalse(note.billcraft_credited_invoice)

    def test_a_bill_keeps_the_revision_of_older_versions(self):
        found = self.read(self.create_bill())
        old = {name: value for name, value in found.items()
               if name not in ("kind", "credited_invoice", "revision", "url", "attachments")}
        self.assertEqual(found["revision"], hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest())

    def update(self, bill, draft, status=200, **changes):
        """Sends the draft again, as BillCraft does after it has read the bill."""
        found = self.read(bill)
        expected = {name: found[name] for name in ("id", "revision")}
        self.send({**draft, "invoice_number": self.new("R"), "expected": expected, **changes}, status=status)
        return self.read(bill)

    def test_split_lines_are_kept(self):
        draft = self.draft(tags=[str(self.house_a.id)], **self.taxed(rate="13"))
        bill = self.send(draft)
        line = bill.invoice_line_ids
        bill.invoice_line_ids = [
            Command.update(line.id, {"price_unit": 100, "name": "Heating"}),
            Command.create({"name": "Water", "price_unit": 20.10, "tax_ids": [],
                            "analytic_distribution": {str(self.house_a.id): 100}}),
            Command.create({"display_type": "line_note", "name": "Checked"})]
        lines = bill.invoice_line_ids
        found = self.update(bill, draft, due_date="2026-12-20")
        self.assertEqual((bill.invoice_line_ids, found["due_date"]), (lines, "2026-12-20"))
        self.assertEqual(lines.mapped("name"), ["Heating", "Water", "Checked"])
        self.update(bill, draft, total=self.money("120.11"), subtotal=None, taxes=[], status=409)
        self.update(bill, draft, tags=[], status=409)
        self.update(bill, draft, **self.taxed(net="100.00", amount="20.10"), status=409)
        self.assertEqual(bill.invoice_line_ids, lines)

    def test_customized_distributions_are_kept(self):
        draft = self.draft(tags=[str(self.house_a.id), str(self.project.id)])
        bill = self.send(draft)
        line = bill.invoice_line_ids
        shares = {str(self.house_a.id): 60, f"{self.house_a.id},{self.project.id}": 40}
        line.analytic_distribution = shares
        self.update(bill, draft)
        self.update(bill, draft, total=self.money("99.00"))
        self.assertEqual((line.analytic_distribution, bill.amount_total), (shares, 99))
        self.update(bill, draft, tags=[str(self.house_b.id)], status=409)
        # The same accounts with 100% each, in Odoo's other notation, are no customization.
        line.analytic_distribution = {str(self.house_a.id): 100, str(self.project.id): 100}
        self.update(bill, draft, tags=[str(self.house_b.id)])
        self.assertEqual(line.analytic_distribution, {str(self.house_b.id): 100})

    def test_a_chosen_tax_is_kept(self):
        draft = self.draft(**self.taxed())
        ambiguous = self._tax(20, description="Not deductible")
        bill = self.send(draft)
        self.assertFalse(bill.invoice_line_ids.tax_ids)
        bill.invoice_line_ids.write({"price_unit": 100.08, "tax_ids": [Command.set(ambiguous.ids)]})
        self.update(bill, draft, tags=[str(self.house_a.id)])
        self.assertEqual((bill.invoice_line_ids.tax_ids, bill.amount_total), (ambiguous, 120.10))
        self.update(bill, draft, total=self.money("99.00"), subtotal=None, taxes=[], status=409)

    def test_a_new_vendor_gets_its_own_tax(self):
        position = self._position_without_tax()
        abroad, neighbour = self.env["res.partner"].create([
            {"name": "Abroad", "is_company": True, "property_account_position_id": position.id},
            {"name": "Neighbour", "is_company": True}])
        draft = self.draft(**self.taxed())
        bill = self.send(draft)
        self.update(bill, draft, vendor=str(neighbour.id))
        self.assertEqual(bill.invoice_line_ids.tax_ids, self.tax)
        found = self.update(bill, draft, vendor=str(abroad.id))
        self.assertFalse(bill.invoice_line_ids.tax_ids)
        self.assertEqual({name: found[name] for name in ("total", "subtotal", "taxes")}, self.taxed())
        found = self.update(bill, draft)
        self.assertEqual((bill.invoice_line_ids.tax_ids, found["taxes"]), (self.tax, self.taxed()["taxes"]))
        # A person's choice is not replaced.
        bill.invoice_line_ids.tax_ids = self._tax(20, description="Not deductible")
        self.update(bill, draft, vendor=str(abroad.id), status=409)

    def test_the_accounting_date_follows_the_invoice_date_until_a_person_changes_it(self):
        draft = self.draft(invoice_date="2026-10-01", due_date="2026-12-30")
        bill = self.send(draft)
        self.assertEqual(self.update(bill, draft, invoice_date="2026-11-03")["posting_date"], "2026-11-03")
        bill.date = "2026-11-20"
        self.assertEqual(self.update(bill, draft, invoice_date="2026-11-05")["posting_date"], "2026-11-20")
        found = self.update(bill, draft, invoice_date="2026-11-06", posting_date="2026-11-07")
        self.assertEqual(found["posting_date"], "2026-11-07")

    def test_a_service_period_cannot_end_before_it_starts(self):
        bill = self.create_bill()
        with self.assertRaises(ValidationError):
            bill.write({"billcraft_service_from": "2026-12-02", "billcraft_service_through": "2026-12-01"})

    def test_a_negative_tax_has_no_rate(self):
        bill = self.create_bill(total=self.money("95.00"))
        bill.invoice_line_ids.write({"price_unit": 100, "tax_ids": [Command.set(self._tax(-5).ids)]})
        self.assertEqual(self.read(bill)["taxes"], [
            {"rate": None, "taxable": self.money("100.00"), "amount": self.money("-5.00")}])

    def test_chosen_payment_terms_dates_and_contacts_are_kept(self):
        draft = self.draft()
        bill = self.send(draft)
        contact = self.env["res.partner"].create({"name": "Contact", "parent_id": self.vendor.id})
        bill.write({"partner_id": contact.id, "invoice_payment_term_id": self.pay_terms_b.id, "date": "2026-12-07"})
        self.assertEqual(len(bill.line_ids.filtered(lambda line: line.display_type == "payment_term")), 2)
        due = self.read(bill)["due_date"]
        for due_date in (due, None):
            found = self.update(bill, draft, due_date=due_date)
            self.assertEqual((found["due_date"], found["posting_date"]), (due, "2026-12-07"))
            self.assertEqual((bill.partner_id, bill.invoice_payment_term_id), (contact, self.pay_terms_b))
        self.update(bill, draft, due_date="2026-12-24", status=409)
        self.update(bill, draft, due_date=due, invoice_date="2026-11-01", status=409)

    def test_reviewed_taxes_end_with_the_draft_or_vendor(self):
        reviewed = self.taxed(rate="13")
        odoo = {"subtotal": reviewed["total"], "taxes": []}
        for change in (lambda bill: bill.action_post(), lambda bill: bill.button_cancel(),
                       lambda bill: bill.write({"partner_id": self.partner_a.id})):
            bill = self.create_bill(**reviewed)
            self.assertEqual(self.read(bill)["taxes"], reviewed["taxes"])
            change(bill)
            found = self.read(bill)
            self.assertEqual({name: found[name] for name in odoo}, odoo)
            # A person can still see them.
            self.assertIn("Tax: rate 13", bill.billcraft_reviewed)

    def taxes_of(self, *taxes, currency=None, amounts=(100,), move_type="in_invoice"):
        bill = self.env["account.move"].create({
            "move_type": move_type, "partner_id": self.vendor.id, "invoice_date": "2026-12-01",
            "currency_id": (currency or self.usd).id, "invoice_line_ids": [
                Command.create({"price_unit": amount, "tax_ids": [Command.set([tax.id for tax in taxes])]})
                for amount in amounts]})
        self.env.flush_all()
        found = self.read(bill)["taxes"]
        return bill, [(tax["rate"], tax["taxable"] and tax["taxable"]["amount"], tax["amount"]["amount"]) for tax in found]

    def test_recorded_taxes(self):
        first = self._tax(10, include_base_amount=True, sequence=1)
        second, separate = self._tax(20, sequence=2), self._tax(5, sequence=3, is_base_affected=False)
        group = self.env["account.tax"].create({
            "name": "Group", "amount_type": "group", "type_tax_use": "purchase",
            "children_tax_ids": [Command.set((self._tax(7, sequence=1, include_base_amount=True) + self._tax(3, sequence=2)).ids)]})
        parts = [Command.create({"repartition_type": "base", "document_type": kind}) for kind in ("invoice", "refund")]
        split = self._tax(8, repartition_line_ids=[*parts, *[
            Command.create({"repartition_type": "tax", "document_type": kind, "factor_percent": share, "account_id": account})
            for kind in ("invoice", "refund")
            for share, account in ((40, self.company_data["default_account_tax_purchase"].id), (60, False))]])
        reverse = self._tax(20, name="Reverse", repartition_line_ids=[*parts, *[
            Command.create({"repartition_type": "tax", "document_type": kind, "factor_percent": share})
            for kind in ("invoice", "refund") for share in (100, -100)]])
        eur = self.env.ref("base.EUR")
        eur.active = True
        eur.rate_ids.unlink()
        self.env["res.currency.rate"].create({"currency_id": eur.id, "name": "2026-01-01", "rate": 0.8731})
        for currency in (self.usd, eur):
            for taxes, expected in [
                ((first, second, separate), [("10", "100.00", "10.00"), ("20", "110.00", "22.00"), ("5", "100.00", "5.00")]),
                ((group,), [("7", "100.00", "7.00"), ("3", "107.00", "3.21")]),
                ((split,), [("8", "100.00", "8.00")]),
                ((reverse,), [(None, "100.00", "0.00")]),
                ((self._tax(0),), [("0", "100.00", "0.00")]),
            ]:
                for move_type in ("in_invoice", "in_refund"):
                    with self.subTest(currency=currency.name, taxes=[tax.name for tax in taxes], move_type=move_type):
                        self.assertEqual(self.taxes_of(*taxes, currency=currency, move_type=move_type)[1], expected)
        # Several lines, with amounts that are rounded in both currencies.
        for currency in (self.usd, eur):
            self.assertEqual(self.taxes_of(self.tax, currency=currency, amounts=(33.33, 0.07, 1.11))[1],
                             [("20", "34.51", "6.90")])

    def test_a_changed_tax_does_not_change_recorded_amounts(self):
        tax = self._tax(20, name="Changing")
        bill, found = self.taxes_of(tax)
        self.assertEqual(found, [("20", "100.00", "20.00")])
        tax.amount = 25
        [found] = self.read(bill)["taxes"]
        self.assertEqual((found["rate"], found["taxable"]["amount"], found["amount"]["amount"]), (None, "100.00", "20.00"))

    def test_a_deleted_bill_is_missing_and_its_key_keeps_the_reply(self):
        draft, headers = self.draft(), {"Idempotency-Key": self.new("key")}
        first = self.call("POST", "draft", json=draft, headers=headers)
        bill = self.env["account.move"].browse(int(first["invoice"]["id"]))
        self.upload(bill)
        bill.unlink()
        self.assertIsNone(self.read(bill))
        self.assertEqual(self.call("POST", "draft", json=draft, headers=headers), first)
        self.assertNotEqual(self.send(draft), bill)

    # Access

    def test_the_service_account_cannot_post_or_pay(self):
        bill, note = (found.with_user(self.service) for found in (self.create_bill(), self.create_credit()[1]))
        for draft in (bill, note):
            with self.assertRaises(AccessError):
                draft.action_post()
        for operation in ("read", "create"):
            self.assertFalse(self.env["account.payment"].with_user(self.service).has_access(operation))
        invoice = self.init_invoice("out_invoice", amounts=[10])
        self.assertFalse(invoice.with_user(self.service).has_access("read"))
        self.assertFalse(self.env["billcraft.request"].with_user(self.service).has_access("read"))
        self.assertFalse(self.vendor.with_user(self.service).has_access("write"))
        self.assertEqual(bill.sudo().state, "draft")

    def test_the_service_account_only_writes_drafts_through_other_apis(self):
        for bill in (self.create_bill(), self.create_credit()[1]):
            with self.subTest(move_type=bill.move_type):
                self.check_drafts_only(bill.with_user(self.service))

    def check_drafts_only(self, bill):
        Move = self.env["account.move"].with_user(self.service)
        values = {"move_type": bill.move_type, "partner_id": self.vendor.id}
        for write in (lambda: bill.write({"state": "posted"}), lambda: bill.write({"state": "cancel"}),
                      lambda: Move.create({**values, "state": "cancel"}), lambda: Move.create({**values, "state": "posted"})):
            with self.assertRaises(UserError):
                write()
        bill.write({"ref": "changed"})
        bill.sudo(False).with_user(self.env.user).action_post()
        for write in (lambda: bill.write({"ref": "late"}), lambda: bill.write({"state": "draft"}),
                      lambda: bill.invoice_line_ids.write({"name": "late"})):
            with self.assertRaises(AccessError):
                write()

    def test_the_service_account_cannot_schedule_posting(self):
        bill = self.create_bill().with_user(self.service)
        Move = self.env["account.move"].with_user(self.service)
        values = {"move_type": "in_invoice", "partner_id": self.vendor.id, "invoice_date": "2026-12-01"}
        for write in (lambda: bill.write({"auto_post": "at_date"}), lambda: bill.copy({"auto_post": "at_date", "invoice_date": "2026-12-01"}),
                      lambda: Move.create({**values, "auto_post": "monthly"}),
                      lambda: Move.with_context(default_auto_post="at_date").create(values),
                      lambda: Move.with_context(default_state="posted").create(values)):
            with self.assertRaises(AccessError):
                write()
        self.assertTrue(Move.create(values))
        # A person can do it, and BillCraft can still update that draft.
        draft = self.draft()
        bill = self.send(draft)
        bill.auto_post = "at_date"
        self.update(bill, draft)
        self.assertEqual(bill.auto_post, "at_date")

    def test_the_service_account_cannot_move_lines(self):
        source, target, posted = (self.create_bill() for _ in range(3))
        posted.action_post()
        line = source.invoice_line_ids.with_user(self.service)
        for bill in (target, posted):
            for write in (lambda: line.write({"move_id": bill.id}),
                          lambda: bill.with_user(self.service).write({"invoice_line_ids": [Command.link(line.id)]})):
                # Odoo's own check for posted bills can come first.
                with self.assertRaises(UserError):
                    write()
        for create in (lambda: line.create({"move_id": posted.id, "name": "late", "price_unit": 0}),
                       lambda: line.copy({"move_id": posted.id})):
            with self.assertRaises(AccessError):
                create()
        self.assertEqual((line.move_id, len(posted.invoice_line_ids)), (source, 1))

    def test_accounts_without_rights(self):
        bill = self.create_bill()
        employee = self._key(self._user("employee", "base.group_user"))
        reader = self._key(self._user("reader", "base.group_user", "account.group_account_readonly"))
        company = {"company": str(self.company.id)}
        self.read(bill, key=reader)
        self.send(self.draft(), key=reader, status=403)
        self.upload(bill, key=reader, status=403)
        self.assertEqual(self.call("GET", "health", params=company, key=reader)["state"], "degraded")
        for name, params in [("invoice", {"id": str(bill.id)}), ("search", {"kind": "tag_target", "text": ""}),
                             ("invoices", {"document": "a", "invoice_number": "b"}), ("draft_result", {"document": "a"})]:
            self.call("GET", name, params={**company, **params}, key=employee, status=403,
                      headers={"Idempotency-Key": "k"})

    def test_the_setup_lists_companies_and_explains_a_refused_one(self):
        self.assertEqual(self.call("GET", "companies")["companies"], [
            {"id": str(self.company.id), "name": self.company.name}])
        self.call("GET", "companies", headers={"Authorization": None}, status=401)
        for company in (str(self.other_company.id), self.company.name, "999999"):
            self.assertEqual(self.call("GET", "health", params={"company": company}, status=403)["code"], "company")
        employee = self._key(self._user("without_rights", "base.group_user"))
        refused = self.call("GET", "invoice", params={"company": str(self.company.id), "id": "1"}, key=employee, status=403)
        self.assertNotIn("code", refused)

    def test_the_key_of_the_service_account_can_last_a_year(self):
        self.assertEqual(self.env.ref("billcraft_connector.group_connector").api_key_duration, 365)

    def test_the_expiry_of_the_key_in_the_request_is_reported(self):
        params = {"company": str(self.company.id)}
        self.assertIsNone(self.call("GET", "health", params=params)["credential_expires_at"])
        Keys = self.env["res.users.apikeys"].with_user(self.service).sudo()
        for days in (20, 40):
            expires = fields.Datetime.now() + timedelta(days=days)
            key = Keys._generate("rpc", "test", expires)
            # The scheme can have any case and more than one space.
            for scheme in ("Bearer ", "bearer  "):
                found = self.call("GET", "health", params=params, headers={"Authorization": scheme + key})
                self.assertEqual(found["credential_expires_at"], expires.strftime("%Y-%m-%dT%H:%M:%SZ"))

    def test_a_browser_session_is_not_enough(self):
        company = {"company": str(self.company.id)}
        self.call("GET", "health", params=company, headers={"Authorization": None}, status=401)
        self.call("GET", "health", params=company, headers={"Authorization": "Bearer wrong"}, status=401)
        self.authenticate("billcraft", "billcraft-password")
        # What a browser sends for a page of Odoo itself, which auth="bearer" accepts without a key.
        same_origin = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "same-origin",
                       "Sec-Fetch-User": "?1"}
        for headers in ({}, same_origin, {**same_origin, "Sec-Fetch-Site": "cross-site"}):
            headers = {"Authorization": None, "Idempotency-Key": "k", **headers}
            self.call("GET", "health", params=company, headers=headers, status=401)
            self.call("POST", "draft", json=self.draft(), headers=headers, status=401)
        self.assertFalse(self.env["account.move"].search([("billcraft_document", "!=", False)]))

    def test_companies_are_separate(self):
        bill = self.create_bill()
        # Even an account of both companies sees only the requested one.
        both = self._user("both", "billcraft_connector.group_connector")
        both.company_ids = self.company | self.other_company
        options = {"key": self._key(both)}
        other = {"company": str(self.other_company.id)}
        find = {"document": bill.billcraft_document, "invoice_number": bill.ref}
        self.assertEqual(self.read(bill, **options)["id"], str(bill.id))
        self.assertIsNone(self.call("GET", "invoice", params={**other, "id": str(bill.id)}, **options)["invoice"])
        self.assertEqual(self.call("GET", "invoices", params={**other, **find}, **options), {"matches": []})
        own_vendor = self.env["res.partner"].create({"name": "Own", "is_company": True, "company_id": self.company.id})
        own_tag = self.house_a.copy({"company_id": self.company.id})
        for changes in ({"vendor": str(own_vendor.id)}, {"tags": [str(own_tag.id)]}):
            self.send(self.draft(**changes))
            self.send(self.draft(**other, **changes), status=400, **options)
        # The same document can exist once in each company.
        self.assertEqual(self.send(self.draft(**other, document=bill.billcraft_document), **options).company_id,
                         self.other_company)
        self.call("GET", "invoice", params={**other, "id": str(bill.id)}, status=403)

    def test_record_rules_apply(self):
        bill = self.create_bill()
        document, number, invoice = bill.billcraft_document, bill.ref, self.read(bill)
        # Without a group, this restricts everyone.
        self.env["ir.access"].create({
            "name": "Hidden", "model_id": self.env.ref("account.model_account_move").id,
            "operation": "crud", "domain": [("ref", "!=", bill.ref)]})
        self.read(bill, status=403)
        company = {"company": str(self.company.id)}
        for params, status in [
            ({"document": document, "invoice_number": "other"}, 403), ({"document": "other", "invoice_number": number}, 403),
            ({"document": "other", "invoice_number": number, "vendor": str(self.partner_a.id)}, 200),
            # Only contains the number, so it is no match that could be missing.
            ({"document": "other", "invoice_number": number[:-1]}, 200),
        ]:
            self.call("GET", "invoices", params={**company, **params}, status=status)
        self.call("GET", "invoice", params={**company, "id": "999999999"})
        self.send({**self.draft(document=document), "expected": {name: invoice[name] for name in ("id", "revision")}},
                  status=403)
        with mute_logger("odoo.sql_db"):
            self.send(self.draft(document=document), status=409)

    # Search

    def test_vendor_search(self):
        contact = self.env["res.partner"].create({"name": "Zyx contact", "parent_id": self.vendor.id})
        person, company = self.env["res.partner"].create([
            {"name": "Zyx person"}, {"name": "Zyx_company", "is_company": True, "vat": "XX%12_34"}])

        def search(text):
            params = {"company": str(self.company.id), "kind": "vendor", "text": text}
            return [int(item["id"]) for item in self.call("GET", "search", params=params)["items"]]

        self.assertEqual(search("zYX"), [person.id, company.id])
        self.assertEqual(search("zyx_company"), [company.id])
        self.assertEqual(search("zyx_"), [company.id])
        self.assertEqual(search("%12_"), [company.id])
        self.assertEqual(search("\\"), [])
        self.send(self.draft(vendor=str(contact.id)), status=400)
        person.active = False
        self.assertEqual(search("zyx"), [company.id])

    def test_the_closest_records_come_first_and_survive_a_rename(self):
        Partner = self.env["res.partner"]
        others = Partner.create([{"name": f"A{number:02} Close Ltd", "is_company": True} for number in range(30)])
        numbered, start, exact = Partner.create([
            {"name": "Zed", "vat": "Close Ltd", "is_company": True},
            {"name": "Close Ltd & Sons", "is_company": True}, {"name": "Close Ltd", "is_company": True}])

        def search(status=200, **cursor):
            params = {"company": str(self.company.id), "kind": "vendor", "text": "close ltd", **cursor}
            reply = self.call("GET", "search", params=params, status=status)
            return [int(item["id"]) for item in reply.get("items", [])], reply.get("next_cursor")

        first, cursor = search()
        self.assertEqual(first, [exact.id, numbered.id, start.id, *others[:22].ids])
        others[0].name, others[29].name = "ZZ Close Ltd", "Close Ltd"
        last, end = search(cursor=cursor)
        self.assertEqual((last, end), ([others[29].id, *others[22:29].ids], None))
        shown = ",".join(map(str, first))
        for invalid in ("x", "0", "0,x", "0,1", f"x,{shown}", f"{first[0]},{shown}", "1" * 2049):
            search(status=400, cursor=invalid)

    def test_the_order_holds_for_four_pages_with_the_longest_ids(self):
        # Rolled back with the test.
        self.env.cr.execute("ALTER SEQUENCE res_partner_id_seq RESTART WITH 2000000000")
        Partner = self.env["res.partner"]
        weak = Partner.create([{"name": f"A{number:03} Rank Ltd", "is_company": True} for number in range(100)])
        start = Partner.create([{"name": f"Rank Ltd {number:02}", "is_company": True} for number in range(26)])
        exact = Partner.create([{"name": "Rank Ltd", "is_company": True} for _ in range(26)])
        pages, cursors, cursor = [], [], {}
        while True:
            params = {"company": str(self.company.id), "kind": "vendor", "text": "rank ltd", **cursor}
            reply = self.call("GET", "search", params=params)
            pages.append([int(item["id"]) for item in reply["items"]])
            if len(pages) == 4:
                # Behind the ranked pages, a rename changes nothing either.
                exact[0].name, weak[99].name = "ZZ Rank Ltd", "Rank Ltd"
            if not reply["next_cursor"]:
                break
            cursor = {"cursor": reply["next_cursor"]}
            cursors.append(len(reply["next_cursor"]))
        self.assertEqual(sum(pages, []), [*exact.ids, *start.ids, *weak.ids])
        self.assertEqual((len(pages), max(cursors)), (7, 1110))

    def test_a_due_date_from_before_the_upgrade_is_kept_once(self):
        draft = self.draft()
        bill = self.send(draft)
        # As after an upgrade from 18.0.1.0.0, which had no such field.
        bill.billcraft_due_date = False
        self.assertEqual(self.update(bill, draft, due_date=None)["due_date"], "2026-12-15")
        self.assertEqual(self.update(bill, draft)["due_date"], "2026-12-15")
        self.assertIsNone(self.update(bill, draft, due_date=None)["due_date"])

    def test_a_removed_due_date_is_cleared(self):
        draft = self.draft()
        bill = self.send(draft)
        self.assertIsNone(self.update(bill, draft, due_date=None)["due_date"])
        # A date that a person has entered since then stays.
        bill.invoice_date_due = "2026-12-20"
        self.assertEqual(self.update(bill, draft, due_date=None)["due_date"], "2026-12-20")
        # As for a new bill, the vendor's payment term applies.
        self.update(bill, draft)
        self.vendor.property_supplier_payment_term_id = self.env.ref("account.account_payment_term_30days")
        self.assertEqual(self.update(bill, draft, due_date=None)["due_date"], "2026-12-31")

    def test_bills_of_a_contact_belong_to_the_vendor(self):
        contact = self.env["res.partner"].create({"name": "Contact", "parent_id": self.vendor.id})
        bill = self.init_invoice("in_invoice", partner=contact, invoice_date="2026-12-01", amounts=[10], post=True)
        bill.ref = " r-CONTACT "
        params = {"company": str(self.company.id), "document": "none", "invoice_number": "R-contact"}
        for vendor, expected in ((self.vendor, [bill.id]), (contact, []), (self.partner_a, [])):
            matches = self.call("GET", "invoices", params={**params, "vendor": str(vendor.id)})["matches"]
            self.assertEqual([int(match["invoice"]["id"]) for match in matches], expected)
        [match] = self.call("GET", "invoices", params=params)["matches"]
        self.assertEqual((match["basis"], match["invoice"]["vendor"], match["invoice"]["state"]),
                         ("invoice_number", str(self.vendor.id), "posted"))

    def test_numbers_are_compared_exactly(self):
        bill = self.create_bill()
        params = {"company": str(self.company.id), "document": "none"}

        def find(number):
            matches = self.call("GET", "invoices", params={**params, "invoice_number": number})["matches"]
            return [int(match["invoice"]["id"]) for match in matches]

        bill.ref = "\u2003RÄ-5\u202f\v"
        self.assertEqual(find("rä-5"), [bill.id])
        self.assertEqual(find("\u3000Rä-5\t"), [bill.id])
        self.assertEqual(find("ä-5"), [])

    def test_at_most_50_matches(self):
        first = self.create_bill()
        # Newer bills that only contain the number do not count.
        self.env["account.move"].create([
            {"move_type": "in_invoice", "partner_id": self.vendor.id, "ref": f"{first.ref}-{number}"}
            for number in range(60)])
        for _ in range(51):
            first.copy({"ref": first.ref})
        params = {"company": str(self.company.id), "document": first.billcraft_document, "invoice_number": first.ref}
        matches = self.call("GET", "invoices", params=params)["matches"]
        self.assertEqual((len(matches), matches[0]["invoice"]["id"]), (50, str(first.id)))
        self.assertEqual({match["basis"] for match in matches[1:]}, {"invoice_number"})

    def test_links(self):
        bill = self.create_bill()
        self.assertIsNone(self.read(bill)["url"])
        proxy = {"X-Forwarded-Host": "erp.example.com", "X-Forwarded-Proto": "https"}
        with patch.dict(config.options, proxy_mode=True):
            url = self.read(bill, headers=proxy)["url"]
        self.assertTrue(url.startswith("https://erp.example.com/"), url)
        self.authenticate(self.env.user.login, self.env.user.login)
        opened = self.url_open(url.removeprefix("https://erp.example.com"), allow_redirects=False)
        self.assertEqual(opened.status_code, 303)
        self.assertIn(str(bill.id), opened.headers["Location"])

    # Failures

    def test_an_original_that_was_not_stored_fails(self):
        bill = self.create_bill()
        content = b"%PDF-1.7 " + self.new("lost").encode()
        original_open = open

        def failing_open(path, mode="r", *args, **kwargs):
            if "/filestore/" in str(path) and mode == "wb":
                raise OSError("No space left on device")
            return original_open(path, mode, *args, **kwargs)

        with patch("builtins.open", failing_open), mute_logger("odoo.http"):
            self.upload(bill, content, status=500)
        self.assertEqual(self.read(bill)["attachments"], [])
        self.assertFalse(self.env["billcraft.request"].search([
            ("operation", "=", "original"), ("document", "=", bill.billcraft_document)]))
        self.upload(bill, content)

    def test_rewriting_an_original_keeps_its_digest(self):
        bill = self.create_bill()
        found = self.upload(bill)["attachment"]
        file = self.env["ir.attachment"].browse(int(found["id"]))
        file.raw = file.raw
        self.env["ir.config_parameter"].set_str("ir_attachment.location", "db")
        file._migrate()
        self.assertTrue(file.db_datas)
        self.assertEqual(self.read(bill)["attachments"], [found])
        file.raw = b"%PDF-1.7 other"
        self.assertEqual(self.read(bill)["attachments"], [])

    def test_errors_after_the_commit_are_server_errors(self):
        draft, headers = self.draft(), {"Idempotency-Key": self.new("key")}
        commit = TestCursor.commit

        def commit_and_fail(cursor):
            # Like a hook of another module in Odoo's `postcommit`, which test cursors do not run.
            commit(cursor)
            raise UserError("The bill is saved, but the hook failed.")

        with patch.object(TestCursor, "commit", commit_and_fail), mute_logger("odoo.http"):
            self.call("POST", "draft", json=draft, headers=headers, status=500)
        params = {"company": draft["company"], "document": draft["document"]}
        self.assertTrue(self.call("GET", "draft_result", params=params, headers=headers)["invoice"])

    def test_failures_keep_nothing_and_reveal_nothing(self):
        draft, moves = self.draft(), type(self.env["account.move"])
        key = {"Idempotency-Key": "failing"}
        with patch.object(moves, "_billcraft_snapshot", side_effect=RuntimeError("secret")), \
                mute_logger("odoo.http"):
            reply = self.call("POST", "draft", json=draft, headers=key, status=500)
        self.assertNotIn("secret", str(reply))
        self.assertFalse(self.env["account.move"].search([("billcraft_document", "=", draft["document"])]))
        self.assertFalse(self.env["billcraft.request"].search([("key", "=", "failing")]))
        self.call("POST", "draft", json=draft, headers=key)

    def test_odoo_checks_are_client_errors(self):
        self.env["account.journal"].search([("type", "=", "purchase")]).active = False
        with mute_logger("odoo.http"):
            self.send(self.draft(), status=400)

    def test_large_uploads_ignore_the_general_limit(self):
        self.env["ir.config_parameter"].set_int("web.max_file_upload_size", 1000)
        self.upload(self.create_bill(), b"%PDF" + bytes(5000))

    def test_serialization_failures_are_retried(self):
        """A serialization failure reaches Odoo, which repeats the request with the same body."""
        original, attempts = type(self.env["billcraft.request"])._once, []

        def once(records, *args):
            attempts.append(args)
            if len(attempts) == 1:
                records.env.cr.execute("DO $$ BEGIN RAISE serialization_failure; END $$", log_exceptions=False)
            return original(records, *args)

        with patch.object(type(self.env["billcraft.request"]), "_once", once), \
                patch("odoo.http.retrying.time.sleep"):
            self.create_bill()
            self.assertEqual(len(attempts), 2)
