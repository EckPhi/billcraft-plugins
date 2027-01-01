"""The BillCraft page, as the browser asks for it. test.py runs this in the container of start.py."""

import json
import sys
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import admin
import frappe
from frappe.permissions import add_user_permission
from test_live import LiveTests
from test_native import SETTINGS, NativeTests, new, send
from test_routing import API, PERSON, RoutingTests

from billcraft_connector import install, live, overview, page, uploads

URL = "https://billcraft.example.com/#/open/home/inbox"
ENTRY = {"id": "doc-1", "kind": "review", "title": "Example & <Energy>", "invoice_number": "R-1",
         "invoice_date": "2026-12-01", "month": None, "amount": {"amount": "120.10", "currency": "EUR", "scale": 2},
         "due": None, "url": URL + "/doc-1", "secret": "x"}  # fmt: skip
OPEN = {"version": 1, "made_at": "2026-12-31T10:00:00Z", "later": True,
        "sections": [{"id": "inbox", "count": 63, "url": URL, "entries": [ENTRY]}]}  # fmt: skip


class PageTests(unittest.TestCase):
    commit, content = NativeTests.commit, RoutingTests.content
    route, reset, request = RoutingTests.route, RoutingTests.reset, RoutingTests.request
    upload, retry, answer = RoutingTests.upload, RoutingTests.retry, LiveTests.answer
    poll = LiveTests.poll
    setUpClass = classmethod(RoutingTests.setUpClass.__func__)

    def setUp(self):
        RoutingTests.setUp(self)
        self.reset()

    def state(self, company=None, authorization=None):
        """What the browser gets, or None if it is refused."""
        self.commit()
        url = API + "method/billcraft_connector.page.state" + (f"?{urlencode({'company': company})}" if company else "")
        try:
            with urlopen(Request(url, headers={"Authorization": authorization or self.person}), timeout=100) as reply:
                return json.loads(reply.read())["message"]
        except HTTPError as error:
            self.assertEqual(error.code, 403)
            return None
        finally:
            frappe.db.rollback()

    def share(self, found, reader="test", status=200):
        code, reply = send("overview", body={"company": SETTINGS["company"], "reader": reader, "overview": found})
        self.assertEqual(code, status, reply)
        frappe.db.rollback()

    def seen(self, ago):
        frappe.db.set_value(live.CONNECTION, {"company": SETTINGS["company"]}, "seen", time.time() - ago)
        self.commit()

    def user(self, *roles):
        email = new("user") + "@example.com"
        authorization = admin.account(email, roles[0])
        frappe.get_doc("User", email).add_roles(*roles)
        self.commit()
        return email, authorization

    def test_nothing_is_set_up(self):
        found = self.state()
        self.assertEqual((found["company"], found["companies"]),
                         (SETTINGS["company"], [{"id": SETTINGS["company"], "name": SETTINGS["company"]}]))  # fmt: skip
        self.assertEqual(found["connection"], {"state": "never", "seen": None, "uploads": False, "problem": None})
        self.assertEqual(found["overview"], {"state": "unknown", "received": None, "sections": []})
        self.assertEqual((found["uploads"]["allowed"], found["uploads"]["possible"]), (True, False))
        self.assertIsNone(found["inbox"])
        status, reply = self.upload(self.content())
        self.assertEqual(status, 417)
        self.assertIn("does not accept uploads", str(reply))

    def test_open_work_is_shown_until_billcraft_turns_it_off(self):
        self.poll(None)
        # An older BillCraft never sends anything about it.
        self.assertEqual(self.state()["overview"]["state"], "unknown")
        self.share(OPEN)
        found = self.state()
        self.assertEqual(found["connection"]["state"], "active")
        entry = {**ENTRY, "amount": {"amount": "120.10", "currency": "EUR"}}
        entry.pop("secret")
        self.assertEqual(found["overview"]["sections"], [{**OPEN["sections"][0], "entries": [entry]}])
        self.share(None)
        self.assertEqual(self.state()["overview"]["state"], "off")

    def test_german(self):
        from frappe.translate import get_all_translations, get_translations_from_apps, print_language

        found = get_all_translations("de")
        self.assertEqual((found["Open:BillCraft"], found["Match:BillCraft"]), ("Offen", "Abgleichen"))
        for text in ("Not Sent:BillCraft Upload", "Service From:Purchase Invoice", "Check Connection:BillCraft", "BillCraft Routing"):
            self.assertIn(text, found)
        # The app does not change a text of ERPNext.
        own, others = (get_translations_from_apps("de", apps) for apps in (["billcraft_connector"], ["frappe", "erpnext"]))
        self.assertTrue(own)
        self.assertEqual(set(own) & set(others), set())
        frappe.db.set_value("User", PERSON, "language", "de")
        self.addCleanup(frappe.clear_cache, user=PERSON)
        self.addCleanup(self.commit)
        self.addCleanup(frappe.db.set_value, "User", PERSON, "language", None)
        self.commit()
        frappe.clear_cache(user=PERSON)
        with print_language("de"), self.assertRaisesRegex(frappe.ValidationError, "nimmt für dieses Unternehmen keine Dateien an"):
            uploads.check_access(SETTINGS["company"])
        with print_language("de"):
            self.assertEqual(uploads.shown("The file is missing or has changed. Upload it again."), "Die Datei fehlt oder wurde geändert. Laden Sie sie erneut hoch.")
        position = self.poll(None, accepts=["upload"])["position"]
        _, sent = self.upload(self.content())
        # The answer comes with BillCraft's account, which has another language.
        [request] = self.poll(position, accepts=["upload"])["requests"]
        self.answer(request, "refused", None, "rejected")
        [upload] = [row for row in self.state()["uploads"]["recent"] if row["id"] == sent["name"]]
        self.assertEqual(upload["text"], "BillCraft hat diese Datei nicht angenommen. Nur PDFs sind möglich.")

    def test_an_absent_billcraft_leaves_its_last_open_work_for_a_week(self):
        self.poll(None)
        self.share(OPEN)
        self.seen(live.ACTIVE + 1)
        found = self.state()
        self.assertEqual((found["connection"]["state"], found["overview"]["state"]), ("away", "on"))
        self.seen(live.MAX_AGE + 1)
        live.tidy()
        found = self.state()
        self.assertEqual((found["connection"]["state"], found["overview"]["state"]), ("away", "unknown"))

    def test_files_also_wait_for_a_billcraft_that_was_away_for_long(self):
        self.poll(None, accepts=["upload"])
        self.seen(live.MAX_AGE + 1)
        live.tidy()
        self.commit()
        self.assertTrue(self.state()["uploads"]["possible"])
        _, sent = self.upload(self.content())
        self.assertIn("not connected right now", sent["reason"])
        self.assertEqual(self.retry(sent["name"])["status"], "Not Sent")
        position = self.poll(None, accepts=["upload"])["position"]
        [request] = self.poll(position, accepts=["upload"])["requests"]
        self.answer(request, "done", "doc", None)
        self.assertEqual(self.state()["uploads"]["recent"][0]["state"], "accepted")

    def test_only_the_connected_billcraft_sends_open_work(self):
        position = self.poll(None)["position"]
        self.share(OPEN)
        self.share(OPEN, "other", 409)
        for invalid in ({}, {"version": 2}, "x", {**OPEN, "sections": [{**OPEN["sections"][0], "url": "javascript:alert(1)"}]}):
            self.share(invalid, status=400)
        person = {"company": SETTINGS["company"], "reader": "test", "overview": None}
        self.assertEqual(send("overview", body=person, authorization=self.person)[0], 403)
        # The same BillCraft after a restart, and then another one.
        self.seen(live.RESERVED + 1)
        self.poll(position, reader="restarted")
        self.assertEqual(self.state()["overview"]["state"], "on")
        self.seen(live.RESERVED + 1)
        self.poll(None, reader="other")
        self.assertEqual(self.state()["overview"]["state"], "unknown")

    def test_each_company_is_separate(self):
        self.poll(None)
        self.share(OPEN)
        other = SETTINGS["other_company"]
        self.assertIsNone(self.state(other))
        self.assertEqual(self.upload(self.content(), company=other)[0], 403)
        email, both = self.user("Accounts User")
        add_user_permission("Company", other, email)
        self.assertEqual({entry["id"] for entry in self.state(authorization=both)["companies"]}, {SETTINGS["company"], other})
        self.assertEqual(self.state(SETTINGS["company"], both)["overview"]["state"], "on")
        # A limit that only applies to invoices.
        email, limited = self.user("Accounts User")
        for name in frappe.get_all("User Permission", {"user": email}, pluck="name"):
            frappe.db.set_value("User Permission", name, {
                "for_value": other, "apply_to_all_doctypes": 0, "applicable_for": "Purchase Invoice"})
        frappe.cache.hdel("user_permissions", email)
        self.assertEqual([entry["id"] for entry in self.state(authorization=limited)["companies"]], [other])
        self.assertIsNone(self.state(SETTINGS["company"], limited))
        self.assertEqual(self.upload(self.content(), authorization=limited)[0], 403)
        found = self.state(other, both)
        self.assertEqual((found["connection"]["state"], found["overview"]["state"]), ("never", "unknown"))

    def test_people_see_only_what_they_may_read(self):
        self.poll(None, accepts=["upload"])
        self.share(OPEN)
        email, stranger = self.user("Stock User")
        self.assertIsNone(self.state(authorization=stranger))
        # One shared invoice does not open the list of all others.
        invoice = RoutingTests.invoice(self).insert()
        frappe.share.add(invoice.doctype, invoice.name, email, read=1)
        self.assertIsNone(self.state(authorization=stranger))
        _, auditor = self.user("Auditor")
        found = self.state(authorization=auditor)
        self.assertEqual((found["overview"]["state"], found["uploads"]),
                         ("on", {"allowed": False, "possible": True, "recent": []}))  # fmt: skip
        self.assertEqual(self.upload(self.content(), authorization=auditor)[0], 403)
        # BillCraft's list has the invoices of all suppliers.
        email, limited = self.user("Accounts User")
        add_user_permission("Supplier", self.supplier, email)
        self.assertEqual(self.state(authorization=limited)["overview"], {
            "state": "limited", "sections": [], "received": self.state()["overview"]["received"]})  # fmt: skip
        # The service account only reaches its own company, like in the other endpoints.
        service = SETTINGS["authorization"]
        self.assertEqual([entry["id"] for entry in self.state(authorization=service)["companies"]], [SETTINGS["company"]])
        self.assertIsNone(self.state(SETTINGS["other_company"], service))

    def test_billcraft_fetches_uploads_without_routing(self):
        position = self.poll(None, accepts=["upload"])["position"]
        self.assertTrue(self.state()["uploads"]["possible"])
        self.assertEqual(self.upload(b"text")[0], 417)
        for outcome, reason, state in (("done", None, "accepted"), ("known", "pending", "duplicate"),
                                       ("refused", "rejected", "failed")):  # fmt: skip
            _, sent = self.upload(self.content())
            self.assertEqual(sent["status"], "Not Sent")
            found = self.poll(position, accepts=["upload"])
            position = found["position"]
            self.answer(found["requests"][0], outcome, "doc", reason)
            first = self.state()["uploads"]["recent"][0]
            self.assertEqual((first["id"], first["state"]), (sent["name"], state))
            self.assertLess(abs(frappe.utils.get_datetime(first["at"][:-1]).timestamp() - time.time()), 86400)
        self.assertEqual(self.retry(sent["name"])["status"], "Not Sent")
        # Invoices can still be entered by hand, because the company is not routed.
        RoutingTests.invoice(self).insert()

    def test_a_revoked_credential_is_shown_without_its_value(self):
        settings = self.route(notify=1)
        settings.db_set("notify_result", "credential")
        self.commit()
        self.billcraft.credentials.clear()
        _, sent = self.upload(self.content())
        self.assertEqual(sent["status"], "Failed")
        found = self.state()
        self.assertEqual((found["connection"]["problem"], found["inbox"]), ("credential", self.billcraft.address + "/#/inbox"))
        self.assertNotIn("bc_test", json.dumps(found))

    def test_the_menu_offers_the_page_once(self):
        if frappe.db.exists("DocType", "Dock"):
            self.skipTest("BillCraft is an app with its own menu.")
        entry = {"link_to": install.PAGE}
        install.remove_from_menu()
        for _ in range(2):
            install.add_to_workspace()
            self.assertEqual(frappe.db.count("Workspace Link", entry), 1)
        shown = frappe.get_all("Workspace Link", {"parent": "Payables"}, pluck="link_to", order_by="idx")
        self.assertEqual(shown[shown.index("Purchase Invoice") + 1], install.PAGE)
        count = self.links_in_cards()
        install.remove_from_menu()
        self.assertEqual(frappe.db.count("Workspace Link", entry), 0)
        self.assertEqual(count - self.links_in_cards(), 1)
        install.add_to_workspace()
        self.commit()

    def links_in_cards(self):
        cards = {"parent": "Payables", "type": "Card Break"}
        return sum(count or 0 for count in frappe.get_all("Workspace Link", cards, pluck="link_count"))

    def test_a_person_can_open_the_page(self):
        with RoutingTests.as_person(self):
            shown = frappe.get_doc("Page", install.PAGE)
            self.assertTrue(shown.is_permitted())
            shown.load_assets()
        self.assertIn("window.billcraftPage = ", shown.script)
        self.assertNotIn("{% include", shown.script)

    def menu(self):
        """What ERPNext 16 offers the current user: whether there is a tile, and the entries of BillCraft's menu."""
        from frappe.boot import get_app_data, get_module_sidebars

        for name in ("request_cache", "role_permissions"):
            getattr(frappe.local, name, {}).clear()
        tile = next(app for app in get_app_data() if app["app_name"] == "billcraft_connector")["on_apps_screen"]
        items = (get_module_sidebars().get("BillCraft") or {}).get("items", [])
        # The browser leaves out a section without entries.
        return tile, [item["label"] for item in items if item.get("link_to")]

    def test_billcraft_is_an_app_of_its_own(self):
        if not frappe.db.exists("DocType", "Dock"):
            self.skipTest("ERPNext 15 has no menu for an app.")
        everything = ["Overview", "Uploads", "BillCraft Routing"]
        self.assertEqual(self.menu(), (True, everything))
        # An upgrade keeps the menu.
        install.prepare()
        self.assertEqual(self.menu(), (True, everything))
        with RoutingTests.as_person(self):
            self.assertEqual(self.menu(), (True, ["Overview", "Uploads"]))
        # An administrator can keep the page to other roles.
        limit = frappe.get_doc({"doctype": "Custom Role", "page": install.PAGE, "roles": [{"role": "Auditor"}]}).insert()
        try:
            frappe.clear_cache()
            with RoutingTests.as_person(self):
                self.assertEqual(self.menu(), (False, ["Uploads"]))
        finally:
            limit.delete()
            frappe.clear_cache()
        try:
            frappe.set_user("Guest")
            self.assertFalse(page.is_offered())
        finally:
            frappe.set_user("Administrator")

    def test_the_upgrade_removes_the_link_from_the_accounts_menu(self):
        if not frappe.db.exists("DocType", "Dock"):
            self.skipTest("ERPNext 15 keeps the link.")
        from frappe.desk.doctype.custom_sidebar.custom_sidebar import get_site_sidebar_layer, save_site_sidebar

        from billcraft_connector.patches import leave_accounts_menu

        def shown():
            return [item.get("link_to") for item in get_site_sidebar_layer(module="Accounts")]

        before, items = shown(), get_site_sidebar_layer(module="Accounts")
        place = before.index("Purchase Invoice") + 1
        items.insert(place, {"type": "Link", "link_type": "Page", "link_to": install.PAGE, "label": "BillCraft", "added": 1})
        save_site_sidebar(module="Accounts", items=items)
        self.assertEqual(shown(), [*before[:place], install.PAGE, *before[place:]])
        leave_accounts_menu.execute()
        self.assertEqual(shown(), before)
        self.assertIn("Overview", self.menu()[1])
        self.commit()

    def test_times_are_utc(self):
        with patch.object(page, "get_system_timezone", return_value="Europe/Vienna"):
            self.assertEqual(page.moment("2026-12-31 11:00:00"), "2026-12-31T10:00:00Z")
        self.assertIsNone(overview.moment(0))


if __name__ == "__main__":
    SETTINGS.update(json.loads(sys.argv.pop(1)))
    admin.connect()
    names = sys.argv[1:] or ["PageTests"]
    # The imported classes have their own scripts.
    suite = unittest.defaultTestLoader.loadTestsFromNames(names, sys.modules["__main__"])
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
