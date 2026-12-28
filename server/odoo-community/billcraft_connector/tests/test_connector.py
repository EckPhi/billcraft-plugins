"""What the shared scripts/test-erp-server.py cannot see from outside.

Simultaneous requests are in dev/test_concurrency.py, because Odoo's tests share one transaction.
"""
import base64
import hashlib
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import AccessError
from odoo.tests import HttpCase, tagged
from odoo.tools import config, mute_logger

from odoo.addons.account.tests.common import AccountTestInvoicingCommon


@tagged("post_install", "-at_install")
class TestConnector(AccountTestInvoicingCommon, HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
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
        cls.count = 0

    @classmethod
    def _user(cls, login, *groups):
        return cls.env["res.users"].with_context(no_reset_password=True).create({
            "name": login, "login": login, "password": login + "-password", "company_id": cls.company.id,
            "company_ids": [Command.set(cls.company.ids)],
            "groups_id": [Command.set([cls.env.ref(group).id for group in groups])]})

    @classmethod
    def _key(cls, user):
        return cls.env["res.users.apikeys"].with_user(user).sudo()._generate(None, "test", False)

    @classmethod
    def _tax(cls, amount, **values):
        return cls.env["account.tax"].create({
            "name": f"Purchases {amount} {len(values)}", "amount": amount, "type_tax_use": "purchase", **values})

    def call(self, method, name, key=None, status=200, **options):
        headers = {"Authorization": f"Bearer {key or self.key}", **options.pop("headers", {})}
        response = self.opener.request(
            method, f"{self.base_url()}/billcraft/v1/{name}", allow_redirects=False, timeout=60,
            headers={name: value for name, value in headers.items() if value is not None}, **options)
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.headers["Content-Type"], "application/json; charset=utf-8")
        self.env.invalidate_all()
        return response.json()

    def new(self, prefix):
        type(self).count += 1
        return f"{prefix}-{self.count}"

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

    def send(self, draft, status=200, **options):
        reply = self.call("POST", "draft", json=draft, status=status,
                          headers={"Idempotency-Key": self.new("key")}, **options)
        return self.env["account.move"].browse(int(reply["invoice"]["id"])) if status == 200 else None

    def create_bill(self, **changes):
        return self.send(self.draft(**changes))

    def read(self, bill, **options):
        return self.call("GET", "invoice", params={"company": str(self.company.id), "id": str(bill.id)}, **options)["invoice"]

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
        position = self.env["account.fiscal.position"].create({"name": "Abroad", "tax_ids": [
            Command.create({"tax_src_id": self.tax.id, "tax_dest_id": self._tax(0).id})]})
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
        update = {**draft, **self.taxed(rate="13"), "tags": [], "posting_date": None, "due_date": None,
                  "expected": {name: self.read(bill)[name] for name in ("id", "revision")}}
        self.assertEqual(self.send(update), bill)
        self.assertRecordValues(bill.invoice_line_ids, [{
            "account_id": account.id, "name": "Heating", "price_unit": 120.10, "tax_ids": [],
            "analytic_distribution": False}])
        found = self.read(bill)
        self.assertEqual((found["posting_date"], found["due_date"], found["taxes"][0]["rate"]),
                         ("2026-12-01", None, "13"))
        # Several lines become one again.
        bill.invoice_line_ids = [Command.create({"name": "More", "price_unit": 1, "tax_ids": []})]
        update = {**draft, "expected": {name: self.read(bill)[name] for name in ("id", "revision")}}
        self.send(update)
        self.assertEqual((len(bill.invoice_line_ids), bill.amount_total), (1, 120.10))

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
        bill = self.create_bill().with_user(self.service)
        with self.assertRaises(AccessError):
            bill.action_post()
        for operation in ("read", "create"):
            self.assertFalse(self.env["account.payment"].with_user(self.service).has_access(operation))
        invoice = self.init_invoice("out_invoice", amounts=[10])
        self.assertFalse(invoice.with_user(self.service).has_access("read"))
        self.assertFalse(self.env["billcraft.request"].with_user(self.service).has_access("read"))
        self.assertFalse(self.env["res.partner"].with_user(self.service).has_access("write"))
        self.assertEqual(bill.sudo().state, "draft")

    def test_the_service_account_only_writes_drafts_through_other_apis(self):
        bill = self.create_bill().with_user(self.service)
        Move = self.env["account.move"].with_user(self.service)
        values = {"move_type": "in_invoice", "partner_id": self.vendor.id}
        for write in (lambda: bill.write({"state": "posted"}), lambda: bill.write({"state": "cancel"}),
                      lambda: Move.create({**values, "state": "posted"})):
            with self.assertRaises(AccessError):
                write()
        bill.write({"ref": "changed"})
        bill.sudo(False).with_user(self.env.user).action_post()
        for write in (lambda: bill.write({"ref": "late"}), lambda: bill.write({"state": "draft"}),
                      lambda: bill.invoice_line_ids.write({"name": "late"})):
            with self.assertRaises(AccessError):
                write()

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
        document = bill.billcraft_document
        self.env["ir.rule"].create({
            "name": "Hidden", "model_id": self.env.ref("account.model_account_move").id,
            "domain_force": [("ref", "!=", bill.ref)]})
        self.assertIsNone(self.read(bill))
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
        self.assertEqual(search("zyx_"), [company.id])
        self.assertEqual(search("%12_"), [company.id])
        self.assertEqual(search("\\"), [])
        self.send(self.draft(vendor=str(contact.id)), status=400)
        person.active = False
        self.assertEqual(search("zyx"), [company.id])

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

    def test_at_most_50_matches(self):
        first = self.create_bill()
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
        self.env["ir.config_parameter"].set_param("web.max_file_upload_size", 1000)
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
                patch("odoo.service.model.time.sleep"):
            self.create_bill()
            self.assertEqual(len(attempts), 2)
