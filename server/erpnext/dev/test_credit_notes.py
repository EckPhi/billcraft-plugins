"""Credit notes on the BillCraft page, as the browser asks for them. test.py runs this in the container of start.py."""

import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import admin
import frappe
from erpnext.accounts.doctype.journal_entry.journal_entry import JournalEntry
from test_matching import DATE, MatchingTests
from test_native import SETTINGS, NativeTests, new, send
from test_routing import API, PERSON

from billcraft_connector import credit_notes

JOURNAL = "Journal Entry"


class CreditNoteTests(unittest.TestCase):
    commit, user, invoice = NativeTests.commit, MatchingTests.user, MatchingTests.invoice
    posted, outstanding, refused = MatchingTests.posted, MatchingTests.outstanding, MatchingTests.refused
    setUp, setUpClass = MatchingTests.setUp, classmethod(MatchingTests.setUpClass.__func__)

    def credit(self, total, names=None, submit=True, **values):
        """A credit note as BillCraft creates it, without a reference."""
        note = self.invoice(is_return=1, posting_date="2026-12-02", set_posting_time=1, due_date="2026-12-02",
                            update_outstanding_for_self=1, billcraft_reviewed=json.dumps({"credited_invoice": names}), **values)  # fmt: skip
        note.items[0].rate = total
        note.insert()
        if submit:
            note.submit()
        self.commit()
        return note

    def request(self, method, data=None, authorization=None, company=None, **query):
        """The status, and the result or the messages. Uses no database connection, which belongs to one thread."""
        url = f"{API}method/billcraft_connector.credit_notes.{method}"
        values = {"company": company or SETTINGS["company"], **(data or query)}
        body = None if data is None else json.dumps(values).encode()
        headers = {"Authorization": authorization or self.person, "Content-Type": "application/json"}
        try:
            with urlopen(Request(url if body else f"{url}?{urlencode(values)}", body, headers), timeout=100) as reply:
                return reply.status, json.loads(reply.read()).get("message")
        except HTTPError as error:
            with error:
                return error.code, str(json.loads(error.read()).get("_server_messages"))

    def state(self, **options):
        frappe.db.rollback()
        status, found = self.request("state", **{"limit": 500, **options})
        self.assertEqual(status, 200, found)
        return found

    def shown(self, note, **options):
        return next((row for row in self.state(**options)["notes"] if row["id"] == note.name), None)

    def shares(self, pairs):
        return [{"id": invoice.name, "amount": str(value)} for invoice, value in pairs]

    def prepare(self, note, *pairs, **options):
        frappe.db.rollback()
        return self.request("prepare", note=note.name, shares=json.dumps(self.shares(pairs)), **options)

    def assign(self, note, *pairs, plan=None, **options):
        if not plan:
            status, plan = self.prepare(note, *pairs)
            self.assertEqual(status, 200, plan)
        return self.request("assign", {"note": note.name, "shares": self.shares(pairs), "token": plan["token"]}, **options)

    def assigned(self, note, **options):
        """The invoice, the amount and the ID of each assignment."""
        rows = [row for row in self.state(recent=100, **options)["assigned"] if row["note"]["id"] == note.name]
        return sorted((row["invoice"]["id"], Decimal(row["amount"]["amount"]), row["id"]) for row in rows)

    def undo(self, assignment, **options):
        return self.request("undo", {"assignment": assignment}, **options)

    def reported(self, note):
        """What BillCraft gets with the service account."""
        frappe.db.rollback()
        code, reply = send("invoice", {"company": SETTINGS["company"], "id": note.billcraft_id, "credit_notes": "1"})
        self.assertEqual(code, 200, reply)
        return sorted((row["id"], row["amount"]["amount"]) for row in reply["invoice"]["assignments"])

    def test_a_named_invoice_is_suggested_assigned_and_undone(self):
        invoice, other = self.posted(100), self.posted(50)
        note = self.credit(30, f" {invoice.bill_no.lower()} ")
        found = self.shown(note)
        self.assertEqual((found["named"], found["chosen"], found["refunds"]), ("open", [invoice.name], []))
        self.assertEqual([(row["id"], row["named"], row["obstacle"]) for row in found["candidates"]],
                         [(invoice.name, True, None), (other.name, False, None)])  # fmt: skip
        self.assertEqual((float(found["open"]["amount"]), float(found["total"]["amount"]), found["vendor"]), (30, 30, self.supplier))
        # Nothing is assigned until a person confirms it.
        self.assertEqual((self.outstanding(note), self.outstanding(invoice), self.assigned(note)), (-30, 100, []))
        status, plan = self.prepare(note, (invoice, "30.00"))
        self.assertEqual((status, float(plan["assigned"]["amount"]), float(plan["rest"]["amount"])), (200, 30, 0), plan)
        self.assertEqual(float(plan["invoices"][0]["left"]["amount"]), 70)
        self.assertEqual(self.assign(note, (invoice, "30.00"), plan=plan)[0], 200)
        self.assertEqual((self.outstanding(note), self.outstanding(invoice)), (0, 70))
        self.assertIsNone(self.shown(note))
        [(name, value, journal)] = self.assigned(note)
        self.assertEqual((name, value), (invoice.name, 30))
        # With the rights and the name of the person.
        self.assertNotIn(frappe.db.get_value(JOURNAL, journal, "owner"), ("Administrator", "Guest"))
        self.assertEqual(self.reported(note), [(invoice.billcraft_id, "30.00")])
        # The same request again, for example after a lost reply.
        self.refused(self.assign(note, (invoice, "30.00"), plan=plan), "no longer open")

        self.assertEqual(self.undo(journal), (200, {}))
        self.assertEqual((self.outstanding(note), self.outstanding(invoice), self.assigned(note)), (-30, 100, []))
        self.assertEqual((frappe.db.get_value(JOURNAL, journal, "docstatus"), self.reported(note)), (2, []))
        self.refused(self.undo(journal), "no longer there")
        self.assertEqual(self.assign(note, (invoice, "30.00"))[0], 200)
        self.assertEqual(self.outstanding(invoice), 70)

    def test_one_credit_note_for_several_invoices_and_a_part_of_it(self):
        first, second = self.posted(10.1), self.posted(50)
        note = self.credit(100)
        found = self.shown(note)
        self.assertEqual((found["named"], found["credited"], found["chosen"], len(found["candidates"])), (None, None, [], 2))
        _, plan = self.prepare(note, (first, "10.1"), (second, "20.05"))
        self.assertEqual((plan["assigned"]["amount"], float(plan["rest"]["amount"])), ("30.15", 69.85))
        self.assertEqual(self.assign(note, (first, "10.1"), (second, "20.05"), plan=plan)[0], 200)
        self.assertEqual((self.outstanding(note), self.outstanding(first), self.outstanding(second)), (-69.85, 0, 29.95))
        self.assertEqual(float(self.shown(note)["open"]["amount"]), 69.85)
        rows = self.assigned(note)
        self.assertEqual([row[:2] for row in rows], sorted([(first.name, Decimal("10.1")), (second.name, Decimal("20.05"))]))
        # Each one can be undone alone.
        self.assertEqual(self.undo(next(row[2] for row in rows if row[0] == first.name))[0], 200)
        self.assertEqual((self.outstanding(note), self.outstanding(first), self.outstanding(second)), (-79.95, 10.1, 29.95))

    def test_a_whole_credit_note_without_errors_of_binary_numbers(self):
        """ERPNext 16 calculates 100.10 - 33.40 = 66.69999999999999."""
        shares = [(self.posted(33.4), "33.40"), (self.posted(66.7), "66.70")]
        note = self.credit(100.1)
        self.assertEqual(self.assign(note, *shares)[0], 200)
        self.assertEqual((self.outstanding(note), *(self.outstanding(invoice) for invoice, _share in shares)), (0, 0, 0))
        self.assertEqual([row[1] for row in self.assigned(note)], [Decimal("33.4"), Decimal("66.7")])

    def test_several_credit_notes_for_one_invoice(self):
        invoice = self.posted(100)
        one, two = self.credit(30, invoice.bill_no), self.credit(80, invoice.bill_no)
        self.assertEqual(self.assign(one, (invoice, "30"))[0], 200)
        self.refused(self.prepare(two, (invoice, "80")), "smaller open amount")
        self.assertEqual(self.assign(two, (invoice, "70"))[0], 200)
        self.assertEqual((self.outstanding(invoice), self.outstanding(two)), (0, -10))
        # The invoice is settled now, so the rest needs another one.
        self.assertEqual((self.shown(two)["named"], self.shown(two)["chosen"]), ("paid", []))

    def test_numbers_that_do_not_name_one_invoice(self):
        same = new("SAME")
        paid, first = self.posted(20), self.posted(40, bill_no=same)
        self.assertEqual(self.shown(self.credit(5, "R-UNKNOWN"))["named"], "unknown")
        # Another supplier has the same number.
        supplier, self.supplier = self.supplier, admin.supplier(new("Vendor")).name
        self.posted(40, bill_no=same)
        self.supplier = supplier
        note = self.credit(5, same)
        self.assertEqual((self.shown(note)["named"], self.shown(note)["chosen"]), ("open", [first.name]))
        frappe.db.set_single_value("Accounts Settings", "check_supplier_invoice_uniqueness", 0)
        second = self.posted(40, bill_no=same)
        found = self.shown(note)
        self.assertEqual((found["named"], found["chosen"]), ("several", []))
        self.assertEqual({row["id"] for row in found["candidates"] if row["named"]}, {first.name, second.name})
        # A paid one also counts, because the credit note can belong to it.
        self.assertEqual(self.assign(self.credit(40), (second, "40"))[0], 200)
        self.assertEqual(self.shown(note)["named"], "several")
        self.assertEqual(self.assign(self.credit(20), (paid, "20"))[0], 200)
        found = self.shown(self.credit(5, paid.bill_no))
        self.assertEqual((found["named"], found["chosen"], found["credited"]), ("paid", [], paid.bill_no))
        self.assertNotIn(paid.name, [row["id"] for row in found["candidates"]])

    def test_a_credit_note_without_its_own_open_amount(self):
        invoice = self.posted(100)
        draft = self.credit(30, invoice.bill_no, False, return_against=invoice.name, billcraft_document=new("doc"))
        [found] = [row for row in self.state()["drafts"] if row["id"] == draft.name]
        self.assertEqual((found["at_once"], float(found["open"]["amount"]), found["credited"]), (None, 30, invoice.bill_no))
        draft.update_outstanding_for_self = 0
        draft.save()
        self.commit()
        [found] = [row for row in self.state()["drafts"] if row["id"] == draft.name]
        self.assertEqual(found["at_once"], invoice.bill_no)
        draft.submit()
        self.commit()
        self.assertEqual((self.outstanding(draft), self.outstanding(invoice)), (0, 70))
        self.assertIsNone(self.shown(draft))
        # ERPNext has booked no entry that somebody could undo.
        self.assertEqual(self.assigned(draft), [(invoice.name, 30, None)])
        draft.cancel()
        self.commit()
        self.assertEqual((self.assigned(draft), self.outstanding(invoice)), ([], 100))

    def test_return_against_names_the_invoice_but_assigns_nothing(self):
        invoice = self.posted(100)
        note = self.credit(30, return_against=invoice.name)
        found = self.shown(note)
        self.assertEqual((found["named"], found["chosen"], found["credited"]), ("open", [invoice.name], invoice.bill_no))
        self.assertEqual((self.outstanding(invoice), self.assigned(note)), (100, []))
        self.assertEqual(self.assign(note, (invoice, "30"))[0], 200)
        self.assertEqual((self.outstanding(invoice), self.outstanding(note)), (70, 0))

    def test_an_invoice_on_hold_and_another_supplier(self):
        invoice = self.posted(100)
        note = self.credit(30, invoice.bill_no)
        invoice.db_set("on_hold", 1)
        self.commit()
        found = self.shown(note)
        self.assertEqual((found["named"], found["chosen"], found["candidates"][0]["obstacle"]), ("blocked", [], "held"))
        self.refused(self.prepare(note, (invoice, "30")), "on hold")
        self.supplier = admin.supplier(new("Vendor")).name
        self.refused(self.prepare(note, (self.posted(30), "30")), "another supplier")
        self.refused(self.prepare(invoice, (invoice, "30")), "no longer there")
        self.refused(self.prepare(note, (note, "30")), "no longer there")

    def test_amounts_that_are_refused(self):
        invoice = self.posted(100)
        note = self.credit(30)
        for value in ("0", "-5", "1.001", "x", "", "1e1", "NaN"):
            self.refused(self.prepare(note, (invoice, value)), "enter an amount")
        self.refused(self.prepare(note), "Choose invoices")
        self.refused(self.prepare(note, (invoice, "10"), (invoice, "10")), "Choose invoices")
        self.refused(self.prepare(note, (invoice, "30.01")), "larger than the open amount")

    def test_a_foreign_currency_with_another_rate(self):
        NativeTests.usd_rate(self)
        company = SETTINGS["company"]
        parent = frappe.db.get_value("Account", {"company": company, "account_type": "Payable", "is_group": 0}, "parent_account")
        payable = admin.insert("Account", account_name=new("Payable USD"), company=company, parent_account=parent,
                               account_type="Payable", account_currency="USD").name  # fmt: skip
        dollars = {"currency": "USD", "credit_to": payable}
        invoice = self.posted(200, conversion_rate=0.8, **dollars)
        note = self.credit(50, invoice.bill_no, conversion_rate=0.9, **dollars)
        self.assertEqual(self.shown(note)["open"]["currency"], "USD")
        self.assertEqual(self.shown(note)["chosen"], [invoice.name])
        self.assertEqual(self.assign(note, (invoice, "20"))[0], 200)
        self.assertEqual((self.outstanding(note), self.outstanding(invoice)), (-30, 180))
        [(_name, value, journal)] = self.assigned(note)
        self.assertEqual(value, 20)
        # The account shows what is still open at the rate of each record.
        self.assertAlmostEqual(self.balance(payable), 30 * 0.9 - 180 * 0.8, 2)
        self.assertEqual(self.undo(journal)[0], 200)
        self.assertEqual((self.outstanding(note), self.outstanding(invoice)), (-50, 200))
        self.assertAlmostEqual(self.balance(payable), 50 * 0.9 - 200 * 0.8, 2)

    def test_a_foreign_currency_in_the_payable_account_of_the_company(self):
        setting = "allow_multi_currency_invoices_against_single_party_account"
        before = frappe.db.get_single_value("Accounts Settings", setting)
        frappe.db.set_single_value("Accounts Settings", setting, 1)
        self.addCleanup(lambda: (frappe.db.set_single_value("Accounts Settings", setting, before), self.commit()))
        NativeTests.usd_rate(self)
        invoice, euros = self.posted(100, currency="USD", conversion_rate=0.8), self.posted(100)
        note = self.credit(30, invoice.bill_no)
        found = self.shown(note)
        self.assertEqual((found["named"], found["chosen"]), ("blocked", []))
        self.assertEqual({row["id"]: row["obstacle"] for row in found["candidates"]}, {invoice.name: "currency", euros.name: None})
        self.refused(self.prepare(note, (invoice, "10")), "another currency")

    def balance(self, account):
        frappe.db.rollback()
        rows = frappe.get_all("GL Entry", {"account": account, "is_cancelled": 0}, ["debit", "credit"])
        return sum(row.debit - row.credit for row in rows)

    def test_a_refund_to_the_bank_is_pointed_to(self):
        invoice = self.posted(100)
        note = self.credit(30, invoice.bill_no)
        booking = admin.insert(
            "Bank Transaction", bank_account=self.account.name, date=DATE, deposit=30, currency="EUR",
            description="Refund", bank_party_name=self.supplier)  # fmt: skip
        booking.submit()
        self.commit()
        found = self.shown(note)
        self.assertEqual([(row["id"], row["title"]) for row in found["refunds"]], [(booking.name, self.supplier)])
        # Assigning would use the money twice, so a person has to choose.
        self.assertEqual((found["named"], found["chosen"]), ("open", []))
        other = self.credit(31)
        self.assertEqual(self.shown(other)["refunds"], [])

    def test_an_entry_that_somebody_unreconciled_or_wrote(self):
        """Such an entry still names the records, but it assigns nothing. One with more records has no certain share."""
        invoice = self.posted(100)
        note = self.credit(30)
        self.assertEqual(self.assign(note, (invoice, "30"))[0], 200)
        [(_name, _value, journal)] = self.assigned(note)
        undo = frappe.get_doc({"doctype": "Unreconcile Payment", "company": note.company, "voucher_type": JOURNAL, "voucher_no": journal})
        undo.add_references()
        undo.insert().submit()
        self.commit()
        self.assertEqual(self.assigned(note), [])
        self.refused(self.undo(journal), "no longer there")
        gone = admin.insert("Journal Entry", voucher_type="Journal Entry", company=note.company, posting_date=DATE, accounts=[
            {"account": invoice.credit_to, "party_type": "Supplier", "party": self.supplier, "debit_in_account_currency": 5},
            {"account": invoice.credit_to, "party_type": "Supplier", "party": self.supplier, "credit_in_account_currency": 5}])  # fmt: skip
        gone.submit()
        self.commit()
        self.refused(self.undo(gone.name), "no longer there")
        self.assertEqual(frappe.db.get_value(JOURNAL, gone.name, "docstatus"), 1)

    def test_an_entry_that_also_books_something_else_is_left_alone(self):
        invoice, note = self.posted(100), self.credit(30)
        party = {"account": invoice.credit_to, "party_type": "Supplier", "party": self.supplier, "reference_type": "Purchase Invoice"}
        expense = {"account": frappe.db.get_value("Company", note.company, "default_expense_account"),
                   "cost_center": frappe.db.get_value("Company", note.company, "cost_center")}
        cash = {"account": frappe.db.get_value("Account", {"company": note.company, "account_type": "Cash", "is_group": 0})}
        entry = admin.insert("Journal Entry", voucher_type="Debit Note", company=note.company, posting_date=DATE, accounts=[
            {**party, "reference_name": invoice.name, "debit_in_account_currency": 30},
            {**party, "reference_name": note.name, "credit_in_account_currency": 30},
            {**expense, "debit_in_account_currency": 5}, {**cash, "credit_in_account_currency": 5}])  # fmt: skip
        entry.submit()
        self.commit()
        self.assertEqual((self.outstanding(note), self.outstanding(invoice), self.assigned(note)), (0, 70, []))
        self.refused(self.undo(entry.name), "no longer there")

    def test_a_reversed_entry_assigns_nothing(self):
        from erpnext.accounts.doctype.journal_entry.journal_entry import make_reverse_journal_entry

        invoice, note = self.posted(100), self.credit(30)
        self.assertEqual(self.assign(note, (invoice, "30"))[0], 200)
        [(_name, _value, journal)] = self.assigned(note)
        reversal = make_reverse_journal_entry(journal)
        reversal.posting_date = frappe.utils.nowdate()
        reversal.insert().submit()
        frappe.db.commit()
        self.assertEqual((self.outstanding(note), self.outstanding(invoice), self.assigned(note)), (-30, 100, []))
        self.refused(self.undo(journal), "no longer there")
        # Without the reversal, the entry counts again.
        reversal.cancel()
        frappe.db.commit()
        self.assertEqual(self.undo(journal), (200, {}))
        self.assertEqual((self.outstanding(note), self.outstanding(invoice)), (-30, 100))

    def test_a_changed_invoice_has_to_be_checked_again(self):
        invoice = self.posted(100)
        note, other = self.credit(30), self.credit(30)
        _, plan = self.prepare(note, (invoice, "30"))
        self.assertEqual(self.assign(other, (invoice, "10"))[0], 200)
        self.refused(self.assign(note, (invoice, "30"), plan=plan), "has changed")
        self.assertEqual((self.outstanding(note), self.outstanding(invoice)), (-30, 90))

    def test_a_failure_assigns_nothing(self):
        """ERPNext refuses the second entry after it has booked the first one."""
        first, second = self.posted(10), self.posted(20)
        note = self.credit(30)
        given = self.shares([(first, "10"), (second, "20")])
        plan = credit_notes.prepare(SETTINGS["company"], note.name, given)
        submit, booked = JournalEntry.submit, []

        def refuse(journal):
            if booked:
                frappe.throw("Not today")
            booked.append(submit(journal) or journal.name)
        frappe.set_user(PERSON)
        with patch.object(JournalEntry, "submit", refuse), self.assertRaisesRegex(frappe.ValidationError, "Not today"):
            credit_notes.assign(SETTINGS["company"], note.name, given, plan["token"])
        self.commit()
        self.assertEqual((len(booked), frappe.db.exists("Journal Entry Account", {"reference_name": note.name})), (1, None))
        self.assertEqual((self.outstanding(note), self.outstanding(first), self.assigned(note)), (-30, 10, []))

    def test_simultaneous_assignments_book_once(self):
        first, second = self.posted(30), self.posted(30)
        note = self.credit(30)
        pairs = [(invoice, "30") for invoice in (first, second)]
        plans = [self.prepare(note, pair)[1] for pair in pairs]
        frappe.db.rollback()
        with ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(lambda given: self.assign(note, given[0], plan=given[1]), zip(pairs, plans)))
        self.assertEqual(sorted(answer[0] for answer in answers), [200, 417], answers)
        self.assertEqual(sorted(map(self.outstanding, (first, second))), [0, 30])
        [(_name, _value, journal)] = self.assigned(note)
        frappe.db.rollback()
        with ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(self.undo, [journal] * 2))
        self.assertEqual(sorted(answer[0] for answer in answers), [200, 417], answers)
        self.assertEqual((self.outstanding(note), self.outstanding(first), self.outstanding(second)), (-30, 30, 30))

    def test_only_with_the_rights_of_the_person(self):
        invoice = self.posted(100)
        note = self.credit(30, invoice.bill_no)
        _, plan = self.prepare(note, (invoice, "30"))
        _, auditor = self.user("Auditor")
        _, buyer = self.user("Purchase User")
        for stranger in (auditor, buyer, SETTINGS["authorization"]):
            status, found = self.request("state", authorization=stranger)
            self.assertTrue(status == 403 or not found["allowed"], found)
            self.assertEqual(self.assign(note, (invoice, "30"), plan=plan, authorization=stranger)[0], 403)
        for company in (SETTINGS["other_company"],):
            self.assertEqual(self.request("state", company=company)[0], 403)
            self.assertEqual(self.assign(note, (invoice, "30"), plan=plan, company=company)[0], 403)
        self.assertEqual(self.outstanding(invoice), 100)
        self.assertEqual(self.assign(note, (invoice, "30"))[0], 200)
        [(_name, _value, journal)] = self.assigned(note)
        self.assertEqual(self.undo(journal, authorization=buyer)[0], 403)
        self.assertEqual(self.undo(journal, authorization=auditor)[0], 403)
        self.assertEqual(self.outstanding(invoice), 70)

    def test_a_person_with_some_suppliers_sees_only_theirs(self):
        invoice = self.posted(100)
        note = self.credit(30, invoice.bill_no)
        email, limited = self.user("Accounts User")
        admin.add_user_permission("Supplier", admin.supplier(new("Vendor")).name, email)
        self.commit()
        self.assertIsNone(self.shown(note, authorization=limited))
        self.assertEqual(self.prepare(note, (invoice, "30"), authorization=limited)[0], 403)
        self.assertEqual(self.assign(note, (invoice, "30"))[0], 200)
        [(_name, _value, journal)] = self.assigned(note)
        self.assertEqual(self.assigned(note, authorization=limited), [])
        self.assertEqual(self.undo(journal, authorization=limited)[0], 403)
        self.assertEqual(self.outstanding(invoice), 70)


if __name__ == "__main__":
    SETTINGS.update(json.loads(sys.argv.pop(1)))
    admin.connect()
    names = sys.argv[1:] or ["CreditNoteTests"]
    # The imported classes have their own scripts.
    suite = unittest.defaultTestLoader.loadTestsFromNames(names, sys.modules["__main__"])
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
