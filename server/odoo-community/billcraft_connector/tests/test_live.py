"""The live connection, and uploads that BillCraft fetches itself. dev/test_concurrency.py has the simultaneous part."""
import json
import time
from unittest.mock import MagicMock, patch

from odoo.exceptions import UserError, ValidationError
from odoo.tests import HttpCase, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from .. import client
from ..models import billcraft_connection as live
# Not the classes themselves, because Odoo would run their tests again.
from . import test_connector, test_routing


@tagged("post_install", "-at_install")
class TestLive(AccountTestInvoicingCommon, HttpCase):
    for _name in ("_user", "_key", "new"):
        locals()[_name] = test_connector.TestConnector.__dict__[_name]
    for _name in ("call", "money", "draft", "send"):
        locals()[_name] = getattr(test_connector.TestConnector, _name)
    for _name in ("route", "upload", "uploads", "moves"):
        locals()[_name] = getattr(test_routing.TestRouting, _name)
    del _name

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.count = 0
        cls.company = cls.env.company
        cls.other_company = cls.setup_other_company()["company"]
        cls.key = cls._key(cls._user("billcraft", "billcraft_connector.group_connector"))
        cls.vendor = cls.env["res.partner"].create({"name": "Vendor", "is_company": True})
        cls.person = cls._user("person", "base.group_user", "account.group_account_invoice")
        cls.journal = cls.company_data["default_journal_purchase"]

    def setUp(self):
        super().setUp()
        test_routing.start_billcraft(self)
        self.startPatcher(patch.object(self.env.cr, "rollback", self.env.cr.flush))

    def post(self, name, data):
        self.env.cr.flush()
        response = self.url_open(f"/billcraft/v1/{name}", data=json.dumps(data), headers={
            "Authorization": f"Bearer {self.key}", "Content-Type": "application/json"})
        self.env.invalidate_all()
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def poll(self, position, wait=0, accepts=(), reader="test"):
        return self.post("changes", {"company": str(self.company.id), "reader": reader, "position": position,
                                     "wait": wait, "accepts": list(accepts)})

    def answer(self, request, outcome="done", document=None, reason=None):
        self.post("results", {"company": str(self.company.id), "results": [
            {"request": request["id"], "outcome": outcome, "document": document, "reason": reason}]})

    @property
    def connection(self):
        return self.env["billcraft.connection"]._billcraft_of(self.company)

    @property
    def rows(self):
        return self.env["billcraft.change"].sudo().search([])

    def note(self, day="2026-12-11"):
        changes = self.env["billcraft.change"]
        changes._billcraft_note(periods=[(self.company.id, 7, day)])
        self.env.cr.precommit.run()

    def test_changes_are_stored_once_billcraft_has_connected(self):
        self.note()
        self.assertFalse(self.rows)
        first = self.poll(None)
        self.assertTrue(first["reset"])
        self.note()
        found = self.poll(first["position"])
        self.assertEqual(found["bank_periods"], [{"bank_account": "7", "from": "2026-12-11", "through": "2026-12-11"}])
        self.assertEqual(self.poll(first["position"])["bank_periods"], found["bank_periods"])
        last = self.connection
        self.assertEqual((last.confirmed, last.handed), (0, 2))
        self.assertEqual(self.poll(f"{last.epoch}:2")["bank_periods"], [])
        self.assertFalse(self.rows)

    def test_a_list_that_grows_or_ages_too_much_starts_again(self):
        for limit in ({"MAX_ROWS": 0}, {"MAX_AGE": -1}):
            position = self.poll(None)["position"]
            self.note()
            self.env["billcraft.change"]._cron_notify()
            self.assertEqual(len(self.rows), 1)
            with patch.multiple(live, **limit):
                self.env["billcraft.change"]._cron_notify()
            self.note()
            self.assertFalse(self.rows)
            self.assertTrue(self.poll(position)["reset"])

    def test_a_change_is_not_also_sent_as_a_notification(self):
        self.route(enabled=False, notify=True)
        position = self.poll(None)["position"]
        self.note()
        self.env["billcraft.change"]._cron_notify()
        self.assertFalse(self.billcraft.changes)
        # BillCraft stopped, and it does not accept the notification either.
        self.connection.seen = time.time() - live.ACTIVE - 1
        self.billcraft.credentials.clear()
        self.env["billcraft.change"]._cron_notify()
        self.assertEqual(len(self.poll(position)["bank_periods"]), 1)
        self.billcraft.credentials.add("bc_test")
        self.note("2026-10-01")
        self.connection.seen = time.time() - live.ACTIVE - 1
        self.env["billcraft.change"]._cron_notify()
        self.env["billcraft.change"]._cron_notify()
        self.assertEqual([change["bank_periods"][0]["from"] for change in self.billcraft.changes], ["2026-10-01"])
        # The notification can have reached another BillCraft than this one.
        position = f"{self.connection.epoch}:{self.connection.handed}"
        self.assertEqual(self.poll(position)["bank_periods"][0]["from"], "2026-10-01")
        # A full list still becomes notifications.
        self.note("2026-10-02")
        self.connection.seen = time.time() - live.ACTIVE - 1
        with patch.object(live, "MAX_ROWS", 0):
            self.env["billcraft.change"]._cron_notify()
        self.assertEqual(self.billcraft.changes[-1]["bank_periods"][0]["from"], "2026-10-02")
        self.assertFalse(self.rows)

    def test_everything_is_read_once_more_after_the_first_connection(self):
        """A long import can have begun before it."""
        position = self.poll(None)["position"]
        self.assertFalse(self.poll(position)["reset"])
        self.connection.again_at = time.time() - 1
        found = self.poll(position)
        self.assertTrue(found["reset"])
        self.assertFalse(self.poll(found["position"])["reset"])
        self.assertFalse(self.connection.again_at)

    def test_a_copy_of_billcraft_takes_over_after_a_minute(self):
        position = self.poll(None)["position"]
        self.note()
        first = self.poll(position)
        self.connection.seen = time.time() - live.RESERVED - 1
        # The copy has not saved the last batch, so it gets it again.
        self.assertEqual(self.poll(position, reader="copy")["bank_periods"], first["bank_periods"])
        self.poll(f"{self.connection.epoch}:2", reader="copy")
        # The first one returns with a position that the copy has already passed.
        self.connection.seen = time.time() - live.RESERVED - 1
        self.assertTrue(self.poll(first["position"])["reset"])

    def test_a_large_reconciliation_arrives_in_parts(self):
        position = self.poll(None)["position"]
        self.rows.create([{"company_id": self.company.id, "bill_number": number + 1} for number in range(live.ROWS + 20)])
        found = []
        while (part := self.poll(position))["position"] != position:
            self.assertLessEqual(len(part["invoices"]), live.ROWS)
            position = part["position"]
            found += part["invoices"]
        self.assertCountEqual(found, [str(number + 1) for number in range(live.ROWS + 20)])

    def test_only_the_service_account_can_use_the_list(self):
        self.key = self._key(self.person)
        for name in ("changes", "results"):
            response = self.url_open(f"/billcraft/v1/{name}", data=json.dumps({
                "company": str(self.company.id), "reader": "x", "position": None, "wait": 0, "accepts": [],
                "results": []}), headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"})
            self.assertEqual(response.status_code, 403)

    def test_files_wait_for_billcraft_after_the_address_is_gone(self):
        self.billcraft.credentials.clear()
        routing = self.route()
        self.upload(test_routing.PDF)
        upload = self.uploads()
        upload.sudo().write({"state": "failed", "reason": client.UNREACHABLE})
        routing.write({"address": False, "credential": False})
        self.env["billcraft.upload"]._cron_send()
        self.assertEqual((upload.state, upload.reason, len(self.rows)), ("waiting", "offline", 1))
        sent = upload.sent_at
        self.env["billcraft.upload"]._cron_send()
        self.assertEqual((upload.sent_at, len(self.rows)), (sent, 1))

    def test_only_a_few_requests_wait(self):
        position = self.poll(None)["position"]
        self.env["billcraft.connection"].sudo().create(
            {"company_id": self.other_company.id, "waiting_until": time.time() + 60})
        for limit, waits in ((1, False), (2, True)):
            self.env["ir.config_parameter"].sudo().set_str("billcraft.waiting_requests", str(limit))
            started = time.monotonic()
            self.poll(position, 2)
            self.assertEqual(time.monotonic() - started > 1.8, waits)
        self.env["ir.config_parameter"].sudo().set_str("billcraft.waiting_requests", "")
        for workers, threads, limit in ((0, 5, 1), (0, 9, 3), (2, 9, 0), (6, 9, 2)):
            with patch.object(live, "config", MagicMock(max_http_threads=threads)) as config:
                config.__getitem__.side_effect = {"workers": workers}.get
                self.assertEqual(self.env["billcraft.connection"]._billcraft_limit(), limit)

    # Uploads

    def fetch(self, request):
        self.env.cr.flush()
        return self.url_open(f"/billcraft/v1/upload?company={self.company.id}&request={request['id']}", headers={
            "Authorization": f"Bearer {self.key}"})

    def test_billcraft_fetches_uploads_without_an_address(self):
        self.route(address=False, credential=False)
        self.upload(test_routing.PDF)
        upload = self.uploads()
        self.assertEqual((upload.state, upload.reason), ("waiting", "offline"))
        position = self.poll(None)["position"]
        # BillCraft does not allow uploads yet.
        self.assertFalse(self.poll(position)["requests"])
        upload.with_user(self.person).action_retry()
        self.assertIn("does not accept", upload.result)
        found = self.poll(position, accepts=["upload"])
        [request] = found["requests"]
        self.assertEqual(request["input"]["file_name"], upload.name)
        content = self.fetch(request)
        self.assertEqual((content.headers["Content-Type"], content.content), ("application/pdf", test_routing.PDF))
        # Not again until BillCraft answers, but after a reset. The scheduled action leaves it alone.
        self.assertFalse(self.poll(found["position"], accepts=["upload"])["requests"])
        self.env["billcraft.upload"]._cron_send()
        upload.with_user(self.person).action_retry()
        self.assertEqual((upload.reason, len(self.rows)), ("asked", 1))
        self.assertFalse(self.poll(None, accepts=["upload"])["requests"])
        found = self.poll(f"{self.connection.epoch}:0", accepts=["upload"])
        self.assertEqual(found["requests"], [request])
        with patch.object(type(self.person), "_bus_send") as told:
            self.answer(request, document="doc-1")
            self.answer(request, "refused")
        self.assertEqual((upload.state, upload.document), ("accepted", "doc-1"))
        self.assertEqual(told.call_count, 1)
        self.assertEqual(self.fetch(request).status_code, 409)
        self.assertFalse(self.billcraft.requests)

    def test_the_person_sees_why_billcraft_took_no_file(self):
        self.route(address=False, credential=False)
        self.poll(None)
        for outcome, reason, state, text in [
            ("known", "pending", "duplicate", "waiting in the inbox"),
            ("known", "surprise", "duplicate", "ignored and deleted"),
            ("refused", "rejected", "failed", "Only PDFs"),
            ("refused", "missing", "failed", "missing"),
            ("refused", "unavailable", "failed", "Try again later"),
            ("not_allowed", None, "failed", "does not accept uploads"),
            ("unsupported", None, "failed", "cannot fetch uploads"),
        ]:
            self.upload(test_routing.PDF + outcome.encode())
            upload = self.uploads()[-1]
            [request] = self.poll(f"{self.connection.epoch}:{self.connection.handed}", accepts=["upload"])["requests"]
            self.answer(request, outcome, "doc", reason)
            self.assertEqual(upload.state, state)
            self.assertIn(text, upload.result)
        # Another attempt is a new request, and it ends with the upload.
        upload.with_user(self.person).action_retry()
        self.assertNotEqual(self.rows.token, request["id"])
        upload.sudo().unlink()
        self.assertFalse(self.rows)

    def test_settings_without_an_address(self):
        routing = self.route(address=False, credential=False)
        self.assertIn("not connected yet", routing.live_state)
        with self.assertRaisesRegex(UserError, "Upload button"):
            self.moves().create({"move_type": "in_invoice"})
        self.poll(None, accepts=[client.UPLOAD_REQUEST])
        routing.invalidate_recordset()
        self.assertEqual(routing.live_state, "Connected")
        for values in ({"address": self.address}, {"credential": "bc_test"}, {"notify": True}):
            with self.assertRaises(ValidationError), self.env.cr.savepoint():
                routing.write(values)
