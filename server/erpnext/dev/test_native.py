"""Checks that need access to ERPNext itself. test.py runs them in the container of start.py."""

import base64
import contextlib
import hashlib
import json
import sys
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import admin
import frappe
from billcraft_connector import install

SETTINGS = {}
INVOICE = "Purchase Invoice"
BASE = "http://127.0.0.1:8000/api/method/billcraft_connector.api."
PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj 2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
    b"trailer<</Root 1 0 R/Size 3>>\nstartxref\n0\n%%EOF\n%"
)


def new(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def send(name, query=None, body=None, key=None, headers=None, authorization=None):
    headers = {"Authorization": authorization or SETTINGS["authorization"], **(headers or {})}
    if key:
        headers["Idempotency-Key"] = key
    if isinstance(body, dict):
        body, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    url = BASE + name + ("?" + urlencode(query) if query else "")
    try:
        with urlopen(Request(url, body, headers), timeout=100) as reply:
            return reply.status, json.loads(reply.read())
    except HTTPError as error:
        with error:
            return error.code, json.loads(error.read())


def money(amount, currency="EUR", scale=2):
    return {"amount": amount, "currency": currency, "scale": scale}


def tax(amount, taxable=None, rate="20"):
    return {"rate": rate, "taxable": taxable and money(taxable), "amount": amount and money(amount)}


class NativeTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        frappe.db.rollback()
        frappe.set_user("Administrator")

    tearDown = setUp

    @contextlib.contextmanager
    def changed(self, doctype, name, **values):
        """Commit different values, and restore the old ones afterwards."""
        before = frappe.db.get_value(doctype, name, list(values), as_dict=True)
        frappe.db.set_value(doctype, name, values)
        self.commit()
        try:
            yield
        finally:
            frappe.db.rollback()
            frappe.db.set_value(doctype, name, before)
            self.commit()

    def commit(self):
        frappe.db.commit()
        frappe.clear_cache()

    def draft(self, **changes):
        return {
            "company": SETTINGS["company"], "document": new("doc"), "document_sha256": "a" * 64, "expected": None,
            "vendor": SETTINGS["vendor"], "tags": [SETTINGS["tag"]], "invoice_number": new("R"),
            "invoice_date": "2026-12-01", "posting_date": None, "due_date": "2026-12-15", "service_period": None,
            "total": money("120.10"), "subtotal": None, "taxes": [], "payment": None, **changes,
        }  # fmt: skip

    def create(self, authorization=None, **changes):
        draft = self.draft(**changes)
        status, reply = send("draft", body=draft, key=new("key"), authorization=authorization)
        self.assertEqual(status, 200, reply)
        return draft, reply["invoice"]

    def update(self, draft, sent, **changes):
        return send("draft", body={**draft, "expected": sent, **changes}, key=new("key"))

    def refused(self, status, reply):
        self.assertEqual(reply[0], status, reply)
        # Nothing but the short text: no traceback and none of Frappe's messages.
        self.assertEqual(set(reply[1]) - {"code"}, {"error"})

    def read(self, sent, query=None, **options):
        query = {"company": SETTINGS["company"], "id": sent["id"], "credit_notes": "1", **(query or {})}
        status, reply = send("invoice", query, **options)
        self.assertEqual(status, 200, reply)
        return reply["invoice"]

    def doc(self, sent):
        frappe.db.rollback()
        return frappe.get_doc(INVOICE, {"billcraft_id": sent["id"]})

    def upload(self, draft, sent, content, file_name="R-1.pdf", authorization=None):
        query = {"company": draft["company"], "document": draft["document"], "invoice": sent["id"], "file_name": file_name}
        checksum = base64.b64encode(hashlib.sha256(content).digest()).decode()
        headers = {"Content-Type": "application/pdf", "Content-Digest": f"sha-256=:{checksum}:"}
        return send("original", query, content, new("key"), headers, authorization)

    def divide(self, draft, *parts, **changes):
        """Each part has a record, a total and the taxes."""
        shares = [{"tag": tag, "percent": "50", "total": money(total), "taxes": [value and money(value) for value in taxes]}
                  for tag, total, *taxes in parts]  # fmt: skip
        draft = {**draft, "kind": "invoice", "credited_invoice": None, "tags": [], "shares": shares, **changes}
        status, reply = send("divided_invoice", body=draft, key=new("key"))
        self.assertEqual(status, 200, reply)
        return draft, reply["invoice"]

    def ledger(self, sent):
        """The net expenses and the taxes on each cost center after posting."""
        invoice = self.doc(sent)
        rows = frappe.get_all("GL Entry", {"voucher_no": invoice.name, "is_cancelled": 0, "cost_center": ["is", "set"],
                                           "party": ["is", "not set"]}, ["account", "cost_center", "debit", "credit"])  # fmt: skip
        return sorted((row.cost_center.split(" ")[1], "tax" if "VAT" in row.account else "net", row.debit - row.credit) for row in rows)

    def test_the_parts_of_an_invoice_are_booked_to_their_cost_centers(self):
        a, b = SETTINGS["tag"], SETTINGS["other_tag"]
        template = frappe.db.get_value("Account", {"company": SETTINGS["company"], "account_type": "Tax", "is_group": 0}, "parent_account")
        account = admin.insert("Account", account_name=new("VAT"), company=SETTINGS["company"], parent_account=template,
                               account_type="Tax", tax_rate=17)  # fmt: skip
        self.commit()
        others = frappe.get_all("Account", {"company": SETTINGS["company"], "account_type": "Tax", "tax_rate": 0, "is_group": 0}, pluck="name")
        for name in others:
            frappe.db.set_value("Account", name, "disabled", 1)
        self.commit()
        try:
            values = {"total": money("117.00"), "subtotal": money("100.00"), "taxes": [tax("17.00", "100.00", "17")]}
            for kind, sign in (("invoice", 1), ("credit_note", -1)):
                draft = {**self.draft(**values), "document": new("doc"), "invoice_number": new("R")}
                draft, sent = self.divide(draft, (a, "39.00", "5.67"), (b, "78.00", "11.33"), kind=kind)
                invoice = self.doc(sent)
                self.assertEqual(len(invoice.items), 2)
                self.assertEqual({row.account_head for row in invoice.taxes}, {account.name})
                # A person chooses an account for one property. A new date keeps it.
                chosen = frappe.db.get_value("Account", {"company": draft["company"], "root_type": "Expense", "is_group": 0,
                                                         "name": ["!=", invoice.items[0].expense_account],
                                                         "account_type": ["in", ["", "Expense Account"]]})  # fmt: skip
                line = next(row for row in invoice.items if "House B" in row.cost_center)
                line.expense_account = chosen
                invoice.save()
                self.commit()
                expected = {"id": sent["id"], "revision": self.read(sent)["revision"]}
                draft, sent = self.divide(draft, (a, "58.50", "8.50"), (b, "58.50", "8.50"), kind=kind, expected=expected)
                accounts = {row.cost_center.split(" ")[1]: row.expense_account for row in self.doc(sent).items}
                self.assertEqual(accounts["B"], chosen)
                self.assertNotEqual(accounts["A"], chosen)
                admin.post(sent["id"])
                found = self.read(sent)
                self.assertEqual((found["state"], [share["total"]["amount"] for share in found["shares"]]), ("posted", ["58.50"] * 2))
                # Both parts of the same tax are one tax for BillCraft, as without shares.
                self.assertEqual([row["amount"] for row in found["taxes"]], [money("17.00")])
                self.assertEqual(self.ledger(sent), [("A", "net", sign * 50.0), ("A", "tax", sign * 8.5),
                                                     ("B", "net", sign * 50.0), ("B", "tax", sign * 8.5)])  # fmt: skip
        finally:
            frappe.db.rollback()
            for name in others:
                frappe.db.set_value("Account", name, "disabled", 0)
            frappe.db.set_value("Account", account.name, "disabled", 1)
            self.commit()

    def test_edited_parts_are_reported_and_split_lines_kept(self):
        a, b = SETTINGS["tag"], SETTINGS["other_tag"]
        draft, sent = self.divide(self.draft(), (a, "60.10"), (b, "60.00"))
        invoice = self.doc(sent)
        invoice.items[0].rate, invoice.items[1].rate = invoice.items[0].rate + 10, invoice.items[1].rate - 10
        invoice.save()
        self.commit()
        found = self.read(sent)
        self.assertNotEqual(found["revision"], sent["revision"])
        self.assertEqual({share["tag"]: share["total"]["amount"] for share in found["shares"]}, {a: "70.10", b: "50.00"})
        line = invoice.append("items", frappe.copy_doc(invoice.items[0]).as_dict())
        line.name = None
        line.rate, invoice.items[0].rate = 20.10, 50
        invoice.save()
        self.commit()
        found = self.read(sent)
        self.assertEqual({share["tag"]: share["total"]["amount"] for share in found["shares"]}, {a: "70.10", b: "50.00"})
        expected = {"id": sent["id"], "revision": found["revision"]}
        body = {**draft, "expected": expected}
        self.refused(409, send("divided_invoice", body=body, key=new("key")))
        # The same amounts keep the lines.
        draft, sent = self.divide(draft, (a, "70.10"), (b, "50.00"), expected=expected, due_date="2026-12-20")
        self.assertEqual(len(self.doc(sent).items), 3)

    def test_a_tax_of_an_accountant_stays_on_a_divided_invoice(self):
        a, b = SETTINGS["tag"], SETTINGS["other_tag"]
        values = {"total": money("120.00"), "subtotal": money("100.00"), "taxes": [tax("20.00", "100.00", "20")]}
        draft, sent = self.divide(self.draft(**values), (a, "72.00", "12.00"), (b, "48.00", "8.00"))
        invoice = self.doc(sent)
        invoice.items[0].rate, invoice.items[1].rate = 60, 40
        account = frappe.db.get_value("Account", {"company": draft["company"], "account_type": "Tax", "is_group": 0})
        # The tax is no cost, so ERPNext puts it on the default cost center.
        invoice.set("taxes", [{"charge_type": "On Net Total", "account_head": account, "description": "VAT", "rate": 20,
                               "cost_center": frappe.db.get_value("Company", draft["company"], "cost_center")}])  # fmt: skip
        invoice.save()
        self.commit()
        found = self.read(sent)
        self.assertEqual({share["tag"]: share["total"]["amount"] for share in found["shares"]}, {a: "72.00", b: "48.00"})
        self.assertEqual(sorted(found["tags"]), sorted([a, b]))
        expected = {"id": sent["id"], "revision": found["revision"]}
        draft, sent = self.divide(draft, (a, "72.00", "12.00"), (b, "48.00", "8.00"), expected=expected, due_date="2026-12-20")
        self.assertEqual([(row.charge_type, row.tax_amount) for row in self.doc(sent).taxes], [("On Net Total", 20.0)])

    def test_a_chosen_account_never_moves_to_another_cost_center(self):
        a, b = SETTINGS["tag"], SETTINGS["other_tag"]
        parent = frappe.db.get_value("Cost Center", {"company": SETTINGS["company"], "is_group": 1})
        c = admin.insert("Cost Center", cost_center_name=new("House"), parent_cost_center=parent, company=SETTINGS["company"]).billcraft_id
        self.commit()
        draft, sent = self.divide(self.draft(), (a, "60.10"), (b, "60.00"))
        invoice = self.doc(sent)
        automatic = invoice.items[0].expense_account
        account = frappe.db.get_value("Account", {"company": draft["company"], "root_type": "Expense", "is_group": 0,
                                                  "name": ["!=", automatic], "account_type": ["in", ["", "Expense Account"]]})  # fmt: skip
        invoice.items[0].expense_account = account
        invoice.save()
        self.commit()
        expected = {"id": sent["id"], "revision": self.read(sent)["revision"]}
        # The line with the account would be gone.
        self.refused(409, self.update(draft, expected, tags=[b]))
        draft, sent = self.divide(draft, (a, "60.10"), (c, "60.00"), expected=expected)
        self.assertEqual([line.expense_account for line in self.doc(sent).items], [account, automatic])

    def test_other_taxes_of_the_same_parts_are_written(self):
        a, b = SETTINGS["tag"], SETTINGS["other_tag"]
        values = {"total": money("5.05"), "subtotal": money("4.21"), "taxes": [tax("0.84", "4.21", "20")]}
        draft, sent = self.divide(self.draft(**values), (a, "0.63", "0.11"), (b, "4.42", "0.73"))
        draft, sent = self.divide(draft, (a, "0.63", "0.10"), (b, "4.42", "0.74"), expected=sent)
        rows = self.doc(sent).taxes
        if rows:
            self.assertEqual([row.tax_amount for row in rows], [0.10, 0.74])
        kept = json.loads(self.doc(sent).billcraft_reviewed)["shares"]
        self.assertEqual({part["id"]: part["taxes"][0]["amount"] for part in kept}, {a: "0.10", b: "0.74"})

    def test_bookings_are_paged_within_the_account_and_date(self):
        company = SETTINGS["company"]
        primary = admin.create_bank_account(company, new("Bank"))
        secondary = admin.create_bank_account(company, new("Bank"))
        date = "2026-12-11"

        def add(account, booking_date):
            booking = admin.insert("Bank Transaction", bank_account=account.name, date=booking_date,
                                   deposit=1, currency="EUR")
            booking.submit()
            return booking.billcraft_id

        ids = [add(primary, date) for _ in range(101)]
        cancelled = frappe.get_doc("Bank Transaction", {"billcraft_id": sorted(ids)[49]})
        cancelled.cancel()
        add(primary, "2026-12-10")
        add(secondary, date)
        self.commit()

        query = {"company": company, "account": primary.billcraft_id, "from": date, "through": date}
        status, first = send("booked_transactions", query)
        self.assertEqual(status, 200, first)
        self.assertEqual(len(first["items"]), 50)
        self.assertTrue(first["next_cursor"])
        from datetime import date as calendar_date

        from billcraft_connector import bank

        day = calendar_date.fromisoformat(date)
        with patch.object(bank, "booking_fact", wraps=bank.booking_fact) as expanded:
            second = bank.page(company, primary.name, day, day, first["next_cursor"], allocations=False)
            self.assertEqual(expanded.call_count, 50)
            expanded.reset_mock()
            third = bank.page(company, primary.name, day, day, second["next_cursor"], allocations=False)
            self.assertEqual(expanded.call_count, 1)
        self.assertIsNone(third["next_cursor"])
        items = first["items"] + second["items"] + third["items"]
        self.assertCountEqual([row["id"] for row in items], ids)
        self.assertEqual([row["id"] for row in items if row["status"] == "retracted"], [cancelled.billcraft_id])

    def test_bank_allocation_only_has_the_cash_of_a_discounted_payment(self):
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        _, sent = self.create(total=money("100.00"))
        admin.post(sent["id"])
        invoice = self.doc(sent)
        account = admin.create_bank_account(invoice.company, new("Deduction Bank"))
        payment = get_payment_entry(INVOICE, invoice.name, bank_account=account.account)
        payment.reference_no = new("bank-ref")
        payment.reference_date = "2026-12-11"
        payment.paid_amount, payment.received_amount = 90, 100
        expense = frappe.db.get_value("Company", invoice.company, "default_expense_account")
        payment.append("deductions", {"account": expense, "amount": -10, "cost_center": invoice.items[0].cost_center})
        payment.insert().submit()
        self.assertEqual(payment.references[0].allocated_amount, 100)
        [allocation] = self.bank_allocations(account, payment, "EUR", 90)
        for side in ("bank_amount", "invoice_amount"):
            self.assertEqual(Decimal(allocation[side]["amount"]), -90)

    def test_bank_allocation_preserves_full_cross_currency_amounts(self):
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        _, sent = self.create(total=money("100.00"))
        admin.post(sent["id"])
        invoice = self.doc(sent)
        account = admin.create_bank_account(invoice.company, new("USD Bank"), currency="USD")
        self.usd_rate()
        payment = get_payment_entry(INVOICE, invoice.name, bank_account=account.account)
        payment.reference_no = new("bank-ref")
        payment.reference_date = "2026-12-11"
        payment.paid_amount, payment.received_amount = 125, 100
        payment.source_exchange_rate, payment.target_exchange_rate = 0.808, 1
        payment.insert().submit()
        self.assertTrue(any(row.is_exchange_gain_loss and row.amount for row in payment.deductions))
        [allocation] = self.bank_allocations(account, payment, "USD", 125)
        self.assertEqual(allocation["invoice"], sent["id"])
        self.assertEqual(allocation["bank_amount"]["currency"], "USD")
        self.assertEqual(Decimal(allocation["bank_amount"]["amount"]), Decimal("-125"))
        self.assertEqual(allocation["invoice_amount"]["currency"], "EUR")
        self.assertEqual(Decimal(allocation["invoice_amount"]["amount"]), Decimal("-100"))
        settlement = self.read(sent)["settlement"]
        self.assertEqual(Decimal(settlement["open"]["amount"]), 0)
        self.assertEqual(Decimal(settlement["credited"]["amount"]), 0)

    def usd_rate(self):
        rate = {"date": "2026-01-01", "from_currency": "USD", "to_currency": "EUR"}
        if not frappe.db.exists("Currency Exchange", rate):
            admin.insert("Currency Exchange", **rate, exchange_rate=0.8, for_buying=1)

    def test_open_amount_is_omitted_when_payable_currency_differs(self):
        setting = "allow_multi_currency_invoices_against_single_party_account"
        previous = frappe.db.get_single_value("Accounts Settings", setting)
        frappe.db.set_single_value("Accounts Settings", setting, 1)
        self.usd_rate()
        self.commit()
        try:
            _, sent = self.create(total=money("100.00", "USD"), posting_date="2026-12-01")
            frappe.db.rollback()
            admin.post(sent["id"])
            invoice = self.doc(sent)
            self.assertEqual((invoice.currency, invoice.party_account_currency), ("USD", "EUR"))
            self.assertEqual(Decimal(str(invoice.outstanding_amount)), Decimal("80"))
            self.assertNotIn("settlement", self.read(sent))
        finally:
            frappe.db.rollback()
            frappe.db.set_single_value("Accounts Settings", setting, previous)
            self.commit()

    def test_exchange_journal_does_not_withhold_foreign_invoice_settlement(self):
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        company = SETTINGS["company"]
        parent = frappe.db.get_value("Account", {"company": company, "root_type": "Liability", "is_group": 1})
        payable = admin.insert("Account", account_name=new("USD Payable"), company=company,
                               parent_account=parent, account_type="Payable", account_currency="USD")
        vendor = admin.supplier(new("USD Supplier"), default_currency="USD", accounts=[{"company": company, "account": payable.name}])
        self.usd_rate()
        self.commit()
        _, sent = self.create(vendor=vendor.billcraft_id, total=money("100.00", "USD"), posting_date="2026-12-01")
        frappe.db.rollback()
        admin.post(sent["id"])
        invoice = self.doc(sent)
        self.assertEqual(invoice.party_account_currency, "USD")
        self.assertEqual(Decimal(str(invoice.conversion_rate)), Decimal("0.8"))
        account = admin.create_bank_account(company, new("USD Exchange Bank"), currency="USD")
        payment = get_payment_entry(INVOICE, invoice.name, bank_account=account.account)
        payment.reference_no = new("bank-ref")
        payment.reference_date = "2026-12-11"
        payment.source_exchange_rate = payment.target_exchange_rate = 0.92
        payment.insert().submit()
        self.assertTrue(any(row.exchange_gain_loss for row in payment.references))
        self.assertFalse(any(row.amount for row in payment.deductions))
        journal_rows = frappe.get_all("Payment Ledger Entry", filters={
            "company": company, "against_voucher_type": INVOICE, "against_voucher_no": invoice.name,
            "voucher_type": "Journal Entry", "delinked": 0,
        }, fields=["voucher_no", "amount_in_account_currency"])
        self.assertTrue(any(amount.amount_in_account_currency == 0 and frappe.db.get_value(
            "Journal Entry", amount.voucher_no, "voucher_type") == "Exchange Gain Or Loss"
            for amount in journal_rows))
        [allocation] = self.bank_allocations(account, payment, "USD", 100)
        self.assertEqual(allocation["invoice"], sent["id"])
        self.assertEqual(self.read(sent)["settlement"], {"open": money("0.00", "USD"), "credited": money("0.00", "USD")})

    def bank_allocations(self, account, payment, currency, withdrawal):
        date = "2026-12-11"
        booking = admin.insert("Bank Transaction", bank_account=account.name, date=date,
                               currency=currency, withdrawal=withdrawal)
        booking.submit()
        booking.append("payment_entries", {"payment_document": "Payment Entry", "payment_entry": payment.name,
                                           "allocated_amount": 0})
        booking.save()
        self.commit()
        status, reply = send("confirmed_allocations", {"company": payment.company, "account": account.billcraft_id,
                                                      "from": date, "through": date})
        self.assertEqual(status, 200, reply)
        return reply["items"]

    def test_same_day_reciprocal_bank_offsets_are_not_confirmed(self):
        company = SETTINGS["company"]
        account = admin.create_bank_account(company, new("Offset Bank"))
        date = "2026-12-11"
        outgoing = admin.insert("Bank Transaction", bank_account=account.name, date=date,
                                currency="EUR", withdrawal=40)
        incoming = admin.insert("Bank Transaction", bank_account=account.name, date=date,
                                currency="EUR", deposit=40)
        outgoing.submit()
        incoming.submit()
        incoming.append("payment_entries", {"payment_document": "Bank Transaction",
                                            "payment_entry": outgoing.name, "allocated_amount": 0})
        incoming.save()
        self.commit()

        status, reply = send("booked_transactions", {"company": company, "account": account.billcraft_id,
                                                    "from": date, "through": date})
        self.assertEqual(status, 200, reply)
        self.assertCountEqual([row["id"] for row in reply["items"]], [outgoing.billcraft_id, incoming.billcraft_id])
        for row in reply["items"]:
            self.assertEqual(row["status"], "reversed")
            self.assertIsNone(row["reverses"])
            self.assertEqual(row["provenance"]["provider_status"], "reciprocal_bank_offset_direction_unknown")

    def test_booked_payment_can_be_retracted_and_matched_again(self):
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        company = SETTINGS["company"]
        _, sent = self.create()
        admin.post(sent["id"])
        invoice = self.doc(sent)
        account = admin.create_bank_account(company, new("Current"))
        payment = get_payment_entry(INVOICE, invoice.name, bank_account=account.account)
        payment.reference_no = new("bank-ref")
        payment.reference_date = "2026-12-10"
        payment.insert().submit()
        booking = admin.insert("Bank Transaction", bank_account=account.name, date="2026-12-11",
                               withdrawal=120.10, currency="EUR", description="Bank\nraw")
        booking.submit()
        self.commit()

        query = {"company": company, "account": account.billcraft_id, "from": "2026-12-11", "through": "2026-12-11"}
        def read(name, **changes):
            status, reply = send(name, {**query, **changes})
            self.assertEqual(status, 200, reply)
            return reply

        status, found = send("search", {"company": company, "kind": "bank_account", "text": account.account_name})
        self.assertEqual(status, 200, found)
        self.assertEqual([row["id"] for row in found["items"]], [account.billcraft_id])
        self.assertEqual(read("coverage")["state"], "unknown")
        [booked] = read("booked_transactions")["items"]
        self.assertEqual((booked["id"], booked["booking_date"]), (booking.billcraft_id, "2026-12-11"))
        self.assertEqual(Decimal(booked["amount"]["amount"]), Decimal("-120.10"))
        self.assertEqual(read("confirmed_allocations")["items"], [])
        self.refused(403, send("booked_transactions", {**query, "company": SETTINGS["other_company"]}))
        self.refused(403, send("confirmed_allocations", {**query, "account": new("invalid")}))

        def match():
            frappe.db.rollback()
            current = frappe.get_doc("Bank Transaction", booking.name)
            current.append("payment_entries", {"payment_document": "Payment Entry", "payment_entry": payment.name,
                                               "allocated_amount": 0})
            current.save()
            self.commit()

        match()
        [linked] = read("confirmed_allocations")["items"]
        self.assertEqual((linked["invoice"], linked["transaction"]), (sent["id"], booking.billcraft_id))
        self.assertEqual(Decimal(linked["bank_amount"]["amount"]), Decimal("-120.10"))
        self.assertEqual(Decimal(self.read(sent)["settlement"]["open"]["amount"]), 0)

        frappe.db.rollback()
        frappe.get_doc("Bank Transaction", booking.name).remove_payment_entries()
        self.commit()
        [removed] = read("confirmed_allocations")["items"]
        self.assertEqual((removed["id"], removed["status"]), (linked["id"], "retracted"))
        self.assertNotEqual(removed["revision"], linked["revision"])
        match()
        [again] = read("confirmed_allocations")["items"]
        self.assertEqual((again["id"], again["status"]), (linked["id"], "confirmed"))
        self.assertGreater(again["provenance"]["observed_at"], removed["provenance"]["observed_at"])

        frappe.db.rollback()
        frappe.get_doc("Payment Entry", payment.name).cancel()
        self.commit()
        [cancelled_payment] = read("confirmed_allocations")["items"]
        self.assertEqual((cancelled_payment["id"], cancelled_payment["status"]), (linked["id"], "retracted"))

        frappe.db.rollback()
        frappe.get_doc("Bank Transaction", booking.name).cancel()
        self.commit()
        [cancelled_booking] = read("booked_transactions")["items"]
        self.assertEqual((cancelled_booking["id"], cancelled_booking["status"]), (booking.billcraft_id, "retracted"))


    def test_native_unreconciliation_retracts_bank_allocations(self):
        setting = "unlink_payment_on_cancellation_of_invoice"
        previous = frappe.db.get_single_value("Accounts Settings", setting)
        frappe.db.set_single_value("Accounts Settings", setting, 1)
        self.commit()
        try:
            for operation in ("unreconcile", "cancel_invoice"):
                with self.subTest(operation=operation):
                    _, sent = self.create()
                    frappe.db.rollback()
                    admin.post(sent["id"])
                    account = admin.bank_payment(sent["id"], "2026-12-11")
                    query = {"company": SETTINGS["company"], "account": account["account"],
                             "from": "2026-12-11", "through": "2026-12-11"}
                    status, reply = send("confirmed_allocations", query)
                    self.assertEqual(status, 200, reply)
                    [linked] = reply["items"]
                    self.assertEqual(linked["status"], "confirmed")
                    invoice = self.doc(sent)
                    booking = frappe.get_doc("Bank Transaction", {"billcraft_id": account["booking"]})
                    payment = booking.payment_entries[0].payment_entry
                    if operation == "unreconcile":
                        unreconcile = frappe.get_doc({
                            "doctype": "Unreconcile Payment", "company": invoice.company,
                            "voucher_type": "Payment Entry", "voucher_no": payment,
                        })
                        unreconcile.add_references()
                        unreconcile.insert().submit()
                    else:
                        invoice.cancel()
                    self.commit()
                    status, reply = send("confirmed_allocations", query)
                    self.assertEqual(status, 200, reply)
                    [removed] = reply["items"]
                    self.assertEqual((removed["id"], removed["status"]), (linked["id"], "retracted"))
                    self.assertNotEqual(removed["revision"], linked["revision"])
        finally:
            frappe.db.rollback()
            frappe.db.set_single_value("Accounts Settings", setting, previous)
            self.commit()

    # Bank payments. Each amount comes from ERPNext's own payments and bank matching.

    def posted(self, amount, posting_date=None):
        _, sent = self.create(total=money(amount), posting_date=posting_date)
        # The server has created the invoice in another transaction.
        self.commit()
        admin.post(sent["id"])
        return self.doc(sent)

    def pay(self, account, amount, shares, deductions=()):
        """A supplier payment with the given amount for each invoice. A discount is a negative deduction."""
        first = shares[0][0]
        payment = frappe.get_doc({
            "doctype": "Payment Entry", "payment_type": "Pay", "company": first.company, "party_type": "Supplier",
            "party": first.supplier, "posting_date": "2026-12-10", "paid_from": account.account,
            "paid_to": first.credit_to, "paid_amount": amount, "received_amount": amount,
            "source_exchange_rate": 1, "target_exchange_rate": 1,
            "reference_no": new("bank-ref"), "reference_date": "2026-12-10",
            "references": [{"reference_doctype": INVOICE, "reference_name": invoice.name, "allocated_amount": share}
                           for invoice, share in shares],
            "deductions": [{"account": frappe.db.get_value("Company", first.company, "default_expense_account"),
                            "cost_center": first.items[0].cost_center, "amount": value} for value in deductions],
        })
        return payment.insert().submit()

    def book(self, account, date, amount, payment=None):
        """A bank transaction. ERPNext itself decides how much of it a linked payment uses."""
        booking = admin.insert("Bank Transaction", bank_account=account.name, date=date, currency="EUR",
                               withdrawal=max(-amount, 0), deposit=max(amount, 0))
        booking.submit()
        if payment:
            self.link(booking, "Payment Entry", payment.name)
        return booking

    def link(self, booking, doctype, name):
        booking.reload()
        booking.append("payment_entries", {"payment_document": doctype, "payment_entry": name, "allocated_amount": 0})
        booking.save()

    def bank(self, name, account, **query):
        self.commit()
        status, reply = send(name, {"company": SETTINGS["company"], "account": account.billcraft_id,
                                    "from": "2026-07-01", "through": "2026-12-31", "credit_notes": "1", **query})
        self.assertEqual(status, 200, reply)
        return reply["items"]

    def shares(self, account, status="confirmed", kind="invoice"):
        """The invoice, booking date, bank amount and invoice amount of each allocation."""
        return sorted((row["invoice"], row["booking_date"], *(Decimal(row[side]["amount"]) for side in
                       ("bank_amount", "invoice_amount")))
                      for row in self.bank("confirmed_allocations", account)
                      if row["status"] == status and row.get("kind", "invoice") == kind)

    def refunds(self, account, status="confirmed"):
        return self.shares(account, status, "credit_note")

    def settled(self, invoice):
        self.commit()
        settlement = self.read({"id": invoice.billcraft_id}).get("settlement")
        return settlement and tuple(Decimal(settlement[name]["amount"]) for name in ("open", "credited"))

    def new_bank(self):
        return admin.create_bank_account(SETTINGS["company"], new("Payments"))

    def test_a_partial_payment_leaves_the_rest_open(self):
        account, invoice = self.new_bank(), self.posted("100.00")
        self.book(account, "2026-12-11", -40, self.pay(account, 40, [(invoice, 40)]))
        self.assertEqual(self.shares(account), [(invoice.billcraft_id, "2026-12-11", -40, -40)])
        self.assertEqual(self.settled(invoice), (60, 0))

    def test_payments_in_two_months_keep_their_booking_dates(self):
        account, invoice = self.new_bank(), self.posted("100.00")
        self.book(account, "2026-07-30", -40, self.pay(account, 40, [(invoice, 40)]))
        self.book(account, "2026-08-02", -60, self.pay(account, 60, [(invoice, 60)]))
        id = invoice.billcraft_id
        self.assertEqual(self.shares(account), [(id, "2026-07-30", -40, -40), (id, "2026-08-02", -60, -60)])
        self.assertEqual(self.settled(invoice), (0, 0))

    def test_one_payment_can_have_several_bookings(self):
        account, invoice = self.new_bank(), self.posted("100.00")
        payment = self.pay(account, 100, [(invoice, 100)])
        first = self.book(account, "2026-07-30", -40, payment)
        id = invoice.billcraft_id
        self.assertEqual(self.shares(account), [(id, "2026-07-30", -40, -40)])
        self.book(account, "2026-08-02", -60, payment)
        self.assertEqual(self.shares(account), [(id, "2026-07-30", -40, -40), (id, "2026-08-02", -60, -60)])
        first.reload()
        first.remove_payment_entries()
        self.assertEqual(self.shares(account), [(id, "2026-08-02", -60, -60)])
        self.assertEqual(self.shares(account, "retracted"), [(id, "2026-07-30", -40, -40)])

    def test_one_booking_can_pay_several_invoices(self):
        account, first, second = self.new_bank(), self.posted("100.00"), self.posted("50.00")
        self.book(account, "2026-12-11", -120, self.pay(account, 120, [(first, 100), (second, 20)]))
        self.assertEqual(self.shares(account), sorted([
            (first.billcraft_id, "2026-12-11", -100, -100), (second.billcraft_id, "2026-12-11", -20, -20)]))
        self.assertEqual((self.settled(first), self.settled(second)), ((0, 0), (30, 0)))

    def test_one_booking_can_have_several_payments(self):
        account, first, second = self.new_bank(), self.posted("100.00"), self.posted("50.00")
        booking = self.book(account, "2026-12-11", -150, self.pay(account, 100, [(first, 100)]))
        self.link(booking, "Payment Entry", self.pay(account, 50, [(second, 50)]).name)
        self.assertEqual(self.shares(account), sorted([
            (first.billcraft_id, "2026-12-11", -100, -100), (second.billcraft_id, "2026-12-11", -50, -50)]))

    def test_bookings_that_share_a_payment_of_several_invoices_are_not_split_by_a_guess(self):
        account, first, second = self.new_bank(), self.posted("100.00"), self.posted("50.00")
        payment = self.pay(account, 150, [(first, 100), (second, 50)])
        self.book(account, "2026-12-11", -90, payment)
        self.book(account, "2026-12-12", -60, payment)
        self.assertEqual(self.shares(account), [])
        self.assertEqual(self.settled(first), (0, 0))

    def test_an_overpayment_is_not_assigned_to_the_invoice(self):
        account, invoice = self.new_bank(), self.posted("100.00")
        self.book(account, "2026-12-11", -130, self.pay(account, 130, [(invoice, 100)]))
        self.assertEqual(self.shares(account), [(invoice.billcraft_id, "2026-12-11", -100, -100)])
        self.assertEqual(self.settled(invoice), (0, 0))
        [booking] = self.bank("booked_transactions", account)
        self.assertEqual(Decimal(booking["amount"]["amount"]), -130)

    def test_a_discounted_payment_counts_with_its_cash(self):
        account, invoice = self.new_bank(), self.posted("100.00")
        self.book(account, "2026-07-30", -98, self.pay(account, 98, [(invoice, 100)], [-2]))
        self.assertEqual(self.shares(account), [(invoice.billcraft_id, "2026-07-30", -98, -98)])

    def test_each_booking_of_a_discounted_payment_counts_with_its_cash(self):
        account, invoice = self.new_bank(), self.posted("100.00")
        payment = self.pay(account, 98, [(invoice, 100)], [-2])
        self.book(account, "2026-07-30", -40, payment)
        self.book(account, "2026-08-02", -58, payment)
        id = invoice.billcraft_id
        self.assertEqual(self.shares(account), [(id, "2026-07-30", -40, -40), (id, "2026-08-02", -58, -58)])

    def test_a_discounted_payment_with_an_unapplied_remainder_has_no_known_share(self):
        for amounts in ((-40, -58), (-98,)):
            with self.subTest(amounts=amounts):
                account, invoice = self.new_bank(), self.posted("100.00")
                payment = self.pay(account, 98, [(invoice, 100)], [-4])
                self.assertEqual(payment.unallocated_amount, 2)
                for amount in amounts:
                    self.book(account, "2026-12-11", amount, payment)
                self.assertEqual(self.shares(account), [])

    def test_a_fee_in_a_payment_is_not_assigned_to_the_invoice(self):
        account, invoice = self.new_bank(), self.posted("100.00")
        payment = self.pay(account, 103, [(invoice, 100)], [3])
        booking = self.book(account, "2026-12-11", -103, payment)
        self.assertEqual(self.shares(account), [(invoice.billcraft_id, "2026-12-11", -100, -100)])
        booking.reload()
        booking.remove_payment_entries()
        self.book(account, "2026-12-12", -40, payment)
        self.assertEqual(self.shares(account), [])

    def test_a_payment_with_a_fee_and_a_discount_has_no_known_share(self):
        account, invoice = self.new_bank(), self.posted("100.00")
        self.book(account, "2026-12-11", -98, self.pay(account, 98, [(invoice, 100)], [3, -5]))
        self.assertEqual(self.shares(account), [])

    def test_a_discount_for_several_invoices_is_not_split_by_a_guess(self):
        account, first, second = self.new_bank(), self.posted("100.00"), self.posted("50.00")
        self.book(account, "2026-12-11", -147, self.pay(account, 147, [(first, 100), (second, 50)], [-3]))
        self.assertEqual(self.shares(account), [])

    def credit(self, invoice, amount, **values):
        from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import make_debit_note

        note = make_debit_note(invoice.name)
        note.update({"bill_no": new("C"), "set_posting_time": 1, "posting_date": invoice.posting_date, **values})
        note.items[0].update({"qty": -1, "rate": amount})
        return note.insert().submit()

    def test_a_credit_note_counts_as_credited_and_not_as_paid(self):
        account, invoice = self.new_bank(), self.posted("100.00")
        self.credit(invoice, 30, update_outstanding_for_self=0)
        self.assertEqual(self.settled(invoice), (70, 30))
        invoice.reload()
        self.book(account, "2026-12-11", -70, self.pay(account, 70, [(invoice, 70)]))
        self.assertEqual(self.shares(account), [(invoice.billcraft_id, "2026-12-11", -70, -70)])
        self.assertEqual(self.settled(invoice), (0, 30))

    def refund(self, account, amount, shares, received=None, deductions=()):
        """Money back from the supplier. ERPNext has a negative amount for each credit note."""
        first = shares[0][0]
        rate = 1 if received is None else amount / received
        payment = frappe.get_doc({
            "doctype": "Payment Entry", "payment_type": "Receive", "company": first.company, "party_type": "Supplier",
            "party": first.supplier, "posting_date": "2026-12-12", "paid_from": first.credit_to,
            "paid_to": account.account, "paid_amount": amount,
            "received_amount": amount if received is None else received,
            "source_exchange_rate": 1, "target_exchange_rate": rate,
            "reference_no": new("bank-ref"), "reference_date": "2026-12-12",
            "references": [{"reference_doctype": INVOICE, "reference_name": invoice.name, "allocated_amount": share}
                           for invoice, share in shares],
            "deductions": [{"account": frappe.db.get_value("Company", first.company, "default_expense_account"),
                            "cost_center": first.items[0].cost_center, "amount": value} for value in deductions],
        })
        return payment.insert().submit()

    def credited(self, amount, invoiced="100.00", **values):
        """A posted credit note that is still open, and the invoice that it names."""
        invoice = self.posted(invoiced)
        return self.credit(invoice, amount, update_outstanding_for_self=1, **values), invoice

    def reconcile(self, invoice, note):
        tool = frappe.get_doc({"doctype": "Payment Reconciliation", "company": invoice.company, "party_type": "Supplier",
                               "party": invoice.supplier, "receivable_payable_account": invoice.credit_to,
                               "payment_name": note.name, "invoice_name": invoice.name})  # fmt: skip
        tool.get_unreconciled_entries()
        tool.allocate_entries(frappe._dict(
            invoices=[row.as_dict() for row in tool.invoices if row.invoice_number == invoice.name],
            payments=[row.as_dict() for row in tool.payments if row.reference_name == note.name]))
        self.assertTrue(tool.allocation)
        tool.reconcile()

    def test_a_refund_is_reported_for_the_credit_note_until_its_match_is_undone(self):
        account, (note, invoice) = self.new_bank(), self.credited(30)
        self.assertEqual(self.settled(note), (30, 0))
        payment = self.refund(account, 30, [(note, -30)])
        booking = self.book(account, "2026-12-13", 30, payment)
        found = [(note.billcraft_id, "2026-12-13", 30, 30)]
        self.assertEqual((self.refunds(account), self.shares(account)), (found, []))
        self.assertEqual((self.settled(note), self.settled(invoice)), ((0, 0), (100, 0)))
        [before] = self.bank("confirmed_allocations", account)
        # An older adapter would take the credit note for an invoice.
        self.assertEqual(self.bank("confirmed_allocations", account, credit_notes=""), [])
        self.assertNotIn("settlement", self.read({"id": note.billcraft_id}, {"credit_notes": ""}))
        self.assertIn("settlement", self.read({"id": invoice.billcraft_id}, {"credit_notes": ""}))

        booking.reload()
        booking.remove_payment_entries()
        self.assertEqual((self.refunds(account), self.refunds(account, "retracted")), ([], found))
        [removed] = self.bank("confirmed_allocations", account)
        self.assertEqual((removed["id"], removed["kind"]), (before["id"], "credit_note"))
        self.assertEqual(self.bank("confirmed_allocations", account, credit_notes=""), [])
        self.link(booking, "Payment Entry", payment.name)
        self.assertEqual((self.refunds(account), self.refunds(account, "retracted")), (found, []))
        payment.reload()
        payment.cancel()
        self.assertEqual((self.refunds(account), self.refunds(account, "retracted")), ([], found))
        self.assertEqual(self.settled(note), (30, 0))

    def test_partial_and_split_refunds_count_with_their_amounts(self):
        account, (note, _) = self.new_bank(), self.credited(30)
        id = note.billcraft_id
        self.book(account, "2026-12-13", 10, self.refund(account, 10, [(note, -10)]))
        self.assertEqual((self.refunds(account), self.settled(note)), ([(id, "2026-12-13", 10, 10)], (20, 0)))
        rest = self.refund(account, 20, [(note, -20)])
        self.book(account, "2026-12-14", 15, rest)
        self.book(account, "2026-12-15", 5, rest)
        self.assertEqual(self.refunds(account), [
            (id, "2026-12-13", 10, 10), (id, "2026-12-14", 15, 15), (id, "2026-12-15", 5, 5)])
        self.assertEqual(self.settled(note), (0, 0))

    def test_one_refund_can_cover_several_credit_notes(self):
        account, (first, invoice) = self.new_bank(), self.credited(30)
        second = self.credit(invoice, 20, update_outstanding_for_self=1)
        payment = self.refund(account, 50, [(first, -30), (second, -20)])
        booking = self.book(account, "2026-12-13", 50, payment)
        self.assertEqual(self.refunds(account), sorted([
            (first.billcraft_id, "2026-12-13", 30, 30), (second.billcraft_id, "2026-12-13", 20, 20)]))
        booking.reload()
        booking.remove_payment_entries()
        self.book(account, "2026-12-14", 25, payment)
        self.assertEqual(self.refunds(account), [])

    def test_a_refund_in_another_currency_counts_in_the_currency_of_the_credit_note(self):
        self.usd_rate()
        note, _ = self.credited(30)
        account = admin.create_bank_account(note.company, new("USD Refunds"), currency="USD")
        payment = self.refund(account, 30, [(note, -30)], received=37.5)
        booking = admin.insert("Bank Transaction", bank_account=account.name, date="2026-12-13", currency="USD",
                               deposit=37.5)
        booking.submit()
        self.link(booking, "Payment Entry", payment.name)
        [found] = self.bank("confirmed_allocations", account)
        self.assertEqual((found["invoice"], found["kind"], found["bank_amount"], found["invoice_amount"]),
                         (note.billcraft_id, "credit_note", money("37.50", "USD"), money("30.00")))
        self.assertEqual(self.settled(note), (0, 0))

    def test_a_refund_with_a_fee_has_no_known_open_amount(self):
        account, (note, _) = self.new_bank(), self.credited(30)
        self.book(account, "2026-12-13", 29, self.refund(account, 29, [(note, -30)], deductions=[1]))
        self.assertEqual(self.refunds(account), [(note.billcraft_id, "2026-12-13", 29, 29)])
        self.assertIsNone(self.settled(note))

    def test_an_assigned_credit_note_is_not_refunded(self):
        invoice = self.posted("100.00")
        # Without its own open amount, ERPNext takes the credit note off the invoice at once.
        note = self.credit(invoice, 30, update_outstanding_for_self=0)
        self.assertEqual((note.outstanding_amount, self.settled(note), self.settled(invoice)), (0, (0, 30), (70, 30)))
        account, (later, other) = self.new_bank(), self.credited(30)
        self.reconcile(other, later)
        self.assertEqual((self.settled(later), self.settled(other)), ((0, 30), (70, 30)))
        other.reload()
        self.book(account, "2026-12-13", -70, self.pay(account, 70, [(other, 70)]))
        self.assertEqual((self.shares(account), self.refunds(account)),
                         ([(other.billcraft_id, "2026-12-13", -70, -70)], []))
        self.assertEqual((self.settled(later), self.settled(other)), ((0, 30), (0, 30)))

    def test_one_payment_for_an_invoice_minus_a_credit_note(self):
        account, (note, invoice) = self.new_bank(), self.credited(30)
        payment = self.pay(account, 70, [(invoice, 100), (note, -30)])
        self.book(account, "2026-12-13", -40, payment)
        self.book(account, "2026-12-14", -30, payment)
        self.assertEqual((self.shares(account), self.refunds(account)), (
            [(invoice.billcraft_id, "2026-12-13", -40, -40), (invoice.billcraft_id, "2026-12-14", -30, -30)], []))
        self.assertEqual((self.settled(invoice), self.settled(note)), ((0, 30), (0, 30)))

    def test_a_credit_note_is_not_assigned_after_its_invoice_was_unreconciled(self):
        account, (note, invoice) = self.new_bank(), self.credited(30)
        payment = self.pay(account, 70, [(invoice, 100), (note, -30)])
        undo = frappe.get_doc({"doctype": "Unreconcile Payment", "company": invoice.company,
                               "voucher_type": "Payment Entry", "voucher_no": payment.name})
        undo.add_references()
        undo.allocations = [row for row in undo.allocations if row.reference_name == invoice.name]
        undo.insert().submit()
        self.assertEqual((self.settled(invoice), self.settled(note)), ((100, 0), None))

    def test_a_payment_of_several_invoices_minus_a_credit_note_is_not_split_by_a_guess(self):
        account, second, (note, first) = self.new_bank(), self.posted("50.00"), self.credited(30)
        self.book(account, "2026-12-13", -120, self.pay(account, 120, [(first, 100), (second, 50), (note, -30)]))
        self.assertEqual((self.shares(account), self.refunds(account)), ([], []))
        self.assertEqual((self.settled(first), self.settled(second), self.settled(note)), (None, None, (0, 30)))

    def assigned(self, invoice):
        """What is assigned to an invoice or credit note: the ID, number and amount of each other side."""
        self.commit()
        found = self.read({"id": invoice.billcraft_id}).get("assignments")
        return found and sorted((row["id"], row["invoice_number"], Decimal(row["amount"]["amount"])) for row in found)

    def side(self, invoice, amount):
        return invoice.billcraft_id, invoice.bill_no, amount

    def unreconcile(self, voucher, *invoices):
        undo = frappe.get_doc({"doctype": "Unreconcile Payment", "company": voucher.company,
                               "voucher_type": voucher.doctype, "voucher_no": voucher.name})
        undo.add_references()
        undo.allocations = [row for row in undo.allocations if row.reference_name in [doc.name for doc in invoices]]
        self.assertTrue(undo.allocations)
        return undo.insert()

    def journal(self, *notes):
        rows = frappe.get_all("Journal Entry Account", {"reference_name": ["in", [note.name for note in notes]]},
                              pluck="parent")
        return frappe.get_doc("Journal Entry", rows[0])

    def test_assignments_name_both_sides_until_they_are_undone(self):
        note, first = self.credited(130)
        # Return Against alone assigns nothing.
        self.assertEqual((note.return_against, self.assigned(note), self.assigned(first)), (first.name, [], []))
        second = self.posted("50.00")
        for invoice in (first, second):
            self.reconcile(invoice, note)
        self.assertEqual(self.assigned(note), sorted([self.side(first, 100), self.side(second, 30)]))
        self.assertEqual((self.assigned(first), self.assigned(second)),
                         ([self.side(note, 100)], [self.side(note, 30)]))
        # Several credit notes for one invoice.
        other = self.credit(second, 15, update_outstanding_for_self=1)
        self.reconcile(second, other)
        self.assertEqual(self.assigned(second), sorted([self.side(note, 30), self.side(other, 15)]))
        [row] = self.read({"id": other.billcraft_id})["assignments"]
        self.assertEqual(row["url"], self.read({"id": second.billcraft_id})["url"])
        self.assertEqual(row["amount"], money("15.00"))

        self.journal(other).cancel()
        self.assertEqual((self.assigned(second), self.assigned(other)), ([self.side(note, 30)], []))
        # The account cannot read them through another company.
        status, reply = send("invoice", {"company": SETTINGS["other_company"], "id": note.billcraft_id,
                                         "credit_notes": "1"})
        self.assertNotIn("assignments", json.dumps(reply), status)

    def test_a_credit_note_without_its_own_open_amount_is_assigned_on_submission(self):
        invoice = self.posted("100.00")
        note = self.credit(invoice, 30, update_outstanding_for_self=0)
        self.assertEqual((self.assigned(note), self.assigned(invoice)),
                         ([self.side(invoice, 30)], [self.side(note, 30)]))
        note.reload()
        note.cancel()
        self.assertEqual(self.assigned(invoice), [])

    def test_only_a_recorded_share_is_an_assignment(self):
        account, second, (note, first) = self.new_bank(), self.posted("50.00"), self.credited(30)
        self.book(account, "2026-12-13", -120, self.pay(account, 120, [(first, 100), (second, 50), (note, -30)]))
        self.assertEqual([self.assigned(doc) for doc in (first, second, note)], [[], [], []])
        # One journal entry for two credit notes and two invoices does not say which belongs to which.
        third, (one, fourth) = self.posted("50.00"), self.credited(30)
        two = self.credit(third, 20, update_outstanding_for_self=1)
        rows = [(fourth, "debit", 25), (third, "debit", 25), (one, "credit", 30), (two, "credit", 20)]
        admin.insert(
            "Journal Entry", voucher_type="Debit Note", company=note.company, posting_date="2026-12-12", accounts=[
                {"account": doc.credit_to, "party_type": "Supplier", "party": doc.supplier, "reference_type": INVOICE,
                 "reference_name": doc.name, f"{column}_in_account_currency": value} for doc, column, value in rows],
        ).submit()  # fmt: skip
        self.assertEqual([self.assigned(doc) for doc in (one, two, third, fourth)], [[], [], [], []])

    def test_a_draft_has_no_assignments(self):
        _, sent = self.create()
        self.assertNotIn("assignments", self.read(sent))

    def test_a_refund_is_no_payment_of_the_invoice(self):
        account, invoice = self.new_bank(), self.posted("100.00")
        self.book(account, "2026-12-11", -100, self.pay(account, 100, [(invoice, 100)]))
        note = self.credit(invoice, 30, update_outstanding_for_self=1)
        refund = self.refund(account, 30, [(note, -30)])
        self.book(account, "2026-12-13", 30, refund)
        self.assertEqual(self.shares(account), [(invoice.billcraft_id, "2026-12-11", -100, -100)])
        self.assertEqual(self.settled(invoice), (0, 0))
        amounts = {row["booking_date"]: Decimal(row["amount"]["amount"]) for row in self.bank("booked_transactions", account)}
        self.assertEqual(amounts, {"2026-12-11": -100, "2026-12-13": 30})

    def test_a_returned_payment_names_the_booking_that_it_reverses(self):
        account, invoice = self.new_bank(), self.posted("100.00")
        payment = self.pay(account, 100, [(invoice, 100)])
        outgoing = self.book(account, "2026-12-11", -100, payment)
        self.assertEqual(len(self.shares(account)), 1)
        outgoing.reload()
        outgoing.remove_payment_entries()
        payment.reload()
        payment.cancel()
        incoming = self.book(account, "2026-12-14", 100)
        self.link(incoming, "Bank Transaction", outgoing.name)
        rows = {row["id"]: (row["status"], row["reverses"]) for row in self.bank("booked_transactions", account)}
        self.assertEqual(rows, {outgoing.billcraft_id: ("confirmed", None),
                                incoming.billcraft_id: ("reversed", outgoing.billcraft_id)})
        self.assertEqual(self.shares(account), [])
        self.assertEqual(self.shares(account, "retracted"), [(invoice.billcraft_id, "2026-12-11", -100, -100)])
        self.assertEqual(self.settled(invoice), (100, 0))

    def test_a_payment_without_a_booking_is_not_confirmed(self):
        account, invoice = self.new_bank(), self.posted("100.00")
        self.book(account, "2026-12-11", -100)
        self.pay(account, 100, [(invoice, 100)])
        self.assertEqual(self.shares(account), [])
        self.assertEqual(self.settled(invoice), (0, 0))

    # Credit notes. ERPNext has them as returns with negative amounts.

    def create_credit(self, **changes):
        draft = self.draft(**{"credited_invoice": None, **changes})
        status, reply = send("credit_note", body=draft, key=new("key"))
        self.assertEqual(status, 200, reply)
        return draft, reply["invoice"]

    def update_credit(self, draft, sent, **changes):
        status, reply = send("credit_note", body={**draft, "expected": sent, **changes}, key=new("key"))
        self.assertEqual(status, 200, reply)
        return reply["invoice"]

    def test_a_credit_note_is_a_return_against_the_certain_invoice(self):
        invoice = self.posted("120.10", "2026-12-02")
        draft, sent = self.create_credit(total=money("30.00"), credited_invoice=invoice.bill_no, posting_date="2026-12-10")
        note = self.doc(sent)
        self.assertEqual((note.docstatus, note.is_return, note.return_against, note.credit_to),
                         (0, 1, invoice.name, invoice.credit_to))
        self.assertEqual((note.items[0].qty, note.grand_total), (-1, -30))
        found = self.read(sent)
        self.assertEqual((found["kind"], found["credited_invoice"], found["total"], found["subtotal"]),
                         ("credit_note", invoice.bill_no, money("30.00"), None))
        # The same number in another form stays the reviewed one.
        number = f" {invoice.bill_no.upper()}"
        sent = self.update_credit(draft, sent, credited_invoice=number)
        self.assertEqual((self.doc(sent).return_against, self.read(sent)["credited_invoice"]), (invoice.name, number))
        sent = self.update_credit(draft, sent, credited_invoice=None)
        self.assertFalse(self.doc(sent).return_against)
        self.assertIsNone(self.read(sent)["credited_invoice"])

    def test_posting_a_credit_note_leaves_its_assignment_to_the_accountant(self):
        invoice = self.posted("120.10")
        _, sent = self.create_credit(total=money("30.00"), credited_invoice=invoice.bill_no)
        self.commit()
        admin.post(sent["id"])
        self.assertEqual(self.settled(invoice), (Decimal("120.10"), 0))
        note = self.doc(sent)
        self.assertEqual((note.outstanding_amount, note.return_against), (-30, invoice.name))
        self.assertEqual(self.settled(note), (30, 0))

        self.reconcile(invoice, note)
        self.assertEqual((self.settled(invoice), self.settled(note)), ((Decimal("90.10"), 30), (0, 30)))

        # A reversal takes the credit back.
        from erpnext.accounts.doctype.journal_entry.journal_entry import make_reverse_journal_entry

        [entry] = frappe.get_all(
            "Journal Entry Account", {"reference_name": note.name, "docstatus": 1}, pluck="parent", distinct=True)
        reversal = make_reverse_journal_entry(entry)
        reversal.posting_date = frappe.utils.nowdate()
        reversal.insert().submit()
        self.assertEqual((self.settled(invoice), self.settled(note)), ((Decimal("120.10"), 0), (30, 0)))
        self.assertEqual((self.assigned(invoice), self.assigned(note)), ([], []))

    def test_another_journal_entry_is_no_credit_note(self):
        invoice = self.posted("100.00")
        expense = frappe.db.get_value("Company", invoice.company, "default_expense_account")
        admin.insert(
            "Journal Entry", voucher_type="Debit Note", company=invoice.company, posting_date="2026-12-12", accounts=[
                {"account": invoice.credit_to, "party_type": "Supplier", "party": invoice.supplier,
                 "debit_in_account_currency": 5, "reference_type": INVOICE, "reference_name": invoice.name},
                {"account": expense, "credit_in_account_currency": 5, "cost_center": invoice.items[0].cost_center},
            ]).submit()  # fmt: skip
        self.commit()
        self.assertNotIn("settlement", self.read({"id": invoice.billcraft_id}))

    def test_an_uncertain_reference_is_kept_as_a_number_only(self):
        twice = self.posted("10.00", "2026-12-02")
        other = self.posted("10.00", "2026-12-02")
        frappe.db.set_value(INVOICE, other.name, "bill_no", twice.bill_no)
        late = self.posted("10.00", "2026-12-20")
        elsewhere = self.posted("10.00", "2026-12-02")
        frappe.db.set_value(INVOICE, elsewhere.name, "supplier", self.supplier("other_vendor"))
        cancelled = self.posted("10.00", "2026-12-02")
        cancelled.cancel()
        self.commit()
        draft, _ = self.create()
        numbers = [doc.bill_no for doc in (twice, late, elsewhere, cancelled)] + [draft["invoice_number"], new("R")]
        for number in numbers:
            with self.subTest(number=numbers.index(number)):
                _, sent = self.create_credit(credited_invoice=number, posting_date="2026-12-10")
                self.assertFalse(self.doc(sent).return_against)
                self.assertEqual(self.read(sent)["credited_invoice"], number)

    def test_a_credit_note_of_the_same_day_is_not_earlier_than_its_invoice(self):
        invoice = self.posted("120.10", "2026-12-10")

        def posted_at(time, date="2026-12-10"):
            frappe.db.set_value(INVOICE, invoice.name, {"posting_date": date, "posting_time": time})
            self.commit()

        def refers(sent, time):
            note = self.doc(sent)
            self.assertEqual((note.return_against, str(note.posting_time)), (invoice.name, time))

        # ERPNext also compares the times.
        posted_at("23:59:58")
        draft, sent = self.create_credit(credited_invoice=invoice.bill_no, posting_date="2026-12-10")
        refers(sent, "23:59:58")
        posted_at("23:59:59")
        sent = self.update_credit(draft, sent, total=money("9.00"))
        refers(sent, "23:59:59")
        # A time that is late enough stays.
        posted_at("0:00:01")
        self.update_credit(draft, sent, total=money("8.00"))
        refers(sent, "23:59:59")

        # Without a reviewed date, ERPNext uses the current time.
        posted_at("23:59:59", frappe.utils.nowdate())
        _, sent = self.create_credit(credited_invoice=invoice.bill_no, posting_date=None)
        self.assertFalse(self.doc(sent).return_against)
        self.assertEqual(self.read(sent)["credited_invoice"], invoice.bill_no)

    def test_a_reference_that_a_person_has_removed_stays_away(self):
        first, second = (self.posted("10.00", "2026-12-02") for _ in range(2))
        draft, sent = self.create_credit(credited_invoice=first.bill_no, posting_date="2026-12-10")
        note = self.doc(sent)
        self.assertEqual(note.return_against, first.name)
        note.return_against = None
        note.save()
        frappe.db.commit()
        for total in ("8.00", "9.00"):
            sent = self.update_credit(draft, sent, total=money(total))
            self.assertFalse(self.doc(sent).return_against)
            self.assertEqual(self.read(sent)["credited_invoice"], first.bill_no)
        # Another reviewed number is a new decision.
        sent = self.update_credit(draft, sent, credited_invoice=second.bill_no)
        self.assertEqual(self.doc(sent).return_against, second.name)

    def test_a_reference_that_a_person_has_chosen_stays(self):
        first, second = (self.posted("10.00", "2026-12-02") for _ in range(2))
        frappe.db.set_value(INVOICE, second.name, "bill_no", first.bill_no)
        self.commit()
        draft, sent = self.create_credit(
            total=money("8.00"), credited_invoice=first.bill_no, posting_date="2026-12-10")
        note = self.doc(sent)
        note.update({"return_against": second.name, "update_outstanding_for_self": 0})
        note.save()
        frappe.db.commit()
        # The number is still the same, so BillCraft sees no edit.
        self.assertEqual(self.read(sent)["revision"], sent["revision"])
        self.update_credit(draft, sent, total=money("9.00"))
        note = self.doc(sent)
        self.assertEqual((note.return_against, note.update_outstanding_for_self, note.grand_total), (second.name, 0, -9))

    def test_a_credit_note_in_another_currency_has_the_rate_of_its_invoice(self):
        self.allow_currencies()
        for date, rate in [("2026-01-01", 0.0061), ("2026-12-05", 0.0065)]:
            admin.insert("Currency Exchange", date=date, from_currency="JPY", to_currency="EUR", exchange_rate=rate,
                         for_buying=1)
        self.commit()
        yen = {"vendor": self.foreign, "total": money("12000", "JPY", 0)}
        invoice, sent = self.create(**yen, posting_date="2026-12-01")
        self.commit()
        admin.post(sent["id"])
        later = {**yen, "posting_date": "2026-12-10"}
        draft, sent = self.create_credit(**later, credited_invoice=invoice["invoice_number"])
        note = self.doc(sent)
        self.assertEqual((note.conversion_rate, note.grand_total), (0.0061, -12000))
        self.assertTrue(note.return_against)
        self.assertEqual(self.read(sent)["total"], yen["total"])
        self.update_credit(draft, sent, credited_invoice=None)
        self.assertEqual(self.doc(sent).conversion_rate, 0.0065)
        # The rate of the invoice is enough.
        frappe.db.delete("Currency Exchange")
        self.commit()
        _, sent = self.create_credit(**later, credited_invoice=invoice["invoice_number"])
        self.assertEqual(self.doc(sent).conversion_rate, 0.0061)
        # An invoice in another currency is not the credited one for ERPNext.
        _, sent = self.create_credit(**{**later, "total": money("5.00")}, credited_invoice=invoice["invoice_number"])
        self.assertFalse(self.doc(sent).return_against)

    def test_a_credit_note_made_in_erpnext_is_reported_with_positive_amounts(self):
        invoice = self.posted("100.00")
        note = self.credit(invoice, 30, update_outstanding_for_self=1)
        self.commit()
        found = self.read({"id": note.billcraft_id})
        self.assertEqual((found["kind"], found["credited_invoice"], found["total"], found["subtotal"]),
                         ("credit_note", invoice.bill_no, money("30.00"), money("30.00")))

    def test_an_update_keeps_what_a_person_entered_on_a_credit_note(self):
        taxes = [tax("20.02", "100.08")]
        draft, sent = self.create_credit(subtotal=money("100.08"), taxes=taxes)
        account = frappe.db.get_value("Account", {"company": SETTINGS["company"], "root_type": "Expense", "is_group": 0,
                                                  "name": ["!=", self.doc(sent).items[0].expense_account]})
        note = self.doc(sent)
        note.items[0].expense_account = account
        note.save()
        frappe.db.commit()
        self.assertEqual(self.read(sent)["revision"], sent["revision"])
        sent = self.update_credit(draft, sent, invoice_number=new("C"))
        self.assertEqual(self.doc(sent).items[0].expense_account, account)
        found = self.read(sent)
        self.assertEqual((found["subtotal"], found["taxes"]), (money("100.08"), taxes))

    def test_an_invoice_keeps_the_revision_of_older_versions(self):
        from billcraft_connector.purchase_invoices import digest

        _, sent = self.create()
        found = self.read(sent)
        old = {name: value for name, value in found.items()
               if name not in ("kind", "credited_invoice", "revision", "url", "attachments")}
        self.assertEqual(found["revision"], digest(old))

    # Simultaneous requests

    def test_one_key_creates_one_invoice(self):
        draft, key = self.draft(), new("key")
        with ThreadPoolExecutor(8) as pool:
            replies = list(pool.map(lambda _: send("draft", body=draft, key=key), range(8)))
        self.assertEqual({status for status, _ in replies}, {200}, replies)
        self.assertEqual(len({json.dumps(reply) for _, reply in replies}), 1)
        self.assertEqual(frappe.db.count(INVOICE, {"billcraft_document": draft["document"]}), 1)
        self.assertEqual(frappe.db.count("BillCraft Request", {"document": draft["document"]}), 1)

    def test_one_of_several_updates_wins(self):
        draft, sent = self.create()
        with ThreadPoolExecutor(6) as pool:
            replies = list(pool.map(lambda n: self.update(draft, sent, invoice_number=f"N-{n}"), range(6)))
        self.assertEqual(sorted(status for status, _ in replies), [200, 409, 409, 409, 409, 409], replies)
        winner = [status for status, _ in replies].index(200)
        self.assertEqual(self.read(sent)["invoice_number"], f"N-{winner}")

    def test_an_update_waits_for_a_person_and_sees_the_edit(self):
        draft, sent = self.create()
        invoice = self.doc(sent)
        invoice.bill_no = "edited"
        invoice.save()  # Holds the row until the commit.
        replies = []
        request = threading.Thread(target=lambda: replies.append(self.update(draft, sent)))
        request.start()
        request.join(2)
        self.assertTrue(request.is_alive(), replies)
        frappe.db.commit()
        request.join()
        self.refused(409, replies[0])
        self.assertEqual(self.read(sent)["invoice_number"], "edited")

    def test_an_invoice_that_disappears_while_waiting_is_a_conflict(self):
        for again in (False, True):
            draft, sent = self.create()
            invoice = self.doc(sent)
            name = invoice.name
            invoice.delete()
            if again:
                # ERPNext gives the number, and here also the document, to another draft.
                copy = frappe.copy_doc(invoice)
                copy.insert()
                self.assertEqual(copy.name, name)
            with ThreadPoolExecutor(2) as pool:
                replies = [pool.submit(self.update, draft, sent), pool.submit(self.upload, draft, sent, PDF)]
                time.sleep(2)
                self.assertFalse(any(reply.done() for reply in replies))
                frappe.db.commit()
            for reply in replies:
                self.refused(409, reply.result())

    def test_the_database_refuses_a_second_log_entry(self):
        self.create()
        row = frappe.get_last_doc("BillCraft Request")
        with self.assertRaises(frappe.DuplicateEntryError):
            frappe.copy_doc(row).insert(set_name=row.name)

    # Revisions

    def test_only_edits_of_values_change_the_revision(self):
        draft, sent = self.create()
        invoice = self.doc(sent)
        invoice.add_comment("Comment", "Looks good")
        invoice.remarks = "A note"
        invoice.save()
        frappe.db.commit()
        self.assertEqual(self.upload(draft, sent, PDF)[0], 200)
        self.assertEqual(self.read(sent)["revision"], sent["revision"])
        seen = {sent["revision"]}
        for edit in [{"bill_no": "X-1"}, {"due_date": "2026-12-20", "payment_schedule": []},
                     {"set_posting_time": 1, "posting_date": "2026-12-28"},
                     {"supplier": self.supplier("other_vendor"), "supplier_address": None, "contact_person": None}]:
            invoice = self.doc(sent)
            invoice.update(edit)
            invoice.save()
            frappe.db.commit()
            seen.add(self.read(sent)["revision"])
        self.assertEqual(len(seen), 5)
        found = self.read(sent)
        self.assertEqual((found["invoice_number"], found["due_date"], found["posting_date"], found["vendor"]),
                         ("X-1", "2026-12-20", "2026-12-28", SETTINGS["other_vendor"]))
        self.refused(409, self.update(draft, sent))

    def supplier(self, key):
        return frappe.db.get_value("Supplier", {"billcraft_id": SETTINGS[key]})

    def test_reviewed_taxes_end_when_the_amounts_change(self):
        taxes = [tax("20.02", "100.08")]
        _, sent = self.create(subtotal=money("100.08"), taxes=taxes)
        found = self.read(sent)
        self.assertEqual((found["subtotal"], found["taxes"]), (money("100.08"), taxes))
        invoice = self.doc(sent)
        invoice.items[0].rate = 50
        invoice.set("payment_schedule", [])
        invoice.save()
        frappe.db.commit()
        found = self.read(sent)
        self.assertEqual(found["subtotal"], money("50.00"))
        self.assertNotEqual(found["taxes"], taxes)

    def test_the_posting_date_stays_open_until_someone_sets_it(self):
        draft, sent = self.create()
        self.assertIsNone(self.read(sent)["posting_date"])
        status, reply = self.update(draft, sent, posting_date="2026-12-10")
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.read(sent)["posting_date"], "2026-12-10")
        self.assertEqual(self.doc(sent).set_posting_time, 1)

    # Amounts

    def test_amounts_follow_the_currency_and_need_a_rate(self):
        self.allow_currencies()
        setting = "allow_multi_currency_invoices_against_single_party_account"
        frappe.db.set_single_value("Accounts Settings", setting, 0)
        self.commit()
        self.refused(400, send("draft", body=self.draft(vendor=self.foreign, total=money("5.125", "KWD", 3)), key=new("key")))
        for currency, rate in [("JPY", 0.0061), ("KWD", 2.8)]:
            admin.insert("Currency Exchange", date="2026-01-01", from_currency=currency, to_currency="EUR",
                         exchange_rate=rate, for_buying=1)
        self.commit()
        # ERPNext needs a payable account in the currency, or this setting.
        self.refused(400, send("draft", body=self.draft(vendor=self.foreign, total=money("12000", "JPY", 0)), key=new("key")))
        frappe.db.set_single_value("Accounts Settings", setting, 1)
        self.commit()
        for total, rate in [(money("12000", "JPY", 0), 0.0061), (money("5.120", "KWD", 3), 2.8)]:
            _, sent = self.create(vendor=self.foreign, total=total)
            self.assertEqual(self.read(sent)["total"], total)
            self.assertEqual(self.doc(sent).conversion_rate, rate)
        self.refused(400, send("draft", body=self.draft(vendor=self.foreign, total=money("1.5", "JPY", 1)), key=new("key")))
        exact = self.draft(vendor=self.foreign, total=money("5.125", "KWD", 3))
        reply = send("draft", body=exact, key=new("key"))
        if frappe.__version__.startswith("15."):
            # ERPNext 15 rounds new lines to the digits of the site, which are two here.
            self.refused(400, reply)
        else:
            self.assertEqual(self.read(reply[1]["invoice"])["total"], exact["total"])

    def test_the_payable_amount_is_not_rounded(self):
        with self.changed("Currency", "EUR", smallest_currency_fraction_value=0.05):
            _, sent = self.create(total=money("100.03"))
        invoice = self.doc(sent)
        self.assertEqual((invoice.grand_total, invoice.rounded_total, invoice.outstanding_amount), (100.03, 0, 100.03))

    def test_taxes_need_one_certain_account(self):
        amounts = {"subtotal": money("100.08"), "taxes": [tax("20.02", "100.08")]}
        company = SETTINGS["company"]
        accounts = frappe.get_all("Account", {"company": company, "account_type": "Tax", "is_group": 0}, pluck="name")
        for name in accounts:
            frappe.db.set_value("Account", name, "disabled", 1)
        self.commit()

        def lines():
            _, sent = self.create(**amounts)
            self.assertEqual(self.read(sent)["taxes"], amounts["taxes"])
            invoice = self.doc(sent)
            self.assertEqual(invoice.grand_total, 120.10)
            return invoice.net_total, [(row.account_head, row.tax_amount) for row in invoice.taxes]

        self.assertEqual(lines(), (120.10, []))
        parent = frappe.db.get_value("Account", {"company": company, "is_group": 1, "root_type": "Asset"})
        account = admin.insert("Account", account_name=new("Input Tax"), parent_account=parent, company=company,
                               account_type="Tax")
        self.commit()
        self.assertEqual(lines(), (100.08, [(account.name, 20.02)]))
        # Amounts that do not add up are not split.
        amounts["subtotal"] = money("99.00")
        self.assertEqual(lines(), (120.10, []))
        amounts["subtotal"] = money("100.08")
        with self.changed("Account", account.name, tax_rate=10):
            self.assertEqual(lines(), (120.10, []))
        second = admin.insert("Account", account_name=new("Output Tax"), parent_account=parent, company=company,
                              account_type="Tax")
        self.commit()
        self.assertEqual(lines(), (120.10, []))
        template = admin.insert("Purchase Taxes and Charges Template", title=new("Default"), company=company, is_default=1,
                                taxes=[{"charge_type": "On Net Total", "account_head": account.name, "rate": 20,
                                        "description": "Input tax"}])
        self.commit()
        self.assertEqual(lines(), (100.08, [(account.name, 20.02)]))
        # ERPNext must not add the default taxes to a total that already contains them.
        amounts.update(subtotal=None, taxes=[tax(None)])
        self.assertEqual(lines(), (120.10, []))
        template.delete()
        for doc in (account, second):
            frappe.db.set_value("Account", doc.name, "disabled", 1)
        self.commit()

    # Accounting work in ERPNext

    def test_an_update_keeps_the_lines_if_the_amounts_stay(self):
        draft, sent = self.create()
        other = frappe.db.get_value("Account", {"company": SETTINGS["company"], "root_type": "Expense", "is_group": 0,
                                                "account_name": "Travel Expenses"})
        invoice = self.doc(sent)
        invoice.items[0].expense_account = other
        invoice.save()
        frappe.db.commit()
        status, reply = self.update(draft, sent, invoice_number="N-2")
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.doc(sent).items[0].expense_account, other)
        # The revision does not cover a split that keeps the values, so the update must not undo it.
        invoice = self.doc(sent)
        invoice.items[0].rate = 100
        invoice.append("items", {**invoice.items[0].as_dict(), "name": None, "idx": 2, "rate": 20.10})
        invoice.save()
        frappe.db.commit()
        sent = reply["invoice"]
        self.assertEqual(self.read(sent)["revision"], sent["revision"])
        self.refused(409, self.update(draft, sent, total=money("99.00")))
        self.assertEqual(len(self.doc(sent).items), 2)

    def test_a_new_vendor_replaces_what_came_from_the_old_one(self):
        draft, sent = self.create()
        status, reply = self.update(draft, sent, vendor=SETTINGS["other_vendor"])
        self.assertEqual(status, 200, reply)
        invoice = self.doc(sent)
        self.assertEqual(invoice.supplier_name, frappe.db.get_value("Supplier", invoice.supplier, "supplier_name"))
        self.assertEqual(invoice.title, invoice.supplier_name)

    def account(self, name, company=None, **values):
        """The name of a new account."""
        company = company or SETTINGS["company"]
        root = values.get("root_type", "Expense")
        parent = frappe.db.get_value("Account", {"company": company, "root_type": root, "is_group": 1, "parent_account": ["is", "not set"]})
        return admin.insert("Account", account_name=new(name), company=company, parent_account=parent, **values).name

    def choose(self, vendor, *rows):
        """Choose the accounts of a supplier as a person does. The test ends without them."""
        supplier = frappe.get_doc("Supplier", self.supplier(vendor))
        supplier.set("billcraft_accounts", [
            dict(zip(("company", "invoice_account", "credit_note_account"), row)) for row in rows
        ])  # fmt: skip
        supplier.save()
        self.commit()
        if rows:
            self.addCleanup(self.choose, vendor)
        return supplier

    def line_account(self, sent):
        [line] = self.doc(sent).items
        return line.expense_account

    def test_a_supplier_has_an_account_for_invoices_and_one_for_credit_notes(self):
        company, other = SETTINGS["company"], SETTINGS["other_company"]
        costs, income = self.account("Energy"), self.account("Feed-in", root_type="Income")
        default = frappe.db.get_value("Company", company, "default_expense_account")
        self.choose("vendor", (other, self.account("Elsewhere", other), None), (company, None, income))
        self.assertEqual(self.line_account(self.create()[1]), default)
        note = self.doc(self.create_credit()[1])
        self.assertEqual((note.items[0].expense_account, note.grand_total), (income, -120.10))
        self.choose("vendor", (company, costs, income))
        self.assertEqual(self.line_account(self.create()[1]), costs)
        self.assertEqual(self.line_account(self.create_credit()[1]), income)
        self.assertEqual(self.line_account(self.create(vendor=SETTINGS["other_vendor"])[1]), default)
        # The income goes to this account.
        note.reload()
        note.submit()
        booked = frappe.db.get_value("GL Entry", {"voucher_no": note.name, "account": income}, ["debit", "credit"])
        self.assertEqual(booked, (0, 120.10))
        self.commit()

    def test_an_account_of_the_supplier_replaces_a_missing_default(self):
        costs = self.account("Energy")
        self.choose("vendor", (SETTINGS["company"], costs, None))
        with self.changed("Company", SETTINGS["company"], default_expense_account=None):
            frappe.clear_document_cache("Company", SETTINGS["company"])
            self.assertEqual(self.line_account(self.create()[1]), costs)
        frappe.clear_document_cache("Company", SETTINGS["company"])

    def test_a_disabled_account_of_the_supplier_is_refused(self):
        costs = self.account("Energy")
        self.choose("vendor", (SETTINGS["company"], costs, None))
        draft, sent = self.create()
        with self.changed("Account", costs, disabled=1):
            self.refused(400, send("draft", body=self.draft(), key=new("key")))
            self.create_credit()
            # The line of this draft stays as it is.
            status, reply = self.update(draft, sent, invoice_number=new("R"))
            self.assertEqual(status, 200, reply)
            # Other changes of the supplier, for example by the vendor sync, are still possible.
            supplier = frappe.get_doc("Supplier", self.supplier("vendor"))
            supplier.website = "https://example.com"
            supplier.save()
            self.commit()

    def test_a_new_vendor_brings_its_account_unless_a_person_has_chosen_one(self):
        company = SETTINGS["company"]
        first, second = self.account("First"), self.account("Second")
        default = frappe.db.get_value("Company", company, "default_expense_account")
        draft, sent = self.create()
        self.choose("other_vendor", (company, second, None))

        def save(**changes):
            status, reply = self.update(draft, sent, **changes)
            self.assertEqual(status, 200, reply)
            return reply["invoice"]

        sent = save(vendor=SETTINGS["other_vendor"])
        self.assertEqual(self.line_account(sent), second)
        sent = save()
        self.assertEqual(self.line_account(sent), default)
        # A setting that is changed later does not change the draft.
        self.choose("vendor", (company, first, None))
        sent = save(total=money("99.00"))
        self.assertEqual(self.line_account(sent), default)
        sent = save(vendor=SETTINGS["other_vendor"], total=money("98.00"))
        self.assertEqual(self.line_account(sent), second)
        invoice = self.doc(sent)
        invoice.items[0].expense_account = chosen = self.account("Chosen")
        invoice.save()
        self.commit()
        self.assertEqual(self.line_account(save()), chosen)

    def test_a_supplier_only_takes_accounts_that_a_draft_can_use(self):
        company, other = SETTINGS["company"], SETTINGS["other_company"]
        costs = self.account("Energy")
        payable = frappe.db.get_value("Account", {"company": company, "account_type": "Payable", "is_group": 0})
        group = frappe.db.get_value("Account", {"company": company, "root_type": "Expense", "is_group": 1})
        for rows in ([(other, costs, None)], [(company, None, payable)], [(company, group, None)],
                     [(company, costs, None), (company, None, costs)]):
            with self.subTest(rows=rows), self.assertRaises(frappe.ValidationError):
                self.choose("vendor", *rows)
            frappe.db.rollback()

    def test_a_company_can_be_deleted_with_its_accounts_of_a_supplier(self):
        company = admin.insert("Company", company_name=new("Gone"), abbr=new("G")[-6:], country="Austria", default_currency="EUR")
        supplier = self.choose("vendor", (company.name, self.account("Energy", company.name), None))
        frappe.delete_doc("Company", company.name)
        self.commit()
        self.assertEqual(supplier.reload().billcraft_accounts, [])

    def test_the_accounts_of_another_company_do_not_hide_a_supplier(self):
        other = SETTINGS["other_company"]
        self.choose("vendor", (other, self.account("Elsewhere", other), None))
        # The service account can only use the first company.
        status, reply = send("search", {"company": SETTINGS["company"], "kind": "vendor", "text": "Example & Co"})
        self.assertEqual((status, reply.get("items", [{}])[0].get("id")), (200, SETTINGS["vendor"]), reply)
        self.create()

    def test_payment_terms_do_not_replace_the_due_date(self):
        term = admin.insert("Payment Term", payment_term_name=new("Term"), invoice_portion=100,
                            due_date_based_on="Day(s) after invoice date", credit_days=60)
        terms = admin.insert("Payment Terms Template", template_name=new("Terms"),
                             terms=[{"payment_term": term.name, "invoice_portion": 100, "credit_days": 60,
                                     "due_date_based_on": "Day(s) after invoice date"}])
        with self.changed("Supplier", self.supplier("vendor"), payment_terms=terms.name):
            _, dated = self.create()
            _, undated = self.create(due_date=None)
        self.assertEqual(self.read(dated)["due_date"], "2026-12-15")
        self.assertEqual(self.read(undated)["due_date"], "2027-01-30")

    def test_an_update_keeps_an_unaffected_payment_schedule(self):
        draft, sent = self.create()
        invoice = self.doc(sent)
        invoice.set("payment_schedule", [])
        for due_date, portion in [("2026-12-10", 40), ("2026-12-15", 60)]:
            invoice.append("payment_schedule", {"due_date": due_date, "invoice_portion": portion})
        invoice.save()
        frappe.db.commit()
        self.assertEqual(self.read(sent)["revision"], sent["revision"])
        status, reply = self.update(draft, sent, invoice_number="N-2")
        self.assertEqual(status, 200, reply)
        portions = [row.invoice_portion for row in self.doc(sent).payment_schedule]
        self.assertEqual(portions, [40, 60])
        for change in [{"total": money("99.00")}, {"due_date": "2026-12-20"}, {"due_date": None},
                       {"vendor": SETTINGS["other_vendor"]}]:
            self.refused(409, self.update(draft, reply["invoice"], **change))
        self.assertEqual([row.invoice_portion for row in self.doc(sent).payment_schedule], portions)

    def test_an_update_keeps_the_payment_terms_while_no_due_date_is_known(self):
        draft, sent = self.create(due_date=None)
        terms = admin.insert("Payment Terms Template", template_name=new("Terms"),
                             terms=[{"invoice_portion": 100, "credit_days": 40,
                                     "due_date_based_on": "Day(s) after invoice date"}])
        self.commit()
        invoice = self.doc(sent)
        invoice.update({"payment_terms_template": terms.name, "due_date": None, "payment_schedule": []})
        invoice.save()
        frappe.db.commit()
        edited = self.read(sent)
        self.assertEqual(edited["due_date"], "2027-01-10")
        expected = {"id": sent["id"], "revision": edited["revision"]}
        status, reply = self.update(draft, expected, invoice_number="N-2")
        self.assertEqual(status, 200, reply)
        invoice = self.doc(sent)
        self.assertEqual((str(invoice.due_date), invoice.payment_terms_template), ("2027-01-10", terms.name))
        # A known due date takes priority again.
        status, reply = self.update(draft, reply["invoice"], due_date="2026-12-15")
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.read(sent)["due_date"], "2026-12-15")

    def test_a_new_posting_date_gets_its_own_exchange_rate(self):
        self.allow_currencies()
        for day, rate in [("2026-12-01", 0.005), ("2026-12-10", 0.006)]:
            admin.insert("Currency Exchange", date=day, from_currency="JPY", to_currency="EUR", exchange_rate=rate,
                         for_buying=1)
        self.commit()
        draft, sent = self.create(vendor=self.foreign, total=money("12000", "JPY", 0), posting_date="2026-12-05")
        self.assertEqual(self.doc(sent).conversion_rate, 0.005)
        status, reply = self.update(draft, sent, posting_date="2026-12-12")
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.doc(sent).conversion_rate, 0.006)
        # A rate that a person has entered stays while the date does.
        invoice = self.doc(sent)
        invoice.conversion_rate = 0.0055
        invoice.save()
        frappe.db.commit()
        status, reply = self.update(draft, reply["invoice"], posting_date="2026-12-12", invoice_number="N-2")
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.doc(sent).conversion_rate, 0.0055)
        # The digits also follow a new currency.
        status, reply = self.update(draft, reply["invoice"], total=money("5.12"), posting_date="2026-12-12")
        self.assertEqual(status, 200, reply)
        found = self.read(sent)
        self.assertEqual((found["total"], found["revision"]), (money("5.12"), reply["invoice"]["revision"]))
        status, reply = self.update(draft, reply["invoice"], posting_date="2026-12-12")
        self.assertEqual(status, 200, reply)
        found = self.read(sent)
        self.assertEqual((found["total"], found["revision"]), (draft["total"], reply["invoice"]["revision"]))

    def test_an_entered_exchange_rate_stays_while_the_posting_date_is_open(self):
        self.allow_currencies()
        admin.insert("Currency Exchange", date="2026-12-01", from_currency="JPY", to_currency="EUR", exchange_rate=0.005,
                     for_buying=1)
        self.commit()
        draft, sent = self.create(vendor=self.foreign, total=money("12000", "JPY", 0), posting_date=None)
        invoice = self.doc(sent)
        invoice.conversion_rate = 0.0055
        invoice.save()
        # As if the update came on a later day.
        invoice.db_set("posting_date", frappe.utils.add_days(frappe.utils.nowdate(), -1))
        frappe.db.commit()
        status, reply = self.update(draft, sent, invoice_number="N-2")
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.doc(sent).conversion_rate, 0.0055)

    def allow_currencies(self):
        """Use other currencies with their own digits, stored rates only, and a new supplier."""
        self.addCleanup(self.commit)
        self.addCleanup(frappe.db.delete, "Currency Exchange")
        self.addCleanup(frappe.db.set_single_value, "Accounts Settings",
                        "allow_multi_currency_invoices_against_single_party_account", 0)
        # ERPNext only checks the payable account of suppliers without postings.
        self.foreign = admin.supplier(new("Foreign")).billcraft_id
        for currency in ("JPY", "KWD"):
            frappe.db.set_value("Currency", currency, "enabled", 1)
        frappe.db.set_single_value("Currency Exchange Settings", "disabled", 1)
        frappe.db.set_single_value("System Settings", "use_number_format_from_currency", 1)
        frappe.db.set_single_value("Accounts Settings", "allow_multi_currency_invoices_against_single_party_account", 1)
        self.commit()

    # What ERPNext holds

    def test_rounding_in_erpnext_changes_the_total(self):
        _, sent = self.create(total=money("100.03"))
        with self.changed("Currency", "EUR", smallest_currency_fraction_value=0.05):
            invoice = self.doc(sent)
            invoice.disable_rounded_total = 0
            invoice.save()
            frappe.db.commit()
        found = self.read(sent)
        self.assertEqual(found["total"], money("100.05"))
        self.assertNotEqual(found["revision"], sent["revision"])

    def test_taxes_of_erpnext_include_the_discount(self):
        _, sent = self.create()
        # ERPNext 16 uses the last rate for all rows of the same account.
        filters = {"company": SETTINGS["company"], "root_type": "Expense", "is_group": 0}
        accounts = frappe.get_all("Account", filters, pluck="name", limit=3)
        invoice = self.doc(sent)
        row = {"category": "Total", "description": "Tax", "cost_center": invoice.items[0].cost_center}
        invoice.items[0].rate = 100
        invoice.append("taxes", {**row, "account_head": accounts[0], "charge_type": "On Net Total", "rate": 20, "add_deduct_tax": "Add"})
        invoice.append("taxes", {**row, "account_head": accounts[1], "charge_type": "Actual", "tax_amount": 5, "add_deduct_tax": "Deduct"})
        invoice.append("taxes", {**row, "account_head": accounts[2], "charge_type": "On Net Total", "rate": 10, "add_deduct_tax": "Deduct"})
        invoice.update({"apply_discount_on": "Net Total", "discount_amount": 10, "payment_schedule": []})
        invoice.save()
        frappe.db.commit()
        found = self.read(sent)
        self.assertEqual((found["total"], found["subtotal"]), (money("94.00"), money("90.00")))
        self.assertEqual(found["taxes"], [tax("18.00", "90.00"), tax("-5.00", rate=None), tax("-9.00", "90.00", "10")])
        # A discount on the grand total leaves the undiscounted amount in tax_amount.
        invoice = self.doc(sent)
        invoice.update({"apply_discount_on": "Grand Total", "discount_amount": 12, "payment_schedule": []})
        invoice.set("taxes", invoice.taxes[:1])
        invoice.save()
        frappe.db.commit()
        found = self.read(sent)
        self.assertEqual((found["total"], found["subtotal"]), (money("108.00"), money("90.00")))
        # ERPNext 16 does not keep the taxable amount here.
        [row] = found["taxes"]
        self.assertIn(row, [tax("18.00", "90.00"), {**tax("18.00", "90.00"), "taxable": None}])

    def test_reviewed_taxes_are_only_reported_for_the_draft_of_the_vendor(self):
        # The amounts do not add up, so ERPNext holds one gross line.
        reviewed = {"subtotal": money("99.00"), "taxes": [tax("20.02", "100.08")]}
        booked = (money("120.10"), [])
        for change in (lambda sent: admin.post(sent["id"]), self.change_vendor):
            _, sent = self.create(**reviewed)
            found = self.read(sent)
            self.assertEqual((found["subtotal"], found["taxes"]), (reviewed["subtotal"], reviewed["taxes"]))
            change(sent)
            found = self.read(sent)
            self.assertEqual((found["subtotal"], found["taxes"]), booked)
        invoice = self.doc(sent)
        invoice.submit()
        invoice.cancel()
        frappe.db.commit()
        found = self.read(sent)
        self.assertEqual((found["state"], found["subtotal"], found["taxes"]), ("cancelled", *booked))

    def change_vendor(self, sent):
        invoice = self.doc(sent)
        # The page of ERPNext removes the address of the previous supplier too.
        invoice.update({"supplier": self.supplier("other_vendor"), "supplier_address": None, "contact_person": None})
        invoice.save()
        frappe.db.commit()

    # Errors

    def test_rules_of_erpnext_end_in_a_clean_400(self):
        draft, _ = self.create()
        log = frappe.db.count("BillCraft Request")
        frappe.db.set_single_value("Accounts Settings", "check_supplier_invoice_uniqueness", 1)
        self.commit()
        again = self.draft(invoice_number=draft["invoice_number"])
        self.refused(400, send("draft", body=again, key=new("key")))
        frappe.db.set_single_value("Accounts Settings", "check_supplier_invoice_uniqueness", 0)
        self.commit()
        self.refused(400, send("draft", body=self.draft(due_date="2026-11-01"), key=new("key")))
        self.refused(400, send("draft", body=self.draft(invoice_number="x" * 200), key=new("key")))
        self.refused(400, send("draft", body=self.draft(tags=["a", "b"]), key=new("key")))
        self.refused(400, send("draft", body=self.draft(tags=[1]), key=new("key")))
        frappe.db.rollback()
        self.assertEqual(frappe.db.count("BillCraft Request"), log)
        self.assertFalse(frappe.db.exists(INVOICE, {"billcraft_document": again["document"]}))

    # Access

    def test_user_permissions_limit_suppliers(self):
        _, sent = self.create(vendor=SETTINGS["other_vendor"])
        user = "billcraft@example.com"
        permission = admin.insert("User Permission", user=user, allow="Supplier", for_value=self.supplier("vendor"))
        self.commit()
        try:
            _, reply = send("search", {"company": SETTINGS["company"], "kind": "vendor", "text": ""})
            self.assertEqual([item["id"] for item in reply["items"]], [SETTINGS["vendor"]])
            self.refused(400, send("draft", body=self.draft(vendor=SETTINGS["other_vendor"]), key=new("key")))
            self.refused(403, send("invoice", {"company": SETTINGS["company"], "id": sent["id"]}))
        finally:
            permission.delete()
            self.commit()

    def test_a_hidden_invoice_is_an_error_and_not_a_missing_one(self):
        document, number = new("doc"), new("R")
        self.create(vendor=SETTINGS["other_vendor"], document=document, invoice_number=number)
        permission = admin.insert("User Permission", user="billcraft@example.com", allow="Supplier",
                                  for_value=self.supplier("vendor"))
        self.commit()
        try:
            query = {"company": SETTINGS["company"], "document": document, "invoice_number": new("R")}
            self.refused(403, send("invoices", query))
            query.update(document=new("doc"), invoice_number=number)
            self.refused(403, send("invoices", query))
            self.refused(403, send("invoices", {**query, "vendor": SETTINGS["other_vendor"]}))
            self.assertEqual(send("invoices", {**query, "vendor": SETTINGS["vendor"]}), (200, {"matches": []}))
        finally:
            permission.delete()
            self.commit()

    def test_companies_are_separate_for_an_account_with_both(self):
        draft, sent = self.create()
        both = self.account_with_both_companies()
        query = {"company": SETTINGS["other_company"], "document": draft["document"]}
        self.assertEqual(send("invoice", {**query, "id": sent["id"]}, authorization=both), (200, {"invoice": None}))
        found = send("invoices", {**query, "invoice_number": draft["invoice_number"]}, authorization=both)
        self.assertEqual(found, (200, {"matches": []}))
        other = {**draft, "company": SETTINGS["other_company"], "expected": sent, "tags": []}
        self.refused(409, send("draft", body=other, key=new("key"), authorization=both))
        self.refused(400, send("draft", body={**other, "expected": None, "tags": draft["tags"]}, key=new("key"),
                               authorization=both))

    def only_center(self):
        """The one cost center of the other company, and requests to that company."""
        # Frappe limits how many users can be created in an hour, so these tests share one.
        both = SETTINGS.get("both_authorization") or self.account_with_both_companies()
        company, SETTINGS["both_authorization"] = SETTINGS["other_company"], both
        centers = frappe.get_all("Cost Center", {"company": company, "is_group": 0, "disabled": 0}, pluck="name")
        self.assertEqual(len(centers), 1)

        def save(draft, expected=None, name="draft", **changes):
            body = {**draft, "expected": expected, **changes}
            status, reply = send(name, body=body, key=new("key"), authorization=both)
            self.assertEqual(status, 200, reply)
            return reply["invoice"]

        def read(sent):
            return self.read(sent, {"company": company}, authorization=both)

        taxes = {"total": money("120.00"), "subtotal": money("100.00"), "taxes": [tax("20.00", "100.00")]}
        return centers[0], self.draft(company=company, tags=[], **taxes), save, read

    @contextlib.contextmanager
    def second_center(self):
        company = SETTINGS["other_company"]
        root = frappe.db.get_value("Cost Center", {"company": company, "is_group": 1})
        center = admin.insert("Cost Center", cost_center_name=new("House"), parent_cost_center=root, company=company)
        self.commit()
        try:
            yield center
        finally:
            frappe.db.rollback()
            # Drafts can still refer to it.
            frappe.db.set_value("Cost Center", center.name, "disabled", 1)
            self.commit()

    def test_the_only_cost_center_is_used_without_a_tag(self):
        center, draft, save, read = self.only_center()
        sent = save(draft)
        invoice = self.doc(sent)
        self.assertEqual({row.cost_center for row in [*invoice.items, *invoice.taxes]}, {center})
        found = read(sent)
        self.assertEqual((found["tags"], found["revision"]), ([], sent["revision"]))
        # A person can post it as it is, and that is no edit of the tags either.
        invoice.submit()
        self.commit()
        self.assertEqual((read(sent)["state"], read(sent)["tags"]), ("posted", []))

    def test_the_only_cost_center_is_used_for_a_credit_note(self):
        center, draft, save, read = self.only_center()
        sent = save({**draft, "credited_invoice": None}, name="credit_note")
        self.assertEqual(self.doc(sent).items[0].cost_center, center)
        self.assertEqual(read(sent)["tags"], [])

    def test_a_missing_tag_leaves_the_choice_between_several_cost_centers(self):
        _, sent = self.create(tags=[])
        self.assertFalse(self.doc(sent).items[0].cost_center)
        self.assertEqual(self.read(sent)["tags"], [])

    def test_an_automatic_cost_center_stays_when_a_second_one_is_added(self):
        center, draft, save, read = self.only_center()
        sent = save(draft)
        with self.second_center() as second:
            sent = save(draft, sent, total=money("60.00"), subtotal=None, taxes=[])
            self.assertEqual(self.doc(sent).items[0].cost_center, center)
            self.assertEqual(read(sent)["tags"], [])
            self.assertFalse(self.doc(save({**draft, "document": new("doc")})).items[0].cost_center)
            # What a person chooses is an edit, and a tag counts as one.
            invoice = self.doc(sent)
            invoice.items[0].cost_center = second.name
            invoice.save()
            self.commit()
            self.assertEqual(read(sent)["tags"], [second.billcraft_id])
            sent = {"id": sent["id"], "revision": read(sent)["revision"]}
            tag = frappe.db.get_value("Cost Center", center, "billcraft_id")
            sent = save(draft, sent, tags=[tag])
            self.assertEqual((self.doc(sent).items[0].cost_center, read(sent)["tags"]), (center, [tag]))

    def test_the_lines_of_an_accountant_stay_with_the_automatic_cost_center(self):
        center, draft, save, read = self.only_center()
        sent = save(draft)
        invoice = self.doc(sent)
        invoice.items[0].rate = 40
        invoice.append("items", {**{name: invoice.items[0].get(name) for name in (
            "item_name", "uom", "conversion_factor", "expense_account", "cost_center")}, "qty": 1, "rate": 60})
        invoice.save()
        self.commit()
        found = read(sent)
        self.assertEqual(found["tags"], [])
        sent = save(draft, {"id": sent["id"], "revision": found["revision"]}, due_date="2026-12-20")
        self.assertEqual([row.cost_center for row in self.doc(sent).items], [center, center])
        self.assertEqual(read(sent)["tags"], [])
        # A tag for the same cost center changes nothing on the lines, and neither does removing it.
        tag = frappe.db.get_value("Cost Center", center, "billcraft_id")
        for tags in ([tag], []):
            sent = save(draft, sent, tags=tags, due_date="2026-12-20")
            self.assertEqual([row.rate for row in self.doc(sent).items], [40, 60])
            self.assertEqual(read(sent)["tags"], tags)

    def test_an_automatic_cost_center_is_replaced_when_it_can_no_longer_be_used(self):
        center, draft, save, read = self.only_center()
        sent = save(draft)
        with self.second_center() as second, self.changed("Cost Center", center, disabled=1):
            # The lines stay, so this is still no edit of the tags.
            sent = save(draft, sent, due_date="2026-12-20")
            self.assertEqual((self.doc(sent).items[0].cost_center, read(sent)["tags"]), (center, []))
            sent = save(draft, sent, total=money("60.00"), subtotal=None, taxes=[])
            self.assertEqual((self.doc(sent).items[0].cost_center, read(sent)["tags"]), (second.name, []))

    def account_with_both_companies(self):
        email = f"{new('both')}@example.com"
        authorization = admin.account(email, admin.ROLE)
        frappe.permissions.add_user_permission("Company", SETTINGS["other_company"], email)
        self.commit()
        return authorization

    def test_an_account_without_roles_sees_nothing(self):
        user = admin.insert("User", email=f"{new('none')}@example.com", first_name="None", send_welcome_email=0)
        user.api_key, user.api_secret = new("key"), "secret"
        user.save()
        self.commit()
        account = f"token {user.api_key}:secret"
        self.refused(403, send("health", {"company": SETTINGS["company"]}, authorization=account))
        self.refused(403, send("draft", body=self.draft(), key=new("key"), authorization=account))

    # IDs

    def test_records_without_an_id_get_a_lasting_one(self):
        name = new("Imported")
        frappe.get_doc(doctype="Supplier", supplier_name=name, supplier_type="Company", name=name).db_insert()
        self.commit()
        query = {"company": SETTINGS["company"], "kind": "vendor", "text": name}
        first, again = send("search", query)[1], send("search", query)[1]
        self.assertTrue(first["items"][0]["id"])
        self.assertEqual(first, again)

    def test_the_service_period_has_its_own_fields(self):
        def dates(sent):
            invoice = self.doc(sent)
            return [value and str(value) for value in (invoice.billcraft_service_from, invoice.billcraft_service_through)]

        november, none = {"from": "2026-11-01", "through": "2026-11-30"}, [None, None]
        draft, sent = self.create(service_period=november)
        self.assertEqual(dates(sent), ["2026-11-01", "2026-11-30"])
        status, reply = self.update(draft, sent, service_period=None)
        self.assertEqual(status, 200, reply)
        self.assertEqual((dates(sent), self.read(sent)["service_period"]), (none, None))

    def test_invoices_of_older_versions_get_the_dates_of_their_service_period(self):
        november = {"from": "2026-11-01", "through": "2026-11-30"}
        _, old = self.create(service_period=november)
        _, without = self.create()
        admin.post(old["id"])
        before = self.read(old)
        name, other = self.doc(old).name, self.doc(without).name
        fields = ["billcraft_service_from", "billcraft_service_through", "modified"]
        frappe.db.set_value(INVOICE, name, dict.fromkeys(fields[:2]), update_modified=False)
        # Not every invoice comes from BillCraft.
        frappe.db.set_value(INVOICE, other, "billcraft_reviewed", "", update_modified=False)
        modified = frappe.db.get_value(INVOICE, name, "modified")
        install.prepare()
        self.commit()
        self.assertEqual([str(value) for value in frappe.db.get_value(INVOICE, name, fields)],
                         ["2026-11-01", "2026-11-30", str(modified)])
        self.assertEqual(frappe.db.get_value(INVOICE, other, fields[:2]), (None, None))
        self.assertEqual(self.read(old), before)
        found = frappe.get_all(INVOICE, {"billcraft_service_from": ["<=", "2026-11-15"],
                                         "billcraft_service_through": [">=", "2026-11-15"]}, pluck="name")
        self.assertIn(name, found)
        self.assertNotIn(other, found)

    def test_copies_and_amendments_get_their_own_id(self):
        draft, sent = self.create()
        admin.post(sent["id"])
        original = self.doc(sent)
        copy = frappe.copy_doc(original, ignore_no_copy=False)
        copy.due_date = None
        copy.insert()
        self.assertFalse(copy.billcraft_document)
        original.cancel()
        # The form of ERPNext copies every field when it amends.
        amended = frappe.copy_doc(original)
        amended.update({"amended_from": original.name, "docstatus": 0})
        amended.insert()
        frappe.db.commit()
        self.assertEqual(len({original.billcraft_id, copy.billcraft_id, amended.billcraft_id}), 3)
        query = {"company": SETTINGS["company"], "document": draft["document"], "invoice_number": draft["invoice_number"]}
        found = [(match["basis"], match["invoice"]["state"]) for match in send("invoices", query)[1]["matches"]]
        self.assertCountEqual(found, [("document", "cancelled"), ("document", "draft"), ("invoice_number", "draft")])
        self.refused(409, self.upload(draft, sent, PDF))

    def test_a_deleted_invoice_does_not_pass_its_id_on(self):
        draft, sent = self.create()
        name = self.doc(sent).name
        frappe.delete_doc(INVOICE, name)
        frappe.db.commit()
        _, second = self.create(document=draft["document"])
        self.assertEqual(self.doc(second).name, name)  # ERPNext gives out the number again.
        self.assertIsNone(self.read(sent))

    # Searching

    def test_text_is_matched_literally(self):
        for name in ("100% Pure", "100 Pure", "Under_score", "Under score", "Back\\slash"):
            if not frappe.db.exists("Supplier", {"supplier_name": name}):
                admin.supplier(name)
        self.commit()
        for text, expected in [("100%", "100% Pure"), ("r_s", "Under_score"), ("k\\s", "Back\\slash")]:
            _, reply = send("search", {"company": SETTINGS["company"], "kind": "vendor", "text": text})
            self.assertEqual([item["label"] for item in reply["items"]], [expected])
        for cursor in ("ä", ",", "," + "A" * 16, "," + "A" * 399, "x," + "A" * 1600, "," + "ä" * 400):
            query = {"company": SETTINGS["company"], "kind": "vendor", "text": "", "cursor": cursor}
            self.refused(400, send("search", query))

    def test_a_rename_between_pages_hides_and_repeats_nothing(self):
        prefix = new("Paged")
        suppliers = [admin.insert("Supplier", supplier_name=f"{prefix} {number:02}") for number in range(30)]
        self.commit()
        query = {"company": SETTINGS["company"], "kind": "vendor", "text": prefix}
        first = send("search", query)[1]
        seen = [item["id"] for item in first["items"]]
        self.assertEqual(len(seen), 25)
        # The best matches come first, here in the order of the names.
        self.assertEqual([item["label"] for item in first["items"]], [f"{prefix} {number:02}" for number in range(25)])
        # By name, the first would move behind the cursor and the second before it.
        returned = next(doc for doc in suppliers if doc.billcraft_id in seen)
        unseen = next(doc for doc in suppliers if doc.billcraft_id not in seen)
        frappe.rename_doc("Supplier", returned.name, f"zzz {returned.name}", force=True)
        frappe.rename_doc("Supplier", unseen.name, f"000 {unseen.name}", force=True)
        self.commit()
        last = send("search", {**query, "cursor": first["next_cursor"]})[1]
        seen += [item["id"] for item in last["items"]]
        self.assertIsNone(last["next_cursor"])
        self.assertCountEqual(seen, [doc.billcraft_id for doc in suppliers])

    def test_the_closest_records_come_first(self):
        text = new("Close")
        exact, start = f"{text} Ltd", f"{text} Ltd & Sons"
        for number in range(26):
            admin.insert("Supplier", supplier_name=f"A{number:02} {text} Ltd")
        numbered = admin.insert("Supplier", supplier_name=new("Zed"), tax_id=exact)
        for name in (start, exact):
            admin.insert("Supplier", supplier_name=name)
        self.commit()
        query = {"company": SETTINGS["company"], "kind": "vendor", "text": exact.lower()}
        labels, cursor = [], None
        while True:
            page = send("search", {**query, **({"cursor": cursor} if cursor else {})})[1]
            labels += [item["label"] for item in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(labels[:4], [exact, numbered.supplier_name, start, f"A00 {text} Ltd"])
        self.assertEqual((len(labels), len(set(labels))), (29, 29))

    def test_the_order_holds_for_four_pages(self):
        text = new("Rank")
        weak = [admin.insert("Supplier", supplier_name=f"A{number:03} {text}") for number in range(100)]
        start = [admin.insert("Supplier", supplier_name=f"{text} {number:02}") for number in range(26)]
        # Supplier names can be unique, but several suppliers can have the same tax number.
        exact = [admin.insert("Supplier", supplier_name=f"Z{number:02} {new('Zed')}", tax_id=text) for number in range(26)]
        self.commit()
        query = {"company": SETTINGS["company"], "kind": "vendor", "text": text.lower()}
        pages, cursors, cursor = [], [], None
        while True:
            page = send("search", {**query, **({"cursor": cursor} if cursor else {})})[1]
            pages.append([item["id"] for item in page["items"]])
            if len(pages) == 4:
                # Behind the ranked pages, a rename changes nothing either.
                for doc, name in ((weak[0], f"ZZ {text}"), (weak[99], f"000 {text}")):
                    frappe.rename_doc("Supplier", doc.name, name, force=True)
                self.commit()
            cursor = page["next_cursor"]
            if not cursor:
                break
            cursors.append(len(cursor))
        ids = [doc.billcraft_id for doc in (*exact, *start, *weak)]
        self.assertEqual(sum(pages[:4], []), ids[:100])
        self.assertEqual(sum(pages[4:], []), sorted(ids[100:]))
        self.assertEqual((len(pages), max(cursors)), (7, 1637))

    def test_numbers_match_despite_stored_spaces(self):
        _, sent = self.create()
        number = new("Spaced")
        frappe.db.set_value(INVOICE, self.doc(sent).name, "bill_no", f"  {number} ")
        frappe.db.commit()
        query = {"company": SETTINGS["company"], "document": new("doc"), "invoice_number": number.upper()}
        self.assertEqual([m["invoice"]["id"] for m in send("invoices", query)[1]["matches"]], [sent["id"]])

    def test_numbers_match_despite_other_white_space_and_a_disabled_vendor(self):
        _, sent = self.create()
        name, number = self.doc(sent).name, new("50%_off")
        query = {"company": SETTINGS["company"], "document": new("doc"), "vendor": SETTINGS["vendor"]}
        with self.changed("Supplier", self.supplier("vendor"), disabled=1):
            for stored in (f"\t{number}", f"\u00a0{number}\u2003", f"{number}\n"):
                frappe.db.set_value(INVOICE, name, "bill_no", stored)
                frappe.db.commit()
                _, reply = send("invoices", {**query, "invoice_number": f" {number.upper()}\u00a0"})
                self.assertEqual([m["invoice"]["id"] for m in reply["matches"]], [sent["id"]], repr(stored))
        for other in (number[1:], number.replace("%", "x")):
            self.assertEqual(send("invoices", {**query, "invoice_number": other})[1], {"matches": []})

    def test_the_limit_applies_to_exact_matches(self):
        number = new("L")
        _, sent = self.create(invoice_number=number)
        row = frappe.db.get_value(INVOICE, {"billcraft_id": sent["id"]}, "*", as_dict=True)
        # Newer invoices that only contain the number.
        for index in range(55):
            values = {**row, "name": f"{number}-{index}", "billcraft_id": new("id"), "bill_no": f"{number}-{index}",
                      "billcraft_document": None, "creation": "2030-01-01"}
            frappe.get_doc({"doctype": INVOICE, **values}).db_insert()
        self.commit()
        self.addCleanup(self.commit)
        self.addCleanup(frappe.db.delete, INVOICE, {"name": ["like", f"{number}-%"]})
        query = {"company": SETTINGS["company"], "document": new("doc"), "invoice_number": number}
        self.assertEqual([m["invoice"]["id"] for m in send("invoices", query)[1]["matches"]], [sent["id"]])
        frappe.db.sql(f"update `tab{INVOICE}` set bill_no = %s where name like %s", (number, f"{number}-%"))
        self.commit()
        self.assertEqual(len(send("invoices", query)[1]["matches"]), 50)

    # Originals

    def test_a_changed_name_does_not_replace_a_file(self):
        draft, sent = self.create()
        name = new("same")
        contents = {f"{name}{sign}.pdf": PDF + f"{name}{sign}".encode() for sign in "_%#?\\"}
        for file_name, content in contents.items():
            status, reply = self.upload(draft, sent, content, file_name)
            self.assertEqual(status, 200, reply)
        digests = [hashlib.sha256(content).hexdigest() for content in contents.values()]
        self.assertCountEqual([file["sha256"] for file in self.read(sent)["attachments"]], digests)

    def test_simultaneous_files_of_two_companies_stay_apart(self):
        both = self.account_with_both_companies()
        targets = [self.create(), self.create(company=SETTINGS["other_company"], tags=[], authorization=both)]
        with ThreadPoolExecutor(2) as pool:
            for _ in range(15):
                name = f"{new('race')}.pdf"
                start = threading.Barrier(2)

                def upload(number):
                    start.wait()
                    content = PDF + f"{name}-{number}".encode()
                    return content, self.upload(*targets[number], content, name, authorization=both)

                for content, (status, reply) in pool.map(upload, range(2)):
                    self.assertEqual(status, 200, reply)
                    frappe.db.rollback()
                    file = frappe.get_doc("File", reply["attachment"]["id"])
                    self.assertEqual(Path(file.get_full_path()).read_bytes(), content)

    def test_a_damaged_copy_on_disk_is_not_confirmed(self):
        first, second, content = self.create(), self.create(), PDF + new("file").encode()
        file = frappe.get_doc("File", self.upload(*first, content)[1]["attachment"]["id"])
        # Frappe uses this file again for equal content.
        Path(file.get_full_path()).write_bytes(b"damaged")
        self.refused(500, self.upload(*second, content))
        self.assertEqual(self.read(second[1])["attachments"], [])

    def test_links_use_the_address_of_the_request(self):
        _, sent = self.create()
        self.assertIsNone(self.read(sent)["url"])
        name = self.doc(sent).name
        found = self.read(sent, headers={"X-Forwarded-Proto": "https"})
        # "app" in ERPNext 15 and "desk" in ERPNext 16.
        self.assertRegex(found["url"], f"^https://127.0.0.1:8000/(app|desk)/purchase-invoice/{name}$")

    def test_files_are_private_and_never_replaced(self):
        first_draft, first = self.create()
        second_draft, second = self.create()
        name = new("same")
        replies = [
            self.upload(first_draft, first, PDF + b"one", f"../{name}.pdf"),
            self.upload(second_draft, second, PDF + b"two", f"../{name}.pdf"),
            self.upload(second_draft, second, PDF + b"one", "x" * 250 + ".pdf"),
        ]
        self.assertEqual([status for status, _ in replies], [200] * 3, replies)
        frappe.db.rollback()
        for (_, reply), end in zip(replies, (b"one", b"two", b"one")):
            file = frappe.get_doc("File", reply["attachment"]["id"])
            self.assertTrue(file.is_private)
            self.assertEqual(Path(file.get_full_path()).read_bytes(), PDF + end)
        self.assertEqual(len(self.read(second)["attachments"]), 2)

    def test_scripts_and_unreadable_files_are_refused(self):
        draft, sent = self.create()
        page = b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 9 9]/AA<</O<</S/JavaScript/JS(app)>>>>>>endobj\n"
        script = PDF.replace(b"/Kids[]/Count 0", b"/Kids[3 0 R]/Count 1").replace(b"trailer", page + b"trailer")
        for content in (script, b"%PDF-1.7 broken"):
            self.refused(400, self.upload(draft, sent, content))
        self.assertEqual(self.read(sent)["attachments"], [])


if __name__ == "__main__":
    SETTINGS.update(json.loads(sys.argv.pop(1)))
    admin.connect()
    unittest.main(verbosity=2)
