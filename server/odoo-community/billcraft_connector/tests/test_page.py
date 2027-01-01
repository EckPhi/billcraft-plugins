"""The BillCraft page, as the browser asks for it."""
import json
import re
import time
from unittest.mock import patch

from odoo import Command
from odoo.tests import HttpCase, tagged
from odoo.tools import file_path, mute_logger
from odoo.tools.translate import PoFileReader, TranslationModuleReader

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from .. import overview
from ..models import billcraft_connection as live
# Not the classes themselves, because Odoo would run their tests again.
from . import test_live, test_routing

URL = "https://billcraft.example.com/#/open/home/inbox"
ENTRY = {"id": "doc-1", "kind": "review", "title": "Example & <Energy>", "invoice_number": "R-1",
         "invoice_date": "2026-12-01", "month": None, "amount": {"amount": "120.10", "currency": "EUR", "scale": 2},
         "due": None, "url": URL + "/doc-1", "secret": "x"}
OPEN = {"version": 1, "made_at": "2026-12-31T10:00:00Z", "later": True,
        "sections": [{"id": "inbox", "count": 63, "url": URL, "entries": [ENTRY]}]}


@tagged("post_install", "-at_install")
class TestPage(AccountTestInvoicingCommon, HttpCase):
    for _name in ("_user", "_key", "new"):
        locals()[_name] = test_live.TestLive.__dict__[_name]
    for _name in ("route", "uploads", "poll", "answer"):
        locals()[_name] = getattr(test_live.TestLive, _name)
    connection = test_live.TestLive.__dict__["connection"]
    del _name

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.count = 0
        cls.company = cls.env.company
        cls.other_company = cls.setup_other_company()["company"]
        cls.key = cls._key(cls._user("billcraft", "billcraft_connector.group_connector"))
        cls.person = cls._user("person", "base.group_user", "account.group_account_invoice")

    def setUp(self):
        super().setUp()
        test_routing.start_billcraft(self)
        self.startPatcher(patch.object(self.env.cr, "rollback", self.env.cr.flush))

    def post(self, name, data):
        # BillCraft has no session.
        self.authenticate(None, None)
        return test_live.TestLive.post(self, name, data)

    def call(self, method, login="person", companies=None, **params):
        """The result, or the message of the error."""
        self.env.cr.flush()
        self.authenticate(login, login + "-password")
        companies = (companies or self.company).ids
        with mute_logger("odoo.http"):
            reply = self.url_open(f"/billcraft/page/{method}", json={
                "params": {"company_ids": companies, **params}}).json()
        self.env.invalidate_all()
        return reply["result"] if "result" in reply else reply["error"]["data"]["message"]

    def upload(self, content, name="bill.pdf", company=None, login="person"):
        self.env.cr.flush()
        self.authenticate(login, login + "-password")
        with mute_logger("odoo.http"):
            response = self.url_open("/billcraft/page/upload", files={"file": (name, content, "application/pdf")}, data={
                "csrf_token": self.csrf_token(), "company_id": (company or self.company).id})
        self.env.invalidate_all()
        return response.json()

    def share(self, found, reader="test"):
        self.post("overview", {"company": str(self.company.id), "reader": reader, "overview": found})

    def test_nothing_is_set_up(self):
        found = self.call("state")
        self.assertEqual(found["connection"], {"state": "never", "seen": None, "problem": None})
        self.assertEqual(found["overview"], {"state": "unknown", "received": None, "sections": []})
        self.assertEqual(found["uploads"], {"allowed": True, "possible": False, "recent": []})
        self.assertIsNone(found["inbox"])
        self.assertIn("does not accept uploads", self.upload(b"%PDF-1.7 a")["text"])

    def test_open_work_is_shown_until_billcraft_turns_it_off(self):
        self.poll(None)
        # An older BillCraft never sends anything about it.
        self.assertEqual(self.call("state")["overview"]["state"], "unknown")
        self.share(OPEN)
        found = self.call("state")
        self.assertEqual(found["connection"]["state"], "active")
        entry = {**ENTRY, "amount": {"amount": "120.10", "currency": "EUR"}}
        entry.pop("secret")
        self.assertEqual(found["overview"]["sections"], [{**OPEN["sections"][0], "entries": [entry]}])
        self.share(None)
        self.assertEqual(self.call("state")["overview"]["state"], "off")

    def test_an_absent_billcraft_leaves_its_last_open_work_for_a_week(self):
        self.poll(None)
        self.share(OPEN)
        self.connection.seen = time.time() - live.ACTIVE - 1
        found = self.call("state")
        self.assertEqual((found["connection"]["state"], found["overview"]["state"]), ("away", "on"))
        self.connection.seen = time.time() - live.MAX_AGE - 1
        self.env["billcraft.connection"]._billcraft_tidy()
        found = self.call("state")
        self.assertEqual((found["connection"]["state"], found["overview"]["state"]), ("away", "unknown"))

    def test_files_also_wait_for_a_billcraft_that_was_away_for_long(self):
        self.poll(None, accepts=["upload"])
        self.connection.seen = time.time() - live.MAX_AGE - 1
        self.env["billcraft.connection"]._billcraft_tidy()
        self.assertTrue(self.call("state")["uploads"]["possible"])
        sent = self.upload(b"%PDF-1.7 a")
        self.assertIn("not connected right now", sent["text"])
        self.assertEqual(self.call("retry", upload_id=int(sent["id"]))["state"], "waiting")
        position = self.poll(None, accepts=["upload"])["position"]
        [request] = self.poll(position, accepts=["upload"])["requests"]
        self.answer(request, "done", "doc", None)
        self.assertEqual(self.call("state")["uploads"]["recent"][0]["state"], "accepted")

    def test_only_the_connected_billcraft_sends_open_work(self):
        position = self.poll(None)["position"]
        self.share(OPEN)
        for reader, sent, status in (("other", OPEN, 409), ("test", {"version": 2}, 400), ("test", "x", 400)):
            self.authenticate(None, None)
            response = self.url_open("/billcraft/v1/overview", data=json.dumps({
                "company": str(self.company.id), "reader": reader, "overview": sent}), headers={
                    "Authorization": f"Bearer {self.key}", "Content-Type": "application/json"})
            self.assertEqual(response.status_code, status, response.text)
        # The same BillCraft after a restart, and then another one.
        self.connection.seen = 0
        self.poll(position, reader="restarted")
        self.assertEqual(self.call("state")["overview"]["state"], "on")
        self.connection.seen = 0
        self.poll(None, reader="other")
        self.assertEqual(self.call("state")["overview"]["state"], "unknown")

    def test_each_company_is_separate(self):
        self.poll(None)
        self.share(OPEN)
        self.assertEqual(self.call("state", company_id=self.other_company.id), "You cannot use this company.")
        self.assertNotIsInstance(self.call("state", companies=self.other_company), dict)
        self.assertNotIsInstance(self.call("state", companies=self.company | self.other_company), dict)
        self.assertIn("error", self.upload(b"%PDF-1.7 a", company=self.other_company))
        self.assertFalse(self.uploads())
        self.person.company_ids = [Command.link(self.other_company.id)]
        found = self.call("state", companies=self.company | self.other_company, company_id=self.other_company.id)
        self.assertEqual([entry["id"] for entry in found["companies"]],
                         [str(company.id) for company in self.env["res.company"].browse(
                             (self.company | self.other_company).ids)])
        self.assertEqual((found["connection"]["state"], found["overview"]["state"]), ("never", "unknown"))

    def test_other_people_see_nothing(self):
        self._user("nobody", "base.group_user")
        for login in ("nobody", "billcraft"):
            self.assertNotIsInstance(self.call("state", login), dict)
            self.assertIn("error", self.upload(b"%PDF-1.7 a", login=login))
        self._user("reader", "base.group_user", "account.group_account_readonly")
        self.poll(None, accepts=["upload"])
        self.assertEqual(self.call("state", "reader")["uploads"], {"allowed": False, "possible": True, "recent": []})
        self.assertIn("error", self.upload(b"%PDF-1.7 a", login="reader"))
        self.assertFalse(self.uploads())

    def test_billcraft_fetches_uploads_without_routing(self):
        position = self.poll(None, accepts=["upload"])["position"]
        self.assertIn("Only PDF", self.upload(b"text")["error"])
        self.assertFalse(self.uploads())
        for outcome, document, state in (("done", None, "accepted"), ("known", "pending", "duplicate"),
                                         ("refused", "rejected", "failed")):
            sent = self.upload(b"%PDF-1.7 " + outcome.encode(), f"{outcome}.pdf")
            self.assertEqual((sent["state"], sent["file_name"]), ("waiting", f"{outcome}.pdf"))
            found = self.poll(position, accepts=["upload"])
            position = found["position"]
            self.answer(found["requests"][0], outcome, "doc", document)
            [upload] = [row for row in self.call("state")["uploads"]["recent"] if row["id"] == sent["id"]]
            self.assertEqual(upload["state"], state)
        self.assertEqual(self.call("retry", upload_id=int(sent["id"]))["state"], "waiting")
        # Bills can still be entered by hand, because the company is not routed.
        self.assertTrue(self.env["account.move"].with_user(self.person).create({"move_type": "in_invoice"}))

    def test_a_revoked_credential_is_shown_without_its_value(self):
        self.route(notify=True, notify_result="credential")
        self.billcraft.credentials.clear()
        sent = self.upload(b"%PDF-1.7 a")
        self.assertEqual((sent["state"], "credential" in sent["text"]), ("failed", True))
        found = self.call("state")
        self.assertEqual(found["connection"]["problem"], "credential")
        self.assertEqual(found["inbox"], self.address + "/#/inbox")
        self.assertNotIn("bc_test", json.dumps(found))

    def test_the_page_opens_from_the_menu(self):
        names = ("root", "overview", "uploads", "configuration", "bill_routing")

        def visible(user):
            shown = self.env["ir.ui.menu"].with_user(user)._visible_menu_ids()
            return [name for name in names if self.env.ref(f"billcraft_connector.menu_{name}").id in shown]

        self.assertEqual(visible(self.person), ["root", "overview", "uploads"])
        # Nobody gets an app without anything in it.
        self.assertEqual(visible(self._user("nobody", "base.group_user")), [])
        self.assertEqual(visible(self._user("admin of Odoo", "base.group_system")),
                         ["root", "configuration", "bill_routing"])
        self.assertTrue(self.env.ref("billcraft_connector.menu_root").web_icon_data)
        self.assertTrue(self.env["ir.module.module"].search([("name", "=", "billcraft_connector")]).application)
        files = self.env["ir.asset"]._get_asset_paths("web.assets_backend", {})
        loaded = [path for path, *_ in files if path.startswith("/billcraft_connector/")]
        self.assertEqual(sorted(loaded), [
            f"/billcraft_connector/static/src/page/{name}" for name in ("billcraft.css", "page.js", "page.xml", "shared.js")])

    def test_german(self):
        self.env["res.lang"]._activate_lang("de_DE")
        self.person.lang = "de_DE"
        self.assertEqual(self.call("retry", upload_id=0), "Den Upload gibt es nicht mehr.")
        found = self.url_open("/web/webclient/translations?lang=de_DE&mods=billcraft_connector").json()
        texts = {text["id"]: text["string"] for text in found["modules"]["billcraft_connector"]["messages"]}
        self.assertEqual((texts["Open"], texts["Match"]), ("Offen", "Abgleichen"))
        # The answer comes with BillCraft's account, which has another language.
        position = self.poll(None, accepts=["upload"])["position"]
        self.upload(b"%PDF-1.7 a")
        [request] = self.poll(position, accepts=["upload"])["requests"]
        with patch.object(type(self.person), "_bus_send") as told:
            self.answer(request, "refused", None, "rejected")
        self.assertEqual(told.call_args.args[1]["message"], "BillCraft hat diese Datei nicht angenommen. Nur PDFs sind möglich.")

    def test_forms_and_lists_have_german_texts(self):
        def of_records(rows, record):
            # Which fields a chatter adds depends on the installed modules.
            return {row["src"] for row in rows if row["type"].startswith("model")
                    and not re.search("field_billcraft_upload__(message_|has_message)", row[record])}

        names = ("module", "type", "name", "res_id", "src", "value", "comments")
        rows = [dict(zip(names, row)) for row in TranslationModuleReader(self.env.cr, ["billcraft_connector"])]
        # Odoo itself translates the names of its own models.
        shown = of_records((row for row in rows if not (row["name"] == "ir.model,name" and ".model_billcraft_" not in f".{row['res_id']}")), "res_id")
        with open(file_path("billcraft_connector/i18n/de.po"), "rb") as file:
            german = list(PoFileReader(file))
        self.assertEqual(of_records(german, "imd_name"), shown)
        self.assertEqual([row["src"] for row in german if not row["value"]], [])
        self.env["res.lang"]._activate_lang("de_DE")
        self.env["ir.module.module"]._load_module_terms(["billcraft_connector"], ["de_DE"])
        found = self.env["billcraft.routing"].with_context(lang="de_DE").get_view(view_type="form")["arch"]
        self.assertIn("kommen in den Eingang von BillCraft", found)
        self.assertNotIn("Leave the address", found)

    def test_only_web_addresses_become_links(self):
        for url in ("javascript:alert(1)", "https:", "//x", 1):
            with self.assertRaises(ValueError):
                overview.link(url)
