"""Change notifications to BillCraft. test.py runs this in the container of start.py."""

import json
import sys
import unittest
from unittest.mock import patch

import admin
import frappe
from test_native import INVOICE, SETTINGS, NativeTests, new
from test_routing import PERSON, ROUTING, RoutingTests

from billcraft_connector import changes

CHANGE = changes.CHANGE
BOOKED = "2026-12-11"


class ChangeTests(unittest.TestCase):
    commit, draft, create, update = NativeTests.commit, NativeTests.draft, NativeTests.create, NativeTests.update
    doc, read, posted, pay = NativeTests.doc, NativeTests.read, NativeTests.posted, NativeTests.pay
    book, link, new_bank = NativeTests.book, NativeTests.link, NativeTests.new_bank
    setUp, route = RoutingTests.setUp, RoutingTests.route
    setUpClass = classmethod(RoutingTests.setUpClass.__func__)

    def reset(self):
        RoutingTests.reset(self)
        frappe.db.delete(CHANGE)
        self.commit()

    def notify(self, **values):
        return self.route(**{"enabled": 0, "notify": 1, **values})

    def rows(self):
        self.commit()
        return frappe.get_all(CHANGE, fields=["company", "account", "booking_date", "invoice", "attempts"])

    def changed(self, action):
        """The bookings and invoices that an action reports."""
        self.commit()
        frappe.db.delete(CHANGE)
        self.commit()
        action()
        rows = self.rows()
        return ({(row.account, str(row.booking_date)) for row in rows if row.account},
                {row.invoice for row in rows if row.invoice})  # fmt: skip

    def deliver(self):
        self.commit()
        changes.deliver(SETTINGS["company"])
        return self.billcraft.changes

    def failed(self):
        """Let the pause after a failure pass."""
        frappe.db.set_value(ROUTING, SETTINGS["company"], "notified_at", "2026-01-01 00:00:00")
        self.commit()

    def test_nothing_is_stored_while_the_setting_is_off(self):
        for prepare in (lambda: None, self.route, lambda: self.notify(notify=0, enabled=0)):
            prepare()
            self.book(self.new_bank(), BOOKED, -10)
            self.posted("10.00")
            self.assertEqual(self.rows(), [])

    def test_bookings_and_matches_are_reported(self):
        self.notify()
        account, invoice = self.new_bank(), self.posted("100.00")
        booked = {(account.billcraft_id, BOOKED)}
        # A payment without a booking only changes the open amount.
        self.assertEqual(
            self.changed(lambda: setattr(self, "payment", self.pay(account, 100, [(invoice, 100)]))),
            (set(), {invoice.billcraft_id}))
        self.assertEqual(self.changed(lambda: setattr(self, "booking", self.book(account, BOOKED, -100))),
                         (booked, set()))  # fmt: skip
        booking, payment = self.booking, self.payment
        self.assertEqual(self.changed(lambda: self.link(booking, "Payment Entry", payment.name)), (booked, set()))
        booking.reload()
        self.assertEqual(self.changed(booking.remove_payment_entries), (booked, set()))
        self.link(booking, "Payment Entry", payment.name)
        payment.reload()
        self.assertEqual(self.changed(payment.cancel), (booked, {invoice.billcraft_id}))
        booking.reload()
        self.assertEqual(self.changed(booking.cancel), (booked, set()))

    def test_an_unreconciled_payment_is_reported(self):
        self.notify()
        account, invoice = self.new_bank(), self.posted("100.00")
        payment = self.pay(account, 100, [(invoice, 100)])
        self.book(account, BOOKED, -100, payment)
        unreconcile = frappe.get_doc({"doctype": "Unreconcile Payment", "company": invoice.company,
                                      "voucher_type": "Payment Entry", "voucher_no": payment.name})  # fmt: skip
        unreconcile.add_references()
        unreconcile.insert()
        self.assertEqual(
            self.changed(unreconcile.submit), ({(account.billcraft_id, BOOKED)}, {invoice.billcraft_id}))

    def test_a_cancelled_invoice_is_reported_with_the_bookings_of_its_payments(self):
        self.notify()
        account, invoice = self.new_bank(), self.posted("100.00")
        self.book(account, BOOKED, -100, self.pay(account, 100, [(invoice, 100)]))
        self.commit()
        setting = "unlink_payment_on_cancellation_of_invoice"
        previous = frappe.db.get_single_value("Accounts Settings", setting)
        frappe.db.set_single_value("Accounts Settings", setting, 1)
        self.addCleanup(frappe.db.set_single_value, "Accounts Settings", setting, previous)
        invoice.reload()
        self.assertEqual(self.changed(invoice.cancel), ({(account.billcraft_id, BOOKED)}, {invoice.billcraft_id}))

    def test_settings_changed_during_a_request_keep_their_own_result(self):
        self.notify()
        self.book(self.new_bank(), BOOKED, -10)

        self.billcraft.credentials = {"bc_new"}
        original, used = changes.client.notify, []

        def notify(address, credential, *args):
            result = original(address, credential, *args)
            if not used:
                self.notify(credential="bc_new")
            used.append((credential, result))
            return result

        with patch.object(changes.client, "notify", notify):
            self.deliver()
        # The change is not lost with the old credential.
        self.assertEqual(used, [("bc_test", "credential"), ("bc_new", None)])
        self.assertEqual((len(self.billcraft.changes), self.rows()), (1, []))
        self.assertFalse(frappe.db.get_value(ROUTING, SETTINGS["company"], "notify_result"))

    def test_a_moved_booking_is_reported_for_both_dates(self):
        self.notify()
        account = self.new_bank()
        booking = self.book(account, BOOKED, -10)
        field = {"doctype": "Bank Transaction", "fieldname": "date", "property": "allow_on_submit",
                 "property_type": "Check"}  # fmt: skip
        setter = frappe.make_property_setter({**field, "value": 1})
        self.commit()
        try:
            booking = frappe.get_doc("Bank Transaction", booking.name)
            booking.date = "2026-11-30"
            self.assertEqual(self.changed(booking.save), (
                {(account.billcraft_id, BOOKED), (account.billcraft_id, "2026-11-30")}, set()))
            # The state of the booking that it offsets can change too, although nobody saves that one.
            other = self.book(account, "2026-10-15", 10)
            self.link(other, "Bank Transaction", booking.name)
            booking.reload()
            booking.date = "2026-09-30"
            self.assertEqual(self.changed(booking.save), (
                {(account.billcraft_id, day) for day in ("2026-11-30", "2026-09-30", "2026-10-15")}, set()))
        finally:
            frappe.db.rollback()
            frappe.delete_doc("Property Setter", setter.name if setter else {
                "doc_type": "Bank Transaction", "field_name": "date", "property": "allow_on_submit"}, force=True)
            self.commit()

    def test_bookings_that_offset_each_other_are_reported_together(self):
        self.notify()
        account = self.new_bank()
        outgoing, incoming = self.book(account, "2026-11-30", -100), self.book(account, BOOKED, 100)
        both = {(account.billcraft_id, "2026-11-30"), (account.billcraft_id, BOOKED)}
        self.assertEqual(self.changed(lambda: self.link(incoming, "Bank Transaction", outgoing.name)), (both, set()))
        incoming.reload()
        self.assertEqual(self.changed(incoming.remove_payment_entries), (both, set()))

    def test_a_payment_that_is_assigned_later_is_reported(self):
        """The Payment Reconciliation tool assigns a booked advance to an invoice."""
        self.notify()
        account, invoice = self.new_bank(), self.posted("100.00")
        first = self.posted("1.00")
        payment = self.pay(account, 101, [(first, 1)])
        self.book(account, BOOKED, -101, payment)
        tool = frappe.get_doc({"doctype": "Payment Reconciliation", "company": invoice.company, "party_type": "Supplier",
                               "party": invoice.supplier, "receivable_payable_account": invoice.credit_to,
                               "payment_name": payment.name, "invoice_name": invoice.name})  # fmt: skip
        tool.get_unreconciled_entries()
        tool.allocate_entries(frappe._dict(
            invoices=[row.as_dict() for row in tool.invoices if row.invoice_number == invoice.name],
            payments=[row.as_dict() for row in tool.payments if row.reference_name == payment.name]))
        self.assertTrue(tool.allocation)
        bookings, invoices = self.changed(tool.reconcile)
        self.assertEqual(bookings, {(account.billcraft_id, BOOKED)})
        self.assertIn(invoice.billcraft_id, invoices)

    def test_credit_notes_and_journal_entries_are_reported(self):
        self.notify()
        invoice = self.posted("100.00")
        _, invoices = self.changed(lambda: NativeTests.credit(self, invoice, 30, update_outstanding_for_self=0))
        self.assertIn(invoice.billcraft_id, invoices)
        expense = frappe.db.get_value("Company", invoice.company, "default_expense_account")
        entry = admin.insert(
            "Journal Entry", company=invoice.company, posting_date="2026-12-12", accounts=[
                {"account": invoice.credit_to, "party_type": "Supplier", "party": invoice.supplier,
                 "debit_in_account_currency": 5, "reference_type": INVOICE, "reference_name": invoice.name},
                {"account": expense, "credit_in_account_currency": 5, "cost_center": invoice.items[0].cost_center},
            ])  # fmt: skip
        for action in (entry.submit, entry.cancel):
            self.assertEqual(self.changed(action), (set(), {invoice.billcraft_id}))

    def test_an_undone_assignment_is_reported_for_both_sides(self):
        self.notify()
        for side in ("invoice", "note"):
            with self.subTest(side=side):
                invoice = self.posted("100.00")
                note = NativeTests.credit(self, invoice, 30, update_outstanding_for_self=1)
                both = {invoice.billcraft_id, note.billcraft_id}
                self.assertEqual(self.changed(lambda: NativeTests.reconcile(self, invoice, note))[1], both)
                target = invoice if side == "invoice" else note
                undo = NativeTests.unreconcile(self, NativeTests.journal(self, note), target)
                self.assertEqual(self.changed(undo.submit)[1], both)
                self.assertEqual((NativeTests.assigned(self, invoice), NativeTests.assigned(self, note)), ([], []))

    def test_a_cancelled_credit_note_is_reported_for_its_invoice(self):
        self.notify()
        invoice = self.posted("100.00")
        note = NativeTests.credit(self, invoice, 30, update_outstanding_for_self=0)
        note.reload()
        self.assertEqual(self.changed(note.cancel)[1], {invoice.billcraft_id, note.billcraft_id})

    def test_a_cancelled_invoice_is_reported_for_its_credit_note(self):
        self.notify()
        setting = "unlink_payment_on_cancellation_of_invoice"
        previous = frappe.db.get_single_value("Accounts Settings", setting)
        frappe.db.set_single_value("Accounts Settings", setting, 1)
        self.addCleanup(frappe.db.set_single_value, "Accounts Settings", setting, previous)
        # The credit note must not name the invoice, or ERPNext refuses to cancel it.
        invoice, other, third = (self.posted("100.00") for _ in range(3))
        note = NativeTests.credit(self, other, 30, update_outstanding_for_self=1)
        first = NativeTests.credit(self, other, 5, update_outstanding_for_self=1)
        NativeTests.reconcile(self, invoice, first)
        # A person can enter one journal entry for several invoices.
        rows = [(invoice, "debit", 10), (third, "debit", 10), (note, "credit", 20)]
        admin.insert(
            "Journal Entry", voucher_type="Debit Note", company=note.company, posting_date="2026-12-12", accounts=[
                {"account": doc.credit_to, "party_type": "Supplier", "party": doc.supplier, "reference_type": INVOICE,
                 "reference_name": doc.name, f"{column}_in_account_currency": value} for doc, column, value in rows],
        ).submit()  # fmt: skip
        self.assertEqual(NativeTests.assigned(self, third), [NativeTests.side(self, note, 10)])
        invoice.reload()
        _, found = self.changed(invoice.cancel)
        self.assertLessEqual({doc.billcraft_id for doc in (invoice, first, note, third)}, found)
        self.assertEqual((NativeTests.assigned(self, note), NativeTests.assigned(self, third)), ([], []))

    def test_changes_of_invoices_are_reported_but_not_those_of_billcraft(self):
        self.notify()
        draft, sent = self.create()
        self.assertEqual(self.rows(), [])
        status, reply = self.update(draft, sent, total={"amount": "99.00", "currency": "EUR", "scale": 2})
        self.assertEqual((status, self.rows()), (200, []), reply)
        invoice = self.doc(sent)

        def edit():
            invoice.bill_no = new("R")
            invoice.save()

        for action in (edit, invoice.submit, invoice.cancel):
            self.assertEqual(self.changed(action), (set(), {sent["id"]}))
        _, other = self.create()
        self.assertEqual(self.changed(self.doc(other).delete), (set(), {other["id"]}))

    def test_a_new_invoice_of_a_person_is_no_news(self):
        self.notify()
        frappe.set_user(PERSON)
        self.assertEqual(self.changed(lambda: RoutingTests.invoice(self).insert()), (set(), set()))

    def test_other_companies_are_not_reported(self):
        self.notify(company=SETTINGS["other_company"])
        self.assertEqual(self.changed(lambda: self.book(self.new_bank(), BOOKED, -10)), (set(), set()))

    def test_a_rolled_back_change_is_not_sent(self):
        self.notify()
        account = self.new_bank()
        self.commit()
        with patch.object(frappe, "enqueue") as enqueue:
            booking = admin.insert(
                "Bank Transaction", bank_account=account.name, date=BOOKED, withdrawal=1, currency="EUR")
            booking.submit()
            self.assertTrue(frappe.get_all(CHANGE))
            frappe.db.rollback()
            self.commit()
            enqueue.assert_not_called()
            self.assertEqual(self.rows(), [])
            # The next change starts one job, and only after it is saved.
            for _ in range(2):
                admin.insert("Bank Transaction", bank_account=account.name, date=BOOKED, withdrawal=1,
                             currency="EUR").submit()  # fmt: skip
            enqueue.assert_not_called()
            self.commit()
            enqueue.assert_called_once()

    def test_a_missing_queue_does_not_disturb_accounting(self):
        self.notify()
        with patch.object(frappe, "enqueue", side_effect=ConnectionError):
            booking = self.book(self.new_bank(), BOOKED, -10)
            self.commit()
        self.assertEqual(frappe.db.get_value("Bank Transaction", booking.name, "docstatus"), 1)
        self.assertEqual(len(self.deliver()), 1)

    def test_changes_are_sent_together(self):
        self.notify()
        invoice = self.doc(self.create()[1])
        account = self.new_bank()
        for day in ("2026-12-20", "2026-12-03", "2026-12-11"):
            self.book(account, day, -1)
        invoice.remarks = "Checked"
        invoice.save()
        [sent] = self.deliver()
        self.assertEqual(sent, {
            "company": SETTINGS["company"], "invoices": [invoice.billcraft_id],
            "bank_periods": [{"bank_account": account.billcraft_id, "from": "2026-12-03", "through": "2026-12-20"}]})
        self.assertEqual(self.rows(), [])
        self.assertEqual(len(self.deliver()), 1)

    def test_many_changes_need_several_requests(self):
        self.notify()
        for number in range(250):
            frappe.get_doc(
                {"doctype": CHANGE, "company": SETTINGS["company"], "invoice": f"invoice-{number}"}).db_insert()
        self.assertEqual([len(sent["invoices"]) for sent in self.deliver()], [100, 100, 50])

    def test_a_failure_is_repeated_a_few_times(self):
        self.notify()
        self.book(self.new_bank(), BOOKED, -10)
        self.billcraft.status = 503
        self.deliver()
        self.assertEqual([row.attempts for row in self.rows()], [1])
        requests = len(self.billcraft.requests)
        # New changes do not ask again at once.
        self.book(self.new_bank(), BOOKED, -10)
        self.deliver()
        self.assertEqual(len(self.billcraft.requests), requests)
        self.failed()
        self.billcraft.status = None
        with patch.object(frappe, "enqueue") as enqueue:
            changes.deliver_waiting()
        # The scheduler starts the same job as a change, so two never send at the same time.
        enqueue.assert_called_once()
        self.assertEqual(enqueue.call_args.kwargs["job_id"], f"billcraft-changes-{SETTINGS['company']}")
        self.deliver()
        self.assertEqual((len(self.billcraft.changes), self.rows()), (1, []))
        self.book(self.new_bank(), BOOKED, -10)
        self.billcraft.status = 503
        for _ in range(changes.ATTEMPTS):
            self.failed()
            self.deliver()
        self.assertEqual(self.rows(), [])

    def test_a_revoked_credential_ends_the_attempts(self):
        settings = self.notify()
        self.book(self.new_bank(), BOOKED, -10)
        self.billcraft.credentials.clear()
        self.assertEqual((self.deliver(), self.rows()), ([], []))
        settings.reload()
        self.assertEqual(settings.notify_result, "credential")
        self.assertNotIn("bc_test", settings.as_json())
        settings.save()
        self.assertFalse(settings.notify_result)

    def test_a_change_during_a_request_is_sent_afterwards(self):
        self.notify()
        account = self.new_bank()
        self.book(account, BOOKED, -10)
        original, sent = changes.client.notify, []

        def notify(*args):
            if not sent:
                self.book(account, "2026-11-11", -10)
                self.commit()
            sent.append(args)
            return original(*args)

        with patch.object(changes.client, "notify", notify):
            self.deliver()
        self.assertEqual([change["bank_periods"][0]["from"] for change in self.billcraft.changes], [BOOKED, "2026-11-11"])

    def test_nothing_is_sent_after_the_setting_is_turned_off(self):
        self.notify()
        self.book(self.new_bank(), BOOKED, -10)
        self.notify(notify=0)
        self.assertEqual((self.deliver(), self.rows()), ([], []))


if __name__ == "__main__":
    SETTINGS.update(json.loads(sys.argv.pop(1)))
    admin.connect()
    names = sys.argv[1:] or ["ChangeTests"]
    # The imported classes have their own scripts.
    suite = unittest.defaultTestLoader.loadTestsFromNames(names, sys.modules["__main__"])
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
