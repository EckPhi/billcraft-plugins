"""Change notifications to BillCraft, against the stand-in server of the routing tests."""
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import HttpCase, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

# Not the classes themselves, because Odoo would run their tests again.
from . import test_connector, test_routing

BOOKED = "2026-12-11"


@tagged("post_install", "-at_install")
class TestChanges(AccountTestInvoicingCommon, HttpCase):
    for _name in ("_user", "_key", "_tax", "new"):
        locals()[_name] = test_connector.TestConnector.__dict__[_name]
    for _name in ("call", "money", "draft", "send", "create_bill", "bank_journal", "posted_bill", "payable", "pay",
                  "outstanding", "book", "book_each", "credit"):
        locals()[_name] = getattr(test_connector.TestConnector, _name)
    del _name
    values = test_routing.TestRouting.values

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.count = 0
        cls.company = cls.env.company
        cls.other_company = cls.setup_other_company()["company"]
        cls.key = cls._key(cls._user("billcraft", "billcraft_connector.group_connector"))
        cls.vendor = cls.env["res.partner"].create({"name": "Vendor", "is_company": True})

    def setUp(self):
        super().setUp()
        test_routing.start_billcraft(self)

    def notify(self, **values):
        return self.env["billcraft.routing"].create({
            "company_id": self.company.id, "notify": True, "address": self.address, "credential": "bc_test", **values})

    def rows(self):
        self.env.cr.flush()
        return self.env["billcraft.change"].sudo().search([])

    def changed(self, action):
        """The bookings and bills that an action reports."""
        self.rows().unlink()
        action()
        rows = self.rows()
        return ({(row.journal_number, str(row.booking_date)) for row in rows if row.journal_number},
                set(rows.mapped("bill_number")) - {0})

    def run_cron(self):
        self.env.cr.flush()
        self.env["billcraft.change"]._cron_notify()
        return self.billcraft.changes

    def pause_over(self, routing):
        routing.notified_at = fields.Datetime.now() - timedelta(minutes=6)

    def match(self, statement, lines):
        _, suspense, _ = statement._seek_for_lines()
        suspense.account_id = lines.account_id
        (lines | suspense).reconcile()

    def test_nothing_is_stored_while_the_setting_is_off(self):
        journal = self.bank_journal()
        for values in ({"enabled": True, "notify": False}, {"company_id": self.other_company.id}):
            routing = self.notify(**values)
            self.book(journal, BOOKED, -10, self.payable(self.posted_bill("10.00")))
            self.assertFalse(self.rows())
            routing.unlink()
        self.book(journal, BOOKED, -10)
        self.assertFalse(self.rows())

    def test_a_match_of_a_credit_note_also_changes_the_bill_of_its_booking(self):
        self.notify()
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        note = self.credit(bill, 30)
        self.book_each(journal, -70, bill | note)
        line = self.payable(note)
        own = (line.matched_debit_ids.debit_move_id | line.matched_credit_ids.credit_move_id)
        _, bills = self.changed(line.remove_move_reconcile)
        self.assertEqual(bills, {bill.id, note.id})
        _, bills = self.changed((line | own).reconcile)
        self.assertEqual(bills, {bill.id, note.id})
        _, bills = self.changed(note.button_draft)
        self.assertEqual(bills, {bill.id, note.id})

    def test_bookings_and_matches_are_reported(self):
        self.notify()
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        booked = {(journal.id, BOOKED)}
        statements = []
        self.assertEqual(
            self.changed(lambda: statements.append(self.book(journal, BOOKED, -100))), (booked, set()))
        [statement] = statements
        self.assertEqual(self.changed(lambda: self.match(statement, self.payable(bill))), (booked, {bill.id}))
        self.assertEqual(self.changed(statement.action_undo_reconciliation), (booked, {bill.id}))
        self.assertEqual(self.changed(lambda: statement.write({"payment_ref": "Changed"})), (booked, set()))
        moved = {*booked, (journal.id, "2026-11-30")}
        self.assertEqual(self.changed(lambda: statement.write({"date": "2026-11-30"})), (moved, set()))
        self.match(statement, self.payable(bill))
        self.assertEqual(self.changed(statement.unlink), ({(journal.id, "2026-11-30")}, {bill.id}))

    def test_payments_are_reported_for_the_bill_and_its_booking(self):
        self.notify()
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        payments = []
        self.assertEqual(self.changed(lambda: payments.append(self.pay(journal, bill))), (set(), {bill.id}))
        [payment] = payments
        booked = {(journal.id, BOOKED)}
        self.assertEqual(
            self.changed(lambda: self.book(journal, BOOKED, -100, self.outstanding(payment))), (booked, set()))
        # The payment stays matched with the booking, but no longer with the bill.
        self.assertEqual(self.changed(self.payable(bill).remove_move_reconcile), (booked, {bill.id}))
        self.assertEqual(
            self.changed((self.payable(bill) | self.payable(payment.move_id)).reconcile), (booked, {bill.id}))
        bookings, bills = self.changed(payment.action_draft)
        self.assertEqual((bookings, bills), (booked, {bill.id}))

    def test_a_reset_bill_is_reported_with_its_booking(self):
        self.notify()
        journal, bill = self.bank_journal(), self.posted_bill("100.00")
        self.book(journal, BOOKED, -100, self.payable(bill))
        booked = {(journal.id, BOOKED)}
        for action in (bill.button_draft, bill.action_post):
            self.assertEqual(self.changed(action), (booked, {bill.id}))

    def test_a_credit_note_is_reported_for_the_bill(self):
        self.notify()
        bill = self.posted_bill("100.00")
        refund = self.env["account.move"].create(self.values(move_type="in_refund"))
        refund.action_post()
        self.assertEqual(
            self.changed((self.payable(bill) | self.payable(refund)).reconcile), (set(), {bill.id, refund.id}))
        self.assertEqual(self.changed(refund.button_draft), (set(), {bill.id, refund.id}))

    def test_changes_of_bills_are_reported_but_not_those_of_billcraft(self):
        self.notify()
        draft = self.draft()
        bill = self.send(draft)
        self.assertFalse(self.rows())
        sent = self.call("GET", "invoice", params={"company": draft["company"], "id": str(bill.id)})["invoice"]
        expected = {"id": sent["id"], "revision": sent["revision"]}
        self.send({**draft, "expected": expected, "total": self.money("99.00")})
        self.assertEqual(bill.amount_total, 99)
        self.assertFalse(self.rows())
        file = self.env["ir.attachment"].create({"name": "R.pdf", "raw": b"%PDF-", "res_model": bill._name, "res_id": bill.id})
        self.assertEqual(self.changed(lambda: bill.write({"message_main_attachment_id": file.id})), (set(), set()))
        account = self.env["account.analytic.account"].create({
            "name": "House", "plan_id": self.env["account.analytic.plan"].create({"name": "Buildings"}).id})
        for action in (
            lambda: bill.write({"ref": "Changed"}),
            # A request can send any context, so this one does not count as BillCraft.
            lambda: bill.with_context(billcraft_own_write=True).write({"ref": "Changed again"}),
            lambda: bill.invoice_line_ids.write({"analytic_distribution": {str(account.id): 100}}),
            lambda: self.env["account.move.line"].create({
                "move_id": bill.id, "name": "Added", "price_unit": 0, "tax_ids": [], "account_id":
                bill.invoice_line_ids.account_id.id}),
            lambda: bill.invoice_line_ids[-1].unlink(),
            bill.action_post, bill.button_draft, bill.button_cancel, bill.unlink,
        ):
            number = bill.id
            self.assertEqual(self.changed(action), (set(), {number}))

    def test_a_rolled_back_change_is_not_stored(self):
        self.notify()
        bill = self.posted_bill("10.00")
        self.rows().unlink()
        with self.assertRaises(ZeroDivisionError), self.env.cr.savepoint():
            bill.ref = "Changed"
            raise ZeroDivisionError
        self.assertFalse(self.rows())

    def test_changes_are_sent_together(self):
        self.notify()
        journal, bill = self.bank_journal(), self.posted_bill("10.00")
        self.rows().unlink()
        for day in ("2026-12-20", "2026-12-03", BOOKED):
            self.book(journal, day, -1)
        bill.ref = "Changed"
        [sent] = self.run_cron()
        self.assertEqual(sent, {
            "company": str(self.company.id), "invoices": [str(bill.id)],
            "bank_periods": [{"bank_account": str(journal.id), "from": "2026-12-03", "through": "2026-12-20"}]})
        self.assertFalse(self.rows())
        self.assertEqual(len(self.run_cron()), 1)

    def test_many_changes_need_several_requests(self):
        self.notify()
        self.env["billcraft.change"].sudo().create([
            {"company_id": self.company.id, "bill_number": number + 1} for number in range(250)])
        self.assertEqual([len(sent["invoices"]) for sent in self.run_cron()], [100, 100, 50])

    def test_a_failure_is_repeated_a_few_times(self):
        routing, journal = self.notify(), self.bank_journal()
        self.book(journal, BOOKED, -10)
        self.billcraft.status = 503
        self.run_cron()
        self.assertEqual(self.rows().mapped("attempts"), [1])
        self.assertIn("not ready", routing.notify_problem)
        # New changes do not ask again at once.
        self.book(journal, "2026-11-11", -10)
        self.run_cron()
        self.assertEqual(len(self.billcraft.requests), 1)
        self.pause_over(routing)
        self.billcraft.status = None
        self.assertEqual(len(self.run_cron()), 1)
        self.assertFalse(self.rows() or routing.notify_problem)
        self.book(journal, BOOKED, -10)
        self.billcraft.status = 503
        for _ in range(5):
            self.pause_over(routing)
            self.run_cron()
        self.assertFalse(self.rows())

    def test_a_revoked_credential_ends_the_attempts(self):
        routing = self.notify()
        self.book(self.bank_journal(), BOOKED, -10)
        self.billcraft.credentials.clear()
        self.assertEqual(self.run_cron(), [])
        self.assertFalse(self.rows())
        self.assertIn("rejected the credential", routing.notify_problem)
        routing.credential = "bc_new"
        self.assertFalse(routing.notify_problem)

    def test_a_change_during_a_request_is_sent_afterwards(self):
        self.notify()
        journal = self.bank_journal()
        self.book(journal, BOOKED, -10)
        self.env.cr.flush()
        client = self.env.registry["billcraft.change"]._cron_notify.__globals__["client"]
        original, sent = client.notify, []

        def notify(*args):
            if not sent:
                self.book(journal, "2026-11-11", -10)
            sent.append(args)
            return original(*args)

        with patch.object(client, "notify", notify):
            self.run_cron()
        self.assertEqual([change["bank_periods"][0]["from"] for change in self.billcraft.changes], [BOOKED, "2026-11-11"])

    def test_settings_changed_during_a_request_do_not_lose_the_change(self):
        routing = self.notify()
        self.book(self.bank_journal(), BOOKED, -10)
        self.env.cr.flush()
        self.billcraft.credentials = {"bc_new"}
        client = self.env.registry["billcraft.change"]._cron_notify.__globals__["client"]
        original, used = client.notify, []

        def notify(address, credential, *args):
            result = original(address, credential, *args)
            routing.credential = "bc_new"
            used.append((credential, result))
            return result

        with patch.object(client, "notify", notify):
            self.run_cron()
        self.assertEqual(used, [("bc_test", "credential"), ("bc_new", None)])
        self.assertEqual(len(self.billcraft.changes), 1)
        self.assertFalse(self.rows() or routing.notify_problem)

    def test_nothing_is_sent_after_the_setting_is_turned_off(self):
        routing = self.notify()
        self.book(self.bank_journal(), BOOKED, -10)
        self.env.cr.flush()
        routing.notify = False
        self.assertEqual(self.run_cron(), [])
        self.assertFalse(self.rows())
