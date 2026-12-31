"""Routing supplier invoices through BillCraft. test.py runs this in the container of start.py."""

import contextlib
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import admin
import frappe
from test_native import INVOICE, PDF, SETTINGS, NativeTests, new, send

ROUTING, UPLOAD = "BillCraft Routing", "BillCraft Upload"
PERSON = new("person") + "@example.com"
API = "http://127.0.0.1:8000/api/"


class BillCraft(ThreadingHTTPServer):
    """What BillCraft's upload endpoint does, on the only kind of address that needs no HTTPS."""

    def __init__(self):
        self.credentials, self.files, self.requests, self.status = {"bc_test"}, [], [], None
        self.changes, self.known = [], {"status": "pending", "deleted": False}
        super().__init__(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.append(self.path)
        status, reply = self.answer(body)
        content = json.dumps(reply).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def answer(self, body):
        if self.headers["Authorization"].removeprefix("Bearer ") not in self.server.credentials:
            return 401, {}
        if self.server.status:
            return self.server.status, {}
        if self.path == "/api/erp-changes":
            self.server.changes.append(json.loads(body))
            return 202, {"accepted": True}
        if b"%PDF-" not in body:
            return 400, {}
        file = body[body.index(b"%PDF-") : body.rindex(b"\r\n--")]
        duplicate = file in self.server.files
        if not duplicate:
            self.server.files.append(file)
        return 200, {"id": f"doc-{self.server.files.index(file)}", "duplicate": duplicate, **self.server.known}

    def log_message(self, *args):
        pass


class RoutingTests(unittest.TestCase):
    commit, draft, create, update = NativeTests.commit, NativeTests.draft, NativeTests.create, NativeTests.update
    doc, refused = NativeTests.doc, NativeTests.refused

    @classmethod
    def setUpClass(cls):
        cls.person = admin.account(PERSON, "Accounts User")
        for role in ("Purchase User", "Purchase Manager", "Stock User", "Item Manager", "Accounts Manager"):
            frappe.get_doc("User", PERSON).add_roles(role)
        # Auto Repeat dates the next invoice a month ahead.
        following = str(frappe.utils.getdate().year + 1)
        if not frappe.db.exists("Fiscal Year", {"year_start_date": f"{following}-01-01"}):
            admin.insert("Fiscal Year", year=following, year_start_date=f"{following}-01-01",
                         year_end_date=f"{following}-12-31")  # fmt: skip
        cls.supplier = frappe.db.get_value("Supplier", {"billcraft_id": SETTINGS["vendor"]})
        if not frappe.db.exists("Item", "Consulting"):
            admin.insert("Item", item_code="Consulting", item_group="All Item Groups", stock_uom="Nos", is_stock_item=0)
            admin.insert("Item", item_code="Paper", item_group="All Item Groups", stock_uom="Nos", is_stock_item=1)
        frappe.db.commit()

    def setUp(self):
        frappe.db.rollback()
        frappe.set_user("Administrator")
        frappe.flags.mute_messages = True
        self.billcraft = BillCraft()
        self.addCleanup(self.billcraft.server_close)
        self.addCleanup(self.billcraft.shutdown)
        self.addCleanup(self.reset)

    def reset(self):
        frappe.db.rollback()
        frappe.set_user("Administrator")
        for name in frappe.get_all(ROUTING, pluck="name"):
            frappe.delete_doc(ROUTING, name)
        for doctype in ("BillCraft Connection", "BillCraft Change"):
            frappe.db.delete(doctype)
        self.commit()

    def route(self, company=None, **values):
        settings = {"enabled": 1, "address": self.billcraft.address, "credential": "bc_test", **values}
        company = company or SETTINGS["company"]
        doc = frappe.get_doc(ROUTING, company) if frappe.db.exists(ROUTING, company) else frappe.new_doc(ROUTING)
        doc.update({"company": company, **settings})
        doc.save()
        self.commit()
        return doc

    @contextlib.contextmanager
    def as_person(self):
        frappe.set_user(PERSON)
        try:
            yield
        finally:
            frappe.set_user("Administrator")

    def invoice(self, company=None, **values):
        company = company or SETTINGS["company"]
        account, center = frappe.db.get_value("Company", company, ["default_expense_account", "cost_center"])
        line = {"item_name": "Test", "qty": -1 if values.get("is_return") else 1, "rate": 10, "uom": "Nos",
                "conversion_factor": 1, "expense_account": account, "cost_center": center}  # fmt: skip
        return frappe.get_doc(
            {"doctype": INVOICE, "company": company, "supplier": self.supplier, "bill_no": new("R"),
             "bill_date": "2026-12-01", "items": [line], **values}
        )  # fmt: skip

    def subscription(self):
        plan = new("Plan")
        admin.insert("Subscription Plan", plan_name=plan, item="Consulting", price_determination="Fixed Rate", cost=10,
                     currency="EUR", billing_interval="Month", billing_interval_count=1)  # fmt: skip
        return admin.insert(
            "Subscription", party_type="Supplier", party=self.supplier, company=SETTINGS["company"],
            start_date="2026-11-01", cost_center=frappe.db.get_value("Company", SETTINGS["company"], "cost_center"),
            plans=[{"plan": plan, "qty": 1}], generate_invoice_at="Beginning of the current subscription period",
            submit_invoice=0)  # fmt: skip

    def sales_invoice(self):
        """An invoice from the other company to the first one."""
        first, other = SETTINGS["company"], SETTINGS["other_company"]
        customer = frappe.db.get_value("Customer", {"represents_company": first}) or admin.insert(
            "Customer", customer_name="Internal Customer", is_internal_customer=1, represents_company=first,
            companies=[{"company": other}]).name  # fmt: skip
        account, center = frappe.db.get_value("Company", other, ["default_income_account", "cost_center"])
        invoice = admin.insert(
            "Sales Invoice", company=other, customer=customer, due_date=frappe.utils.nowdate(),
            items=[{"item_code": "Consulting", "qty": 1, "rate": 10, "income_account": account, "cost_center": center}],
        )  # fmt: skip
        invoice.submit()
        return invoice

    def assert_refused(self, action, user=PERSON):
        frappe.set_user(user)
        before = frappe.db.count(INVOICE)
        try:
            with self.assertRaises(frappe.ValidationError) as caught:
                action()
        finally:
            frappe.set_user("Administrator")
        self.assertIn("go through BillCraft", str(caught.exception))
        self.assertEqual(frappe.db.count(INVOICE), before)
        return str(caught.exception)

    def request(self, path, body, content_type="application/json", authorization=None):
        headers = {"Authorization": authorization or self.person, "Content-Type": content_type}
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        try:
            with urlopen(Request(API + path, body, headers), timeout=100) as reply:
                status, content = reply.status, reply.read()
        except HTTPError as error:
            with error:
                status, content = error.code, error.read()
        frappe.db.rollback()
        return status, json.loads(content)

    def upload(self, content, company=None, **options):
        body = (
            f'--x\r\nContent-Disposition: form-data; name="company"\r\n\r\n{company or SETTINGS["company"]}\r\n'
            '--x\r\nContent-Disposition: form-data; name="file"; filename="../R 1.pdf"\r\n\r\n'
        ).encode() + content + b"\r\n--x--\r\n"
        path = "method/billcraft_connector.uploads.upload"
        status, reply = self.request(path, body, "multipart/form-data; boundary=x", **options)
        return status, reply.get("message", reply)

    def retry(self, name):
        status, reply = self.request("method/billcraft_connector.uploads.retry", {"name": name})
        self.assertEqual(status, 200, reply)
        return reply["message"]

    def content(self):
        return PDF + new("file").encode()

    # New invoices

    def test_nothing_changes_while_the_setting_is_off(self):
        for prepare in (lambda: None, lambda: self.route(enabled=0)):
            prepare()
            with self.as_person():
                invoice = self.invoice().insert()
                frappe.copy_doc(invoice).insert()
            self.assertEqual(self.upload(self.content())[0], 417)
            self.create()
        self.assertEqual(self.billcraft.requests, [])

    def test_manual_invoices_and_copies_are_refused(self):
        with self.as_person():
            existing = self.invoice().insert()
        self.route()
        self.assertIn(self.billcraft.address + "/#/inbox", self.assert_refused(lambda: self.invoice().insert()))
        self.assert_refused(lambda: frappe.copy_doc(existing).insert())
        self.assert_refused(lambda: self.invoice(is_opening="Yes").insert())

    def test_requests_cannot_imitate_the_exceptions(self):
        draft, sales = self.invoice().insert(), self.sales_invoice()
        subscription = self.subscription()
        self.route()
        fields = json.loads(self.invoice(billcraft_document="doc").as_json())
        for changes in (
            {}, {"flags": {"billcraft": True, "updater_reference": {"doctype": "Auto Repeat"}}},
            {"amended_from": draft.name}, {"inter_company_invoice_reference": sales.name},
            {"subscription": subscription.name},
            {"subscription": subscription.name, "from_date": "2027-03-01", "to_date": "2027-03-31"},
        ):  # fmt: skip
            with self.subTest(changes=changes):
                before = frappe.db.count(INVOICE)
                status, reply = self.request("resource/Purchase Invoice".replace(" ", "%20"), {**fields, **changes})
                self.assertGreaterEqual(status, 400, reply)
                self.assertIn("go through BillCraft", json.dumps(reply))
                self.assertEqual(frappe.db.count(INVOICE), before)
        # The service account can only use the connector's own endpoint.
        status, reply = self.request("resource/Purchase%20Invoice", fields, authorization=SETTINGS["authorization"])
        self.assertIn("go through BillCraft", json.dumps(reply))

    def test_imports_are_refused(self):
        from frappe.core.doctype.data_import.importer import Importer

        self.route()
        account, center = frappe.db.get_value(
            "Company", SETTINGS["company"], ["default_expense_account", "cost_center"])
        columns = ["Company", "Supplier", "Item Name (Items)", "Accepted Qty (Items)", "Rate (Items)", "UOM (Items)",
                   "UOM Conversion Factor (Items)", "Expense Head (Items)", "Cost Center (Items)"]  # fmt: skip
        file = frappe.get_doc({"doctype": "File", "file_name": new("import") + ".csv", "is_private": 1, "content": "\n".join(
            ",".join(row) for row in (columns, [SETTINGS["company"], self.supplier, "Test", "1", "10", "Nos", "1", account, center])
        )}).insert()  # fmt: skip
        data_import = admin.insert(
            "Data Import", reference_doctype=INVOICE, import_type="Insert New Records", import_file=file.file_url)
        frappe.db.commit()
        before = frappe.db.count(INVOICE)
        with self.as_person():
            Importer(INVOICE, data_import=data_import).import_data()
        frappe.db.rollback()
        self.assertEqual(frappe.db.count(INVOICE), before)
        logs = frappe.get_all("Data Import Log", {"data_import": data_import.name}, ["success", "messages", "exception"])
        self.assertIn("go through BillCraft", json.dumps(logs))

    def test_orders_and_receipts_are_refused(self):
        from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice as from_order
        from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice as from_receipt

        company = SETTINGS["company"]
        warehouse = frappe.db.get_value("Warehouse", {"company": company, "is_group": 0})
        line = {"item_code": "Consulting", "qty": 1, "rate": 10, "schedule_date": frappe.utils.nowdate()}
        order = admin.insert("Purchase Order", company=company, supplier=self.supplier, items=[line],
                             schedule_date=frappe.utils.nowdate())  # fmt: skip
        order.submit()
        receipt = admin.insert("Purchase Receipt", company=company, supplier=self.supplier,
                               items=[{**line, "item_code": "Paper", "warehouse": warehouse}])  # fmt: skip
        receipt.submit()
        self.route()
        for make, source in ((from_order, order), (from_receipt, receipt)):
            self.assert_refused(lambda: make(source.name).insert())
        self.route(enabled=0)
        with self.as_person():
            from_order(order.name).insert()
            from_receipt(receipt.name).insert()

    def test_supplier_messages_have_no_address(self):
        email = "supplier-user@example.com"
        if not frappe.db.exists("User", email):
            admin.insert("User", email=email, first_name="Supplier", send_welcome_email=0, user_type="Website User")
        self.route()
        message = self.assert_refused(lambda: self.invoice().insert(ignore_permissions=True), email)
        self.assertNotIn(self.billcraft.address, message)

    def test_drafts_from_billcraft_and_changes_are_allowed(self):
        self.route()
        draft, sent = self.create()
        status, reply = self.update(draft, sent, total={"amount": "99.00", "currency": "EUR", "scale": 2})
        self.assertEqual(status, 200, reply)
        with self.as_person():
            invoice = self.doc(sent)
            invoice.remarks = "Checked"
            invoice.save()
            invoice.submit()
        self.assertEqual(invoice.docstatus, 1)

    def test_existing_invoices_can_still_be_corrected(self):
        from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import make_debit_note

        with self.as_person():
            first, second = self.invoice().insert(), self.invoice().insert()
            first.submit()
        self.route()
        with self.as_person():
            second.reload()
            second.remarks = "Changed"
            second.save()
            credit = make_debit_note(first.name).insert()
            credit.delete()
            first.reload()
            first.cancel()
            amended = frappe.copy_doc(first)
            amended.amended_from = first.name
            amended.insert()
        self.assertEqual(amended.amended_from, first.name)

    def test_credit_notes_cannot_become_invoices(self):
        self.route()
        with self.as_person():
            credit = self.invoice(is_return=1).insert()

        def turn():
            credit.is_return = 0
            credit.items[0].qty = 1
            credit.save()

        self.assert_refused(turn)

    def test_companies_have_their_own_setting(self):
        self.route()
        other = SETTINGS["other_company"]
        frappe.set_user("Administrator")
        # The person can only use the first company, so use another one for both.
        user = "both@example.com"
        if not frappe.db.exists("User", user):
            admin.insert("User", email=user, first_name="Both", send_welcome_email=0,
                         roles=[{"role": "Accounts User"}])  # fmt: skip
        frappe.set_user(user)
        invoice = self.invoice(other).insert()
        self.assert_refused(lambda: self.invoice().insert(), user)
        self.route(other, enabled=0)
        frappe.set_user(user)
        invoice = self.invoice(other).insert()
        first = self.invoice()

        def move():
            invoice.update({"company": first.company, "credit_to": None, "cost_center": None, "taxes_and_charges": None})
            invoice.set("items", [row.as_dict() for row in first.items])
            invoice.save()

        self.assert_refused(move, user)

    def test_the_role_permits_direct_invoices(self):
        self.route()
        self.assert_refused(lambda: self.invoice().insert())
        user = frappe.get_doc("User", PERSON)
        user.add_roles("BillCraft Direct Bills")
        try:
            with self.as_person():
                self.invoice().insert()
        finally:
            user.remove_roles("BillCraft Direct Bills")

    def test_recurring_invoices_are_allowed_but_not_their_copies(self):
        with self.as_person():
            invoice = self.invoice().insert()
            invoice.submit()
        if not frappe.get_meta(INVOICE).allow_auto_repeat:
            frappe.make_property_setter(
                {"doctype": INVOICE, "doctype_or_field": "DocType", "property": "allow_auto_repeat", "value": 1,
                 "property_type": "Check"})  # fmt: skip
            frappe.clear_cache(doctype=INVOICE)
        repeat = admin.insert("Auto Repeat", reference_doctype=INVOICE, reference_document=invoice.name,
                              frequency="Monthly", start_date=frappe.utils.nowdate())  # fmt: skip
        subscription = self.subscription()
        self.route()
        with self.as_person():
            made = repeat.make_new_document()
        self.assertTrue(made.name)
        with self.as_person():
            invoice = subscription.create_invoice(posting_date="2026-11-01")
        self.assertEqual(invoice.subscription, subscription.name)
        self.assert_refused(lambda: frappe.copy_doc(invoice).insert())
        copy = frappe.copy_doc(invoice)
        # Also for a period that has no invoice yet.
        for copy.from_date in (invoice.from_date, "2027-03-01"):
            self.assert_refused(copy.insert)

    def test_invoices_between_companies_are_allowed(self):
        from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_inter_company_purchase_invoice

        first, other = SETTINGS["company"], SETTINGS["other_company"]
        if not frappe.db.exists("Supplier", {"represents_company": other}):
            admin.supplier("Internal Other", is_internal_supplier=1, represents_company=other,
                           companies=[{"company": first}])  # fmt: skip
        # ERPNext uses the seller's price list for the purchase as well.
        frappe.db.set_value("Price List", {"selling": 1}, "buying", 1)
        sales = self.sales_invoice()
        self.route()
        invoice = make_inter_company_purchase_invoice(sales.name)
        account, center = frappe.db.get_value("Company", first, ["default_expense_account", "cost_center"])
        for row in invoice.items:
            row.update({"expense_account": account, "cost_center": center})
        # The administrator has every role, so only look at the reason.
        from billcraft_connector import routing

        self.assertTrue(routing.is_internal(invoice))
        invoice.insert()

    # Uploads

    def test_an_upload_reaches_the_inbox_and_creates_no_invoice(self):
        self.route()
        before, content = frappe.db.count(INVOICE), self.content()
        status, first = self.upload(content)
        self.assertEqual((status, first["status"]), (200, "Accepted"), first)
        self.assertEqual(self.billcraft.files, [content])
        self.assertEqual(self.billcraft.requests, ["/api/documents/upload?mode=scan"])
        status, second = self.upload(content)
        self.assertEqual((status, second["status"]), (200, "Already in BillCraft"), second)
        self.assertIn("waiting in the inbox", second["reason"])
        for known, text in [
            ({"status": "accepted", "deleted": False}, "was accepted"),
            ({"status": "ignored", "deleted": False}, "was ignored"),
            ({"status": "accepted", "deleted": True}, "was deleted"),
            # An older BillCraft does not say whether the invoice was deleted.
            ({"status": "accepted"}, "ignored and deleted"),
        ]:
            self.billcraft.known = known
            self.assertIn(text, self.upload(content)[1]["reason"])
        self.assertEqual(frappe.db.count(INVOICE), before)
        doc = frappe.get_doc(UPLOAD, first["name"])
        self.assertEqual((doc.document, doc.owner), ("doc-0", PERSON))
        self.assertTrue(frappe.db.get_value("File", {"attached_to_name": doc.name}, "is_private"))
        # A finished upload is not sent again.
        self.assertEqual(self.retry(doc.name)["status"], "Accepted")
        self.assertEqual(len(self.billcraft.requests), 6)

    def test_a_failed_upload_keeps_the_file_for_another_attempt(self):
        self.route(address="http://127.0.0.1:1")
        content = self.content()
        status, reply = self.upload(content)
        self.assertEqual((status, reply["status"]), (200, "Failed"), reply)
        self.assertIn("could not be reached", reply["reason"])
        self.route()
        self.billcraft.credentials.clear()
        self.assertIn("rejected the credential", self.retry(reply["name"])["reason"])
        self.billcraft.credentials.add("bc_test")
        self.billcraft.status = 503
        self.assertEqual(self.retry(reply["name"])["status"], "Failed")
        self.billcraft.status = None
        self.assertEqual(self.retry(reply["name"])["status"], "Accepted")
        self.assertEqual(self.billcraft.files, [content])

    def test_unsuitable_files_are_refused_before_anything_is_sent(self):
        self.route()
        before = frappe.db.count(UPLOAD)
        for content in (b"", b"<Invoice/>", b"%PDF-1.7 broken", PDF + bytes(20 * 1024 * 1024)):
            self.assertEqual(self.upload(content)[0], 417)
        self.assertEqual(frappe.db.count(UPLOAD), before)
        self.assertEqual(self.billcraft.requests, [])

    def test_uploads_need_the_company_and_the_right_to_create_invoices(self):
        self.route()
        self.route(SETTINGS["other_company"])
        self.assertEqual(self.upload(self.content(), SETTINGS["other_company"])[0], 403)
        reader = SETTINGS["readonly_authorization"]
        self.assertEqual(self.upload(self.content(), authorization=reader)[0], 403)
        self.assertEqual(self.billcraft.requests, [])

    # Settings

    def test_only_administrators_can_read_the_settings(self):
        settings = self.route()
        self.assertFalse(frappe.has_permission(ROUTING, "read", user=PERSON))
        self.assertNotIn("bc_test", frappe.get_doc(ROUTING, settings.name).as_json())
        status, reply = self.request("method/billcraft_connector.routing.routed_companies", {})
        self.assertEqual(reply["message"], {
            "inboxes": {SETTINGS["company"]: self.billcraft.address + "/#/inbox"}, "exempt": False})

    def test_the_settings_are_checked(self):
        only_notify = {"enabled": 0, "notify": 1}
        for values in ({"address": "http://billcraft.example.com"}, {"address": ""}, {"credential": ""},
                       {**only_notify, "address": ""}, {**only_notify, "credential": ""}):  # fmt: skip
            with self.subTest(values=values), self.assertRaises(frappe.ValidationError):
                self.route(**values)
            self.reset()
        settings = self.route()
        live = {"live": {"active": False, "seen": None, "uploads": False}}
        self.assertEqual(settings.check_connection(), {**live, "upload": None, "notify": None})
        self.billcraft.credentials.clear()
        self.assertEqual(settings.check_connection(), {**live, "upload": "credential", "notify": "credential"})
        self.assertEqual(self.billcraft.files, [])

    def test_email_accounts_cannot_create_invoices_as_well(self):
        from billcraft_connector import routing

        account = frappe.new_doc("Email Account").update({"name": "Bills", "enable_incoming": 1, "append_to": INVOICE})
        routing.check_email_account(account)
        account.db_insert()
        self.commit()
        try:
            with self.assertRaises(frappe.ValidationError):
                self.route()
        finally:
            frappe.db.rollback()
            frappe.db.delete("Email Account", {"name": "Bills"})
            self.commit()
        self.route()
        with self.assertRaises(frappe.ValidationError):
            routing.check_email_account(account)


# The names above are only for reuse.
del NativeTests

if __name__ == "__main__":
    SETTINGS.update(json.loads(sys.argv.pop(1)))
    admin.connect()
    unittest.main(verbosity=2)
