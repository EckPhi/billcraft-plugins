"""Checks that need access to ERPNext itself. test.py runs them in the container of start.py."""

import base64
import contextlib
import hashlib
import json
import sys
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import admin
import frappe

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

    def create(self, **changes):
        draft = self.draft(**changes)
        status, reply = send("draft", body=draft, key=new("key"))
        self.assertEqual(status, 200, reply)
        return draft, reply["invoice"]

    def update(self, draft, sent, **changes):
        return send("draft", body={**draft, "expected": sent, **changes}, key=new("key"))

    def refused(self, status, reply):
        self.assertEqual(reply[0], status, reply)
        # Nothing but the short text: no traceback and none of Frappe's messages.
        self.assertEqual(set(reply[1]), {"error"})

    def read(self, sent, **options):
        status, reply = send("invoice", {"company": SETTINGS["company"], "id": sent["id"]}, **options)
        self.assertEqual(status, 200, reply)
        return reply["invoice"]

    def doc(self, sent):
        frappe.db.rollback()
        return frappe.get_doc(INVOICE, {"billcraft_id": sent["id"]})

    def upload(self, draft, sent, content, file_name="R-1.pdf"):
        query = {"company": draft["company"], "document": draft["document"], "invoice": sent["id"], "file_name": file_name}
        checksum = base64.b64encode(hashlib.sha256(content).digest()).decode()
        headers = {"Content-Type": "application/pdf", "Content-Digest": f"sha-256=:{checksum}:"}
        return send("original", query, content, new("key"), headers)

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
                     {"set_posting_time": 1, "posting_date": "2026-12-28"}, {"supplier": self.supplier("other_vendor")}]:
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
        for currency in ("JPY", "KWD"):
            frappe.db.set_value("Currency", currency, "enabled", 1)
        frappe.db.set_single_value("Currency Exchange Settings", "disabled", 1)
        frappe.db.set_single_value("System Settings", "use_number_format_from_currency", 1)
        self.addCleanup(self.commit)
        # ERPNext only checks the payable account of suppliers without postings.
        vendor = admin.supplier(new("Foreign")).billcraft_id
        self.commit()
        self.refused(400, send("draft", body=self.draft(vendor=vendor, total=money("5.125", "KWD", 3)), key=new("key")))
        for currency, rate in [("JPY", 0.0061), ("KWD", 2.8)]:
            rate = admin.insert("Currency Exchange", date="2026-01-01", from_currency=currency, to_currency="EUR",
                                exchange_rate=rate, for_buying=1)
            self.addCleanup(rate.delete)
        self.commit()
        # ERPNext needs a payable account in the currency, or this setting.
        self.refused(400, send("draft", body=self.draft(vendor=vendor, total=money("12000", "JPY", 0)), key=new("key")))
        frappe.db.set_single_value("Accounts Settings", "allow_multi_currency_invoices_against_single_party_account", 1)
        self.addCleanup(frappe.db.set_single_value, "Accounts Settings",
                        "allow_multi_currency_invoices_against_single_party_account", 0)
        self.commit()
        for total, rate in [(money("12000", "JPY", 0), 0.0061), (money("5.120", "KWD", 3), 2.8)]:
            _, sent = self.create(vendor=vendor, total=total)
            self.assertEqual(self.read(sent)["total"], total)
            self.assertEqual(self.doc(sent).conversion_rate, rate)
        self.refused(400, send("draft", body=self.draft(vendor=vendor, total=money("1.5", "JPY", 1)), key=new("key")))
        # ERPNext rounds new lines to the digits of the site, which are two here.
        self.refused(400, send("draft", body=self.draft(vendor=vendor, total=money("5.125", "KWD", 3)), key=new("key")))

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

    def test_companies_are_separate_for_an_account_with_both(self):
        draft, sent = self.create()
        both = admin.account(f"{new('both')}@example.com", admin.ROLE)
        email = frappe.db.get_value("User", {"api_key": both.split()[1].split(":")[0]})
        frappe.permissions.add_user_permission("Company", SETTINGS["other_company"], email)
        self.commit()
        query = {"company": SETTINGS["other_company"], "document": draft["document"]}
        self.assertEqual(send("invoice", {**query, "id": sent["id"]}, authorization=both), (200, {"invoice": None}))
        found = send("invoices", {**query, "invoice_number": draft["invoice_number"]}, authorization=both)
        self.assertEqual(found, (200, {"matches": []}))
        other = {**draft, "company": SETTINGS["other_company"], "expected": sent, "tags": []}
        self.refused(409, send("draft", body=other, key=new("key"), authorization=both))
        self.refused(400, send("draft", body={**other, "expected": None, "tags": draft["tags"]}, key=new("key"),
                               authorization=both))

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
        self.refused(400, send("search", {"company": SETTINGS["company"], "kind": "vendor", "text": "", "cursor": "ä"}))

    def test_numbers_match_despite_stored_spaces(self):
        _, sent = self.create()
        number = new("Spaced")
        frappe.db.set_value(INVOICE, self.doc(sent).name, "bill_no", f"  {number} ")
        frappe.db.commit()
        query = {"company": SETTINGS["company"], "document": new("doc"), "invoice_number": number.upper()}
        self.assertEqual([m["invoice"]["id"] for m in send("invoices", query)[1]["matches"]], [sent["id"]])

    # Originals

    def test_links_use_the_address_of_the_request(self):
        _, sent = self.create()
        self.assertIsNone(self.read(sent)["url"])
        name = self.doc(sent).name
        found = self.read(sent, headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(found["url"], f"https://127.0.0.1:8000/app/purchase-invoice/{name}")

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
