"""Bank bookings on the BillCraft page, as the browser asks for them. test.py runs this in the container of start.py."""

import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import admin
import frappe
from test_native import SETTINGS, NativeTests, new, send
from test_page import PageTests
from test_routing import API, RoutingTests

DATE = "2026-12-11"


class MatchingTests(unittest.TestCase):
    commit, user = NativeTests.commit, PageTests.user
    invoice, setUpClass = RoutingTests.invoice, classmethod(RoutingTests.setUpClass.__func__)

    def setUp(self):
        frappe.db.rollback()
        frappe.set_user("Administrator")
        frappe.flags.mute_messages = True
        # Another test must not leave anything that fits.
        self.supplier = admin.supplier(new("Vendor")).name
        self.account = admin.create_bank_account(SETTINGS["company"], new("Bank"))
        self.commit()

    def posted(self, total, **values):
        invoice = self.invoice(posting_date="2026-12-01", set_posting_time=1, due_date="2026-12-31", **values)
        invoice.items[0].rate = total
        invoice.insert().submit()
        self.commit()
        return invoice

    def book(self, withdrawal, text="", account=None, **values):
        account = account or self.account
        booking = admin.insert(
            "Bank Transaction", bank_account=account.name, date=DATE, withdrawal=withdrawal, description=text,
            currency=frappe.db.get_value("Account", account.account, "account_currency"), **values)  # fmt: skip
        booking.submit()
        self.commit()
        return booking

    def call(self, method, data=None, authorization=None, company=None, **query):
        """The status, and the result or the messages."""
        frappe.db.rollback()
        url = f"{API}method/billcraft_connector.bank_matching.{method}"
        values = {"company": company or SETTINGS["company"], **(data or query)}
        if data is None:
            url, body = f"{url}?{urlencode(values)}", None
        else:
            body = json.dumps(values).encode()
        headers = {"Authorization": authorization or self.person, "Content-Type": "application/json"}
        try:
            with urlopen(Request(url, body, headers), timeout=100) as reply:
                return reply.status, json.loads(reply.read()).get("message")
        except HTTPError as error:
            with error:
                return error.code, str(json.loads(error.read()).get("_server_messages"))

    def shown(self, booking, **options):
        status, found = self.call("state", limit=500, **options)
        self.assertEqual(status, 200, found)
        return next((row for row in found["bookings"] if row["id"] == booking.name), None)

    def prepare(self, booking, *invoices, **options):
        return self.call("prepare", booking=booking.name, invoices=json.dumps([row.name for row in invoices]), **options)

    def match(self, booking, *invoices, plan=None, **options):
        if not plan:
            status, plan = self.prepare(booking, *invoices)
            self.assertEqual(status, 200, plan)
        return self.call("match", {
            "booking": booking.name, "invoices": [row.name for row in invoices], "token": plan["token"]}, **options)  # fmt: skip

    def refused(self, answer, text):
        self.assertEqual(answer[0], 417, answer)
        self.assertIn(text, answer[1])

    def outstanding(self, invoice):
        frappe.db.rollback()
        return frappe.db.get_value("Purchase Invoice", invoice.name, "outstanding_amount")

    def payments(self):
        frappe.db.rollback()
        return frappe.get_all("Payment Entry", {"party": self.supplier}, ["name", "docstatus"])

    def reported(self, account=None, status="confirmed"):
        """What BillCraft gets with the service account: the invoice, and the amounts of bank and invoice."""
        frappe.db.rollback()
        account = account or self.account
        query = {"company": SETTINGS["company"], "account": account.billcraft_id, "from": "2026-12-01", "through": "2026-12-31"}
        code, reply = send("confirmed_allocations", query)
        self.assertEqual(code, 200, reply)
        return sorted((row["invoice"], row["bank_amount"]["amount"], row["invoice_amount"]["amount"])
                      for row in reply["items"] if row["status"] == status)  # fmt: skip

    def test_a_payment_that_waits_for_its_booking(self):
        """Somebody paid another invoice of the same amount in ERPNext before the bank booking arrived."""
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        paid, invoice = self.posted(100), self.posted(100)
        payment = get_payment_entry("Purchase Invoice", paid.name, bank_account=self.account.account)
        payment.update({"posting_date": DATE, "reference_no": "X", "reference_date": DATE})
        payment.insert().submit()
        self.commit()
        booking = self.book(100, bank_party_name=self.supplier)
        found = self.shown(booking)
        self.assertEqual((found["payments"], found["chosen"]), ([payment.name], []))
        self.assertEqual(found["candidates"][0]["id"], invoice.name)
        payment.cancel()
        self.commit()
        # Now two invoices of the supplier are open and fit equally well.
        found = self.shown(booking)
        self.assertEqual((found["payments"], found["chosen"]), ([], []))
        self.assertLessEqual({paid.name, invoice.name}, {row["id"] for row in found["candidates"]})

    def test_an_invoice_on_hold(self):
        invoice = self.posted(100)
        booking = self.book(100, invoice.bill_no)
        invoice.db_set("on_hold", 1)
        self.commit()
        found = self.shown(booking)
        [held] = [row for row in found["candidates"] if row["id"] == invoice.name]
        self.assertEqual((found["chosen"], held["payable"], held["held"]), ([], False, True))
        self.refused(self.prepare(booking, invoice), "on hold")
        invoice.db_set("release_date", "2026-12-01")
        self.commit()
        self.assertEqual(self.shown(booking)["chosen"], [invoice.name])
        self.assertEqual(self.match(booking, invoice)[0], 200)

    def test_an_exact_match_and_its_undoing_reach_billcraft(self):
        invoice = self.posted(120.10)
        booking = self.book(120.10, f"SEPA {invoice.bill_no} thank you", bank_party_name=self.supplier)
        found = self.shown(booking)
        self.assertEqual(found["chosen"], [invoice.name])
        self.assertEqual(found["candidates"][0]["reasons"], ["number", "vendor", "amount"])
        self.assertEqual((found["title"], found["date"], float(found["amount"]["amount"])), (self.supplier, DATE, 120.10))
        _, plan = self.prepare(booking, invoice)
        self.assertEqual((float(plan["paid"]["amount"]), float(plan["rest"]["amount"]), plan["date"]), (120.10, 0, DATE))
        status, result = self.match(booking, invoice, plan=plan)
        self.assertEqual(status, 200, result)
        self.assertIsNone(self.shown(booking))
        payment = frappe.get_doc("Payment Entry", result["payment"])
        self.assertEqual((str(payment.posting_date), payment.docstatus, payment.paid_amount, payment.unallocated_amount),
                         (DATE, 1, 120.10, 0))  # fmt: skip
        # With the rights and the name of the person.
        self.assertNotEqual(payment.owner, "Administrator")
        self.assertEqual(str(payment.clearance_date), DATE)
        self.assertEqual(self.outstanding(invoice), 0)
        self.assertEqual(self.reported(), [(invoice.billcraft_id, "-120.10", "-120.10")])
        [row] = [row for row in self.call("state")[1]["matched"] if row["id"] == payment.name]
        self.assertEqual(row["invoices"], [invoice.bill_no])
        # The same request again, for example after a lost reply.
        self.refused(self.match(booking, invoice, plan=plan), "already matched")

        status, reply = self.call("undo", {"match": payment.name})
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.payments(), [{"name": payment.name, "docstatus": 2}])
        self.assertEqual(self.outstanding(invoice), 120.10)
        self.assertEqual(self.shown(booking)["chosen"], [invoice.name])
        self.assertEqual(self.reported(), [])
        self.assertEqual(self.reported(status="retracted"), [(invoice.billcraft_id, "-120.10", "-120.10")])
        self.assertNotIn(payment.name, [row["id"] for row in self.call("state")[1]["matched"]])
        self.refused(self.call("undo", {"match": payment.name}), "no longer there")
        # It can be matched again.
        self.assertEqual(self.match(booking, invoice)[0], 200)
        self.assertEqual(self.reported(), [(invoice.billcraft_id, "-120.10", "-120.10")])

    def test_a_partial_payment_and_the_rest(self):
        invoice = self.posted(100)
        first, second = self.book(40, invoice.bill_no, party_type="Supplier", party=self.supplier), self.book(75)
        self.assertEqual(self.shown(first)["chosen"], [invoice.name])
        self.assertEqual(self.match(first, invoice)[0], 200)
        self.assertEqual(self.outstanding(invoice), 60)
        # More than the invoice needs. The rest stays open, without an advance.
        _, plan = self.prepare(second, invoice)
        self.assertEqual((float(plan["paid"]["amount"]), float(plan["rest"]["amount"])), (60, 15))
        self.assertEqual(self.match(second, invoice, plan=plan)[0], 200)
        self.assertEqual(self.outstanding(invoice), 0)
        self.assertEqual(float(self.shown(second)["open"]["amount"]), 15)
        self.assertEqual(self.reported(), [(invoice.billcraft_id, "-40.00", "-40.00"), (invoice.billcraft_id, "-60.00", "-60.00")])
        # And another invoice for the rest, so the booking has two payments.
        other = self.posted(15)
        self.assertEqual(self.match(second, other)[0], 200)
        self.assertIsNone(self.shown(second))
        self.assertEqual(len(self.reported()), 3)
        last = frappe.db.get_value("Payment Entry Reference", {"reference_name": other.name}, "parent")
        self.assertEqual(self.call("undo", {"match": last})[0], 200)
        self.assertEqual((self.outstanding(other), self.outstanding(invoice)), (15, 0))

    def test_one_payment_for_several_invoices(self):
        first, second = self.posted(30), self.posted(12.5)
        booking = self.book(42.5, f"{first.bill_no}, {second.bill_no}", bank_party_name=self.supplier)
        self.assertEqual(set(self.shown(booking)["chosen"]), {first.name, second.name})
        self.assertEqual(self.match(booking, first, second)[0], 200)
        self.assertEqual(len(self.payments()), 1)
        self.assertEqual(self.reported(), sorted([(first.billcraft_id, "-30.00", "-30.00"), (second.billcraft_id, "-12.50", "-12.50")]))
        small = self.book(5)
        self.refused(self.prepare(small, self.posted(5), self.posted(6)), "too small")
        supplier, self.supplier = self.supplier, admin.supplier(new("Vendor")).name
        foreign, self.supplier = self.posted(5), supplier
        self.refused(self.prepare(self.book(20), self.posted(5), foreign), "same supplier")

    def test_two_invoices_with_the_same_amount(self):
        first, second = self.posted(77), self.posted(77)
        booking = self.book(77, "Transfer", bank_party_name=self.supplier.upper())
        found = self.shown(booking)
        self.assertEqual({row["id"] for row in found["candidates"] if "vendor" in row["reasons"]}, {first.name, second.name})
        self.assertEqual(found["chosen"], [])

    def test_the_iban_of_the_supplier_is_a_reason(self):
        invoice = self.posted(61.3)
        admin.insert("Bank Account", account_name=new("Theirs"), bank="Example Test Bank", party_type="Supplier", party=self.supplier,
                     iban="AT61 1904 3002 3457 3201")  # fmt: skip
        self.addCleanup(lambda: (frappe.db.delete("Bank Account", {"party": invoice.supplier}), self.commit()))
        found = self.shown(self.book(61.3, "x", bank_party_iban="AT611904300234573201"))
        self.assertEqual((found["candidates"][0]["reasons"], found["chosen"]), (["iban", "amount"], [invoice.name]))

    def test_a_foreign_currency(self):
        rate = NativeTests.usd_rate
        rate(self)
        company = SETTINGS["company"]
        parent = frappe.db.get_value("Account", {"company": company, "account_type": "Payable", "is_group": 0}, "parent_account")
        payable = admin.insert("Account", account_name=new("Payable USD"), company=company, parent_account=parent,
                               account_type="Payable", account_currency="USD").name  # fmt: skip
        invoice = self.posted(200, currency="USD", conversion_rate=0.8, credit_to=payable)
        self.assertEqual(invoice.party_account_currency, "USD")
        euros = self.book(160, invoice.bill_no)
        [row] = [row for row in self.shown(euros)["candidates"] if row["id"] == invoice.name]
        self.assertFalse(row["payable"])
        self.refused(self.prepare(euros, invoice), "different currencies")
        account = admin.create_bank_account(company, new("Dollars"), "USD")
        booking = self.book(200, invoice.bill_no, account)
        self.assertEqual(self.match(booking, invoice)[0], 200)
        self.assertEqual(self.outstanding(invoice), 0)
        self.assertEqual(self.reported(account), [(invoice.billcraft_id, "-200.00", "-200.00")])
        [payment] = self.payments()
        self.assertEqual(self.call("undo", {"match": payment["name"]})[0], 200)
        self.assertEqual((self.outstanding(invoice), self.reported(account)), (200, []))

    def test_a_payment_without_an_invoice(self):
        self.assertEqual(self.shown(self.book(9876.54, "Salary"))["candidates"], [])
        incoming = admin.insert("Bank Transaction", bank_account=self.account.name, date=DATE, currency="EUR", deposit=5)
        incoming.submit()
        self.commit()
        self.assertIsNone(self.shown(incoming))

    def test_payment_terms_that_erpnext_keeps_apart(self):
        term, template = new("Term"), new("Template")
        admin.insert("Payment Term", payment_term_name=term, invoice_portion=50)
        admin.insert("Payment Term", payment_term_name=term + "b", invoice_portion=50)
        admin.insert("Payment Terms Template", template_name=template, allocate_payment_based_on_payment_terms=1, terms=[
            {"payment_term": name, "invoice_portion": 50, "due_date_based_on": "Day(s) after invoice date", "credit_days": days}
            for name, days in ((term, 10), (term + "b", 30))])  # fmt: skip
        invoice = self.posted(100, payment_terms_template=template)
        self.assertEqual(self.match(self.book(70), invoice)[0], 200)
        self.assertEqual(self.outstanding(invoice), 30)
        self.assertEqual(frappe.get_all("Payment Schedule", {"parent": invoice.name}, pluck="outstanding", order_by="idx"), [0, 30])
        self.assertEqual(self.reported(), [(invoice.billcraft_id, "-70.00", "-70.00")])

    def test_a_failed_match_leaves_no_payment(self):
        invoice, booking = self.posted(10), self.book(10)
        # ERPNext refuses to change the submitted booking, after it has submitted the payment.
        admin.insert("Property Setter", doctype_or_field="DocField", doc_type="Bank Transaction", field_name="allocated_amount",
                     property="allow_on_submit", property_type="Check", value="0")  # fmt: skip
        self.addCleanup(self.allow_again)
        frappe.clear_cache(doctype="Bank Transaction")
        self.commit()
        status, reply = self.match(booking, invoice)
        self.assertNotEqual(status, 200)
        self.assertIn("Allocated Amount", reply)
        self.assertEqual((self.payments(), self.outstanding(invoice)), ([], 10))
        self.assertEqual(frappe.db.count("GL Entry", {"account": self.account.account}), 0)

    def allow_again(self):
        frappe.db.rollback()
        frappe.db.delete("Property Setter", {"doc_type": "Bank Transaction", "field_name": "allocated_amount"})
        frappe.clear_cache(doctype="Bank Transaction")
        self.commit()

    def at_once(self, *pairs):
        plans = [self.prepare(*pair)[1] for pair in pairs]
        requests = [{"booking": booking.name, "invoices": [invoice.name], "token": plan["token"]}
                    for (booking, invoice), plan in zip(pairs, plans)]  # fmt: skip
        frappe.db.rollback()
        with ThreadPoolExecutor(len(pairs)) as pool:
            return list(pool.map(self.post_match, requests))

    def post_match(self, data):
        """Without the database connection of the tests, which belongs to one thread."""
        body = json.dumps({"company": SETTINGS["company"], **data}).encode()
        headers = {"Authorization": self.person, "Content-Type": "application/json"}
        try:
            with urlopen(Request(f"{API}method/billcraft_connector.bank_matching.match", body, headers), timeout=100) as reply:
                return reply.status, reply.read().decode()
        except HTTPError as error:
            with error:
                return error.code, error.read().decode()

    def test_simultaneous_matches_book_once(self):
        invoice, other = self.posted(50), self.posted(50)
        booking, second = self.book(50), self.book(50)
        # The same booking with two invoices.
        answers = self.at_once((booking, invoice), (booking, other))
        self.assertEqual(sorted(answer[0] for answer in answers), [200, 417], answers)
        paid, unpaid = sorted((invoice, other), key=self.outstanding)
        self.assertEqual((self.outstanding(paid), self.outstanding(unpaid), len(self.payments())), (0, 50, 1))
        # Two bookings with the same invoice.
        answers = self.at_once((second, unpaid), (self.book(50), unpaid))
        self.assertEqual(sorted(answer[0] for answer in answers), [200, 417], answers)
        self.assertEqual((self.outstanding(unpaid), len(self.payments())), (0, 2))

    def test_a_changed_invoice_has_to_be_checked_again(self):
        invoice, booking = self.posted(50), self.book(30)
        _, plan = self.prepare(booking, invoice)
        self.assertEqual(self.match(self.book(10), invoice)[0], 200)
        self.refused(self.match(booking, invoice, plan=plan), "has changed")
        self.assertEqual(self.outstanding(invoice), 40)

    def test_only_with_the_rights_of_the_person(self):
        invoice, booking = self.posted(10), self.book(10)
        _, plan = self.prepare(booking, invoice)
        _, auditor = self.user("Auditor")
        _, buyer = self.user("Purchase User")
        for stranger in (auditor, buyer, SETTINGS["authorization"]):
            status, found = self.call("state", authorization=stranger)
            self.assertTrue(found["state"] == "hidden" or not found["allowed"], found)
            self.assertEqual(self.match(booking, invoice, plan=plan, authorization=stranger)[0], 403)
        self.assertEqual(self.call("state", company=SETTINGS["other_company"])[0], 403)
        self.assertEqual(self.match(booking, invoice, plan=plan, company=SETTINGS["other_company"])[0], 403)
        payment = self.match(booking, invoice)[1]["payment"]
        self.assertEqual(self.call("undo", {"match": payment}, authorization=auditor)[0], 403)
        self.assertEqual(self.outstanding(invoice), 0)
        # A payment that somebody made elsewhere is not undone here.
        frappe.db.set_value("Payment Entry", payment, "billcraft_booking", None)
        self.commit()
        self.refused(self.call("undo", {"match": payment}), "no longer there")


if __name__ == "__main__":
    SETTINGS.update(json.loads(sys.argv.pop(1)))
    admin.connect()
    names = sys.argv[1:] or ["MatchingTests"]
    # The imported classes have their own scripts.
    suite = unittest.defaultTestLoader.loadTestsFromNames(names, sys.modules["__main__"])
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
