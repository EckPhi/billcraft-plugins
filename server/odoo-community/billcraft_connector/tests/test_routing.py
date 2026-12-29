"""Routing vendor bills through BillCraft, against a server that behaves like BillCraft's upload endpoint."""
import json
import threading
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessError, RedirectWarning, UserError, ValidationError
from odoo.tests import Form, HttpCase, new_test_user, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

# Not the class itself, because Odoo would run its tests again.
from . import test_connector

PDF = b"%PDF-1.7 "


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
        file = body[body.index(b"%PDF-"):body.rindex(b"\r\n--")]
        duplicate = file in self.server.files
        if not duplicate:
            self.server.files.append(file)
        return 200, {"id": f"doc-{self.server.files.index(file)}", "duplicate": duplicate, **self.server.known}

    def log_message(self, *args):
        pass


def start_billcraft(test):
    """The server for one test."""
    test.billcraft = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    test.billcraft.credentials, test.billcraft.files = {"bc_test"}, []
    test.billcraft.requests, test.billcraft.status = [], None
    test.billcraft.changes, test.billcraft.known = [], {"status": "pending", "deleted": False}
    threading.Thread(target=test.billcraft.serve_forever, daemon=True).start()
    test.addCleanup(test.billcraft.server_close)
    test.addCleanup(test.billcraft.shutdown)
    test.address = f"http://127.0.0.1:{test.billcraft.server_port}"
    # Odoo's tests share one transaction.
    test.startPatcher(patch.object(test.env.cr, "commit", test.env.cr.flush))


@tagged("post_install", "-at_install")
class TestRouting(AccountTestInvoicingCommon, HttpCase):
    _user = test_connector.TestConnector.__dict__["_user"]
    _key = test_connector.TestConnector.__dict__["_key"]
    new = test_connector.TestConnector.__dict__["new"]
    call, money = test_connector.TestConnector.call, test_connector.TestConnector.money
    draft, send = test_connector.TestConnector.draft, test_connector.TestConnector.send

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.count = 0
        cls.company = cls.env.company
        cls.other_company = cls.setup_other_company()["company"]
        cls.key = cls._key(cls._user("billcraft", "billcraft_connector.group_connector"))
        cls.vendor = cls.env["res.partner"].create({"name": "Vendor", "is_company": True, "email": "vendor@example.com"})
        cls.person = new_test_user(
            cls.env, "person", "base.group_user,account.group_account_invoice", company_id=cls.company.id,
            company_ids=[Command.set((cls.company | cls.other_company).ids)])
        cls.journal = cls.company_data["default_journal_purchase"]

    def setUp(self):
        super().setUp()
        start_billcraft(self)

    def route(self, company=None, **values):
        return self.env["billcraft.routing"].create({
            "company_id": (company or self.company).id, "enabled": True, "address": self.address,
            "credential": "bc_test", **values})

    def moves(self, **context):
        return self.env["account.move"].with_user(self.person).with_context(**context)

    def values(self, **values):
        return {"move_type": "in_invoice", "partner_id": self.vendor.id, "invoice_date": "2026-12-01",
                "invoice_line_ids": [Command.create({"name": "Test", "price_unit": 10, "tax_ids": []})], **values}

    def assert_refused(self, action):
        count = self.env["account.move"].search_count([])
        with self.assertRaises(RedirectWarning) as caught, self.env.cr.savepoint():
            action()
        message, link, _button, _context = caught.exception.args
        self.assertIn("go through BillCraft", message)
        self.assertEqual(link["url"], self.address + "/#/inbox")
        self.env.invalidate_all()
        self.assertEqual(self.env["account.move"].search_count([]), count)

    def upload(self, *contents, user=None, journal=None, **context):
        user = user or self.person
        files = self.env["ir.attachment"].with_user(user).create([
            {"name": f"bill-{number}.pdf", "raw": content} for number, content in enumerate(contents)])
        journals = self.env["account.journal"].with_user(user).with_context(
            **(context or {"default_move_type": "in_invoice"}))
        return journals.browse(journal and journal.id).create_document_from_attachment(files.ids)

    def uploads(self):
        return self.env["billcraft.upload"].search([], order="id")

    def run_cron(self):
        self.env["billcraft.upload"]._cron_send()

    # New bills

    def test_nothing_changes_while_the_setting_is_off(self):
        self.route(enabled=False)
        bill = self.moves().create(self.values())
        bill.copy()
        action = self.upload(PDF)
        self.assertEqual(action["res_model"], "account.move")
        self.assertTrue(self.send(self.draft()))
        self.assertFalse(self.uploads())
        self.assertEqual(self.billcraft.requests, [])

    def test_manual_bills_and_copies_are_refused(self):
        existing = self.moves().create(self.values())
        self.route()
        self.assert_refused(lambda: self.moves().create(self.values()))
        self.assert_refused(lambda: self.moves(default_move_type="in_invoice").create({}))
        self.assert_refused(existing.copy)
        # A request can send any field and context.
        self.assert_refused(lambda: self.moves(billcraft_allowed=True).create(self.values()))
        existing.ref = "Changed"
        existing.action_post()
        self.assertEqual(existing.state, "posted")

    def test_the_form_says_it_before_somebody_fills_it_in(self):
        self.assertFalse(Form(self.moves(default_move_type="in_invoice")).billcraft_routed)
        self.route()
        self.assertTrue(Form(self.moves(default_move_type="in_invoice")).billcraft_routed)
        self.assertFalse(Form(self.moves(default_move_type="in_refund")).billcraft_routed)

    def test_imports_are_refused_with_the_address(self):
        self.route()
        result = self.moves(import_file=True).load(
            ["move_type", "partner_id/.id", "invoice_date"], [["in_invoice", str(self.vendor.id), "2026-12-01"]])
        self.assertFalse(result["ids"])
        self.assertIn(self.address + "/#/inbox", str(result["messages"]))

    def test_drafts_from_billcraft_are_allowed(self):
        self.route()
        draft = self.draft()
        bill = self.send(draft)
        sent = self.call("GET", "invoice", params={"company": draft["company"], "id": str(bill.id)})["invoice"]
        expected = {"id": sent["id"], "revision": sent["revision"]}
        self.assertEqual(self.send({**draft, "expected": expected, "total": self.money("99.00")}), bill)
        self.assertEqual(bill.amount_total, 99)

    def test_other_documents_are_allowed(self):
        self.route()
        for move_type in ("in_refund", "in_receipt", "out_invoice"):
            self.moves().create(self.values(move_type=move_type))

    def test_credit_notes_cannot_become_bills(self):
        self.route()
        credit = self.moves().create(self.values(move_type="in_refund"))
        self.assert_refused(credit.action_switch_move_type)

    def test_a_posted_bill_can_be_replaced_and_credited(self):
        bills = self.moves().create([self.values(), self.values()])
        bills.action_post()
        self.route()
        for bill, method, types in zip(
            bills, ("refund_moves", "modify_moves"), (["in_refund"], ["in_refund", "in_invoice"]), strict=True,
        ):
            known = self.env["account.move"].search([])
            wizard = self.env["account.move.reversal"].with_user(self.person).with_context(
                active_model="account.move", active_ids=bill.ids).create({"journal_id": bill.journal_id.id})
            getattr(wizard, method)()
            self.assertCountEqual((self.env["account.move"].search([]) - known).mapped("move_type"), types)

    def test_recurring_bills_continue(self):
        bill = self.moves().create(self.values(auto_post="monthly"))
        self.route()
        bill.action_post()
        following = self.env["account.move"].search([("auto_post_origin_id", "=", bill.id), ("id", "!=", bill.id)])
        self.assertEqual((len(following), following.move_type), (1, "in_invoice"))

    def test_the_group_permits_direct_bills(self):
        self.route()
        self.person.group_ids += self.env.ref("billcraft_connector.group_direct_bills")
        self.assertTrue(self.moves().create(self.values()))
        self.assertFalse(Form(self.moves(default_move_type="in_invoice")).billcraft_routed)

    def test_companies_have_their_own_setting(self):
        self.route()
        both = {"allowed_company_ids": (self.company | self.other_company).ids}
        other_journal = self.env["account.journal"].search([
            ("company_id", "=", self.other_company.id), ("type", "=", "purchase")], limit=1)
        bill = self.moves(**both).create({
            "move_type": "in_invoice", "journal_id": other_journal.id, "company_id": self.other_company.id})
        self.assertEqual(bill.company_id, self.other_company)
        self.assert_refused(lambda: bill.write({"company_id": self.company.id, "journal_id": self.journal.id}))
        action = self.upload(PDF, journal=other_journal, default_move_type="in_invoice", **both)
        self.assertEqual(action["res_model"], "account.move")
        self.assertEqual(self.upload(PDF, journal=self.journal, **both)["res_model"], "billcraft.upload")

    # These modules are not installed in the tests of the connector itself.

    def test_bills_from_purchase_orders_are_refused(self):
        if "purchase.order" not in self.env:
            self.skipTest("Needs the module purchase")
        order = self.env["purchase.order"].create({"partner_id": self.vendor.id, "order_line": [
            Command.create({"product_id": self.product_a.id, "product_qty": 1, "price_unit": 10})]})
        order.button_confirm()
        order.order_line.qty_received = 1
        self.person.group_ids += self.env.ref("purchase.group_purchase_user")
        self.route()
        self.assert_refused(order.with_user(self.person).action_create_invoice)
        self.env["billcraft.routing"].search([]).enabled = False
        order.with_user(self.person).action_create_invoice()
        self.assertTrue(order.invoice_ids)

    def test_fetched_peppol_bills_are_allowed(self):
        if "peppol_message_uuid" not in self.env["account.move"]._fields:
            self.skipTest("Needs the module account_peppol")
        from odoo.addons.account_peppol.tests.common import mock_ack, mock_documents_retrieval

        self.person.group_ids += self.env.ref("base.group_partner_manager")
        self.route()
        # The field alone is no proof, because anybody can fill it in.
        self.assert_refused(lambda: self.moves().create(self.values(peppol_message_uuid="uuid")))
        self.env["ir.config_parameter"].sudo().set_str("account_peppol.edi.mode", "test")
        self.company.write({"country_id": self.env.ref("base.be").id, "routing_identifier": "0208:0477472701",
                            "account_peppol_proxy_state": "receiver", "peppol_purchase_journal_id": self.journal.id})
        users = self.env["account_edi_proxy_client.user"]
        key = self.env["certificate.key"].create({
            "name": "Test", "content": self.file_read("account_peppol/tests/assets/private_key.pem")})
        users.create({
            "id_client": "test", "proxy_type": "peppol", "edi_mode": "test", "private_key_id": key.id,
            "edi_identification": users._get_proxy_identification(self.company, "peppol"),
            "refresh_token": "deadbeef-0000-0000-0000-000000000000"})
        self.startPatcher(patch.object(type(users), "_peppol_post_process_new_messages", lambda *args: None))
        with mock_documents_retrieval([{"uuid": "fetched", "direction": "incoming"}]), mock_ack():
            self.journal.with_user(self.person).button_fetch_in_einvoices()
        bill = self.env["account.move"].search([("peppol_message_uuid", "=", "fetched")])
        self.assertEqual((bill.move_type, bill.create_uid), ("in_invoice", self.person))
        self.assert_refused(bill.with_user(self.person).with_context({}).copy)
        # Leaving Peppol fetches the last bills without the button.
        with mock_documents_retrieval([{"uuid": "last", "direction": "incoming"}]), mock_ack():
            users.with_user(self.person)._cron_peppol_get_new_documents()
        self.assertTrue(self.env["account.move"].search([("peppol_message_uuid", "=", "last")]))

    # Uploads

    def test_uploads_reach_the_inbox_and_create_no_bill(self):
        self.route()
        count = self.env["account.move"].search_count([])
        action = self.upload(PDF + b"one", PDF + b"two")
        self.assertEqual(action["res_model"], "billcraft.upload")
        uploads = self.uploads()
        self.assertEqual(uploads.mapped("state"), ["accepted"] * 2)
        self.assertEqual(uploads.mapped("document"), ["doc-0", "doc-1"])
        self.assertEqual(self.billcraft.files, [PDF + b"one", PDF + b"two"])
        self.assertEqual(set(self.billcraft.requests), {"/api/documents/upload?mode=scan"})
        # Without a type, the journal decides, as in Odoo.
        action = self.upload(PDF + b"one", default_journal_id=self.journal.id)
        again = self.env["billcraft.upload"].browse(action["res_id"])
        self.assertEqual((again.state, again.document), ("duplicate", "doc-0"))
        self.assertIn("waiting in the inbox", again.result)
        self.assertEqual(self.env["account.move"].search_count([]), count)
        # A finished upload is not sent again.
        again.with_user(self.person).action_retry()
        self.assertEqual(len(self.billcraft.requests), 3)
        self.assertEqual(bytes(again.with_user(self.person).attachment_id.raw), PDF + b"one")
        for known, text in [
            ({"status": "accepted", "deleted": False}, "was accepted"),
            ({"status": "ignored", "deleted": False}, "was ignored"),
            ({"status": "accepted", "deleted": True}, "was deleted"),
            # An older BillCraft does not say whether the invoice was deleted.
            ({"status": "accepted"}, "ignored and deleted"),
        ]:
            self.billcraft.known = known
            action = self.upload(PDF + b"one")
            self.assertIn(text, self.env["billcraft.upload"].browse(action["res_id"]).result)

    def test_a_failed_upload_keeps_the_file_for_another_attempt(self):
        routing = self.route(address="http://127.0.0.1:1")
        self.upload(PDF)
        upload = self.uploads()
        self.assertEqual((upload.state, upload.reason), ("failed", "unreachable"))
        routing.address = self.address
        self.billcraft.credentials.clear()
        upload.with_user(self.person).action_retry()
        self.assertEqual((upload.state, upload.reason), ("failed", "credential"))
        self.assertIn("rejected the credential", upload.result)
        # The scheduled action only repeats what can pass by itself.
        self.billcraft.credentials.add("bc_test")
        self.run_cron()
        self.assertEqual(upload.state, "failed")
        self.billcraft.status = 503
        upload.with_user(self.person).action_retry()
        self.billcraft.status = None
        self.run_cron()
        self.assertEqual((upload.state, upload.reason), ("accepted", False))
        self.assertEqual(self.billcraft.files, [PDF])

    def test_the_scheduled_action_continues_after_the_time_of_a_request(self):
        self.route()
        with patch("odoo.addons.billcraft_connector.models.billcraft_upload.REQUEST_TIME", -1):
            self.upload(PDF)
        self.assertEqual(self.uploads().state, "waiting")
        self.run_cron()
        self.assertEqual(self.uploads().state, "accepted")

    def test_overlapping_attempts_keep_a_success(self):
        self.route()
        with patch("odoo.addons.billcraft_connector.models.billcraft_upload.REQUEST_TIME", -1):
            self.upload(PDF + b"one", PDF + b"two")
        first, second = self.uploads().sudo()

        def send(*args):
            # Meanwhile, somebody selects Try Again for the second one, and then BillCraft stops.
            second.write({"state": "accepted", "document": "doc-9"})
            return "failed", "unreachable", None

        with patch("odoo.addons.billcraft_connector.client.send", side_effect=send) as sent:
            (first + second)._billcraft_send_all(45)
        self.assertEqual(sent.call_count, 1)
        self.assertEqual((first.state, second.state, second.document), ("failed", "accepted", "doc-9"))
        # Another transaction is sending the file.
        with patch.object(type(first), "try_lock_for_update", lambda upload: upload.browse()):
            first.with_user(self.person).action_retry()
        self.assertEqual((first.state, self.billcraft.requests), ("failed", []))

    def test_the_scheduled_action_checks_again_before_it_sends(self):
        self.route()
        for changes in ({"reason": "credential", "attempts": 1}, {"reason": "unreachable", "attempts": 10}):
            with self.subTest(changes=changes):
                self.uploads().sudo().unlink()
                with patch("odoo.addons.billcraft_connector.models.billcraft_upload.REQUEST_TIME", -1):
                    self.upload(PDF + b"one", PDF + b"two")
                second = self.uploads()[1].sudo()

                def send(*args):
                    # Meanwhile, somebody's own attempt for the second one fails.
                    second.write({"state": "failed", **changes})
                    return "accepted", None, "doc-1"

                with patch("odoo.addons.billcraft_connector.client.send", side_effect=send) as sent:
                    self.run_cron()
                self.assertEqual(sent.call_count, 1)
                self.assertEqual((second.state, second.attempts), ("failed", changes["attempts"]))
                # A person can still try again.
                second.with_user(self.person).action_retry()
                self.assertIn(second.state, ("accepted", "duplicate"))

    def test_unsuitable_files_are_refused_before_anything_is_sent(self):
        self.route()
        for content in (b"<Invoice/>", PDF + bytes(20 * 1024 * 1024)):
            with self.assertRaises(UserError):
                self.upload(PDF, content)
        self.assertFalse(self.uploads())
        self.assertEqual(self.billcraft.requests, [])

    def test_uploads_need_the_right_to_create_bills(self):
        self.route()
        reader = self._user("reader", "base.group_user", "account.group_account_readonly")
        with self.assertRaises(AccessError):
            self.upload(PDF, user=reader)
        self.upload(PDF)
        with self.assertRaises(AccessError):
            self.uploads().with_user(reader).action_retry()
        foreign = self._user("foreign", "base.group_user", "account.group_account_invoice")
        foreign.write({"company_ids": [Command.set(self.other_company.ids)], "company_id": self.other_company.id})
        self.assertFalse(self.env["billcraft.upload"].with_user(foreign).search([]))
        with self.assertRaises(AccessError):
            self.uploads().with_user(foreign).action_retry()

    # Emails

    def email(self, *files, **headers):
        message = EmailMessage()
        self.count_mail = getattr(self, "count_mail", 0) + 1
        for name, value in {"From": "vendor@example.com", "To": self.journal.alias_id.alias_full_name, "Subject": "Bill",
                            "Message-Id": f"<{self.count_mail}@example.com>", **headers}.items():
            message[name.replace("_", "-")] = value
        message.set_content("Please find the bill attached.")
        for name, content, kind in files:
            message.add_attachment(content, maintype="application", subtype=kind, filename=name)
        return self.env["mail.thread"].message_process("account.move", message.as_bytes())

    def prepare_alias(self, journal=None, name="vendor-bills", contact="everyone"):
        journal = journal or self.journal
        domain = self.env["mail.alias.domain"].search([], limit=1) or self.env["mail.alias.domain"].create(
            {"name": "erp.example.com"})
        journal.company_id.alias_domain_id = domain
        journal.alias_id.write({"alias_name": name, "alias_domain_id": domain.id, "alias_contact": contact})
        return journal.alias_id.alias_full_name

    def test_emailed_pdfs_are_forwarded(self):
        self.prepare_alias()
        self.route()
        count = self.env["account.move"].search_count([])
        self.email(("one.pdf", PDF + b"one", "pdf"), ("two.pdf", PDF + b"two", "octet-stream"), ("a.xml", b"<a/>", "xml"))
        uploads = self.uploads()
        self.assertEqual(uploads.mapped("name"), ["one.pdf", "two.pdf"])
        self.assertEqual(uploads.mapped("state"), ["waiting"] * 2)
        self.assertIn("vendor@example.com", uploads[0].source_email)
        self.assertIn("Please find", str(uploads[0].message_ids.mapped("body")))
        self.run_cron()
        self.assertEqual(self.billcraft.files, [PDF + b"one", PDF + b"two"])
        self.assertEqual(uploads.mapped("state"), ["accepted"] * 2)
        # An answer in the same conversation.
        self.email(("three.pdf", PDF + b"three", "pdf"), In_Reply_To="<1@example.com>")
        self.run_cron()
        self.assertEqual(self.billcraft.files[-1], PDF + b"three")
        self.assertEqual(self.env["account.move"].search_count([]), count)

    def test_answers_about_older_bills_are_forwarded(self):
        self.prepare_alias()
        self.email(("one.pdf", PDF + b"one", "pdf"))
        bill = self.env["account.move"].search([("journal_id", "=", self.journal.id)], order="id desc", limit=1)
        count = self.env["account.move"].search_count([])
        self.route()
        reply = {"In_Reply_To": "<1@example.com>"}
        self.email(("two.pdf", PDF + b"two", "pdf"), **reply)
        self.assertEqual(self.uploads().mapped("name"), ["two.pdf"])
        self.assertIn("two.pdf", bill.message_ids.attachment_ids.mapped("name"))
        # An answer without a PDF, or to another address, is only a message.
        self.email(("a.xml", b"<a/>", "xml"), **reply)
        self.email(("three.pdf", PDF + b"three", "pdf"), To="catchall@erp.example.com", **reply)
        self.assertEqual(len(self.uploads()), 1)
        self.run_cron()
        self.assertEqual(self.billcraft.files, [PDF + b"two"])
        self.assertEqual(self.env["account.move"].search_count([]), count)

    def test_answers_use_the_address_that_odoo_checked(self):
        address = self.prepare_alias()
        journal = self.env["account.journal"].search(
            [("type", "=", "purchase"), ("company_id", "=", self.other_company.id)], limit=1)
        # Odoo looks at the aliases in alphabetical order, and only at the first one.
        closed = self.prepare_alias(journal, "z-bills", "followers")
        self.email(("one.pdf", PDF + b"one", "pdf"))
        self.route()
        self.route(self.other_company)
        reply = {"In_Reply_To": "<1@example.com>"}
        self.email(("two.pdf", PDF + b"two", "pdf"), To="person@example.com", Cc=address, **reply)
        self.assertEqual(self.uploads().mapped("name"), ["two.pdf"])
        self.email(("three.pdf", PDF + b"three", "pdf"), To=f"{closed}, {address}", **reply)
        self.assertEqual(self.uploads().mapped("name"), ["two.pdf", "three.pdf"])
        self.assertEqual(self.uploads().company_id, self.company)
        self.email(("four.pdf", PDF + b"four", "pdf"), To=closed, **reply)
        self.assertEqual(len(self.uploads()), 2)

    def test_emails_without_an_attachment_go_back_to_the_sender(self):
        self.prepare_alias()
        self.route()
        count = self.env["account.move"].search_count([])
        with patch.object(type(self.env["account.move"]), "_routing_create_bounce_email") as bounce:
            self.email()
        self.assertIn("vendor@example.com", bounce.call_args.args[0])
        self.assertFalse(self.uploads())
        self.assertEqual(self.env["account.move"].search_count([]), count)

    def test_emails_without_a_pdf_are_kept_for_a_person(self):
        self.prepare_alias()
        self.route()
        self.email(("bill.xml", b"<Invoice/>", "xml"))
        upload = self.uploads()
        self.assertEqual((upload.name, upload.state, upload.reason), ("Bill", "failed", "no_pdf"))
        self.assertIn("bill.xml", upload.message_ids.attachment_ids.mapped("name"))
        self.run_cron()
        self.assertEqual(self.billcraft.requests, [])

    def test_emails_create_bills_while_the_setting_is_off(self):
        self.prepare_alias()
        count = self.env["account.move"].search_count([])
        self.email(("one.pdf", PDF, "pdf"))
        self.assertEqual(self.env["account.move"].search_count([]), count + 1)
        self.assertFalse(self.uploads())

    # Settings

    def test_only_administrators_can_read_the_settings(self):
        routing = self.route()
        for operation in ("read", "write"):
            with self.assertRaises(AccessError):
                routing.with_user(self.person).check_access(operation)
        self.assertNotIn("bc_test", str(self.uploads().fields_get()))

    def test_the_settings_are_checked(self):
        for values in ({"address": "http://billcraft.example.com"}, {"address": False}, {"credential": False},
                       {"credential": "a\r\nb"}, {"enabled": False, "notify": True, "address": False}):
            with self.subTest(values=values), self.assertRaises(ValidationError), self.env.cr.savepoint():
                self.route(**values)
        routing = self.route(address=self.address + "/")
        self.assertEqual(routing.address, self.address)
        self.assertEqual(routing.action_check()["params"]["type"], "success")
        self.billcraft.credentials.clear()
        self.assertEqual(routing.action_check()["params"]["type"], "danger")
        self.assertEqual(self.billcraft.files, [])
