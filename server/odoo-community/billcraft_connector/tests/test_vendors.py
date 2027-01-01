"""The vendor sync: suppliers for BillCraft, and the suppliers on the BillCraft page."""
from unittest.mock import patch

from odoo.tests import HttpCase, tagged
from odoo.tools import mute_logger

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from .. import vendors
from ..controllers import main
# Not the classes themselves, because Odoo would run their tests again.
from . import test_connector, test_links, test_live, test_page

KINDS = [vendors.FIND, *vendors.ACTIONS]
IBAN, OTHER_IBAN = "AT611904300234573201", "DE89370400440532013000"
ADDRESS = {"street": "Hauptstraße 1", "street2": "", "postal_code": "4020", "city": "Linz", "region": "", "country": "AT"}


@tagged("post_install", "-at_install")
class TestVendors(AccountTestInvoicingCommon, HttpCase):
    for _name in ("_user", "_key", "new"):
        locals()[_name] = test_live.TestLive.__dict__[_name]
    poll, connection = test_live.TestLive.poll, test_live.TestLive.__dict__["connection"]
    request = test_connector.TestConnector.call
    post, page = test_page.TestPage.post, test_page.TestPage.call
    call, answer = test_links.TestLinks.call, test_links.TestLinks.answer
    del _name

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.count = 0
        cls.company = cls.env.company
        cls.other_company = cls.setup_other_company()["company"]
        cls.service = cls._user("billcraft", "billcraft_connector.group_vendor_sync")
        cls.key = cls._key(cls.service)
        cls.person = cls._user("person", "base.group_user", "account.group_account_invoice", "base.group_partner_manager")

    def setUp(self):
        super().setUp()
        self.startPatcher(patch.object(self.env.cr, "rollback", self.env.cr.flush))
        self.position = self.poll(None, accepts=KINDS)["position"]

    # Helpers

    def supplier(self, **values):
        partner = self.env["res.partner"].create({"name": self.new("Vendor"), "is_company": True, "supplier_rank": 1, **values})
        self.commit()
        return partner

    def account(self, supplier, iban=IBAN, **values):
        return self.env["res.partner.bank"].create({"partner_id": supplier.id, "account_number": iban, **values})

    def commit(self):
        """What Odoo does at the end of a request."""
        self.env.flush_all()
        self.env.cr.precommit.run()

    def lookup(self, *ids):
        self.commit()
        found = self.post("read_vendors", {"company": str(self.company.id), "ids": [str(id) for id in ids]})
        return {row["requested"]: row["vendor"] for row in found["vendors"]}

    def read(self, supplier):
        return self.lookup(supplier.id)[str(supplier.id)]

    def update(self, supplier, revision=None, status=200, key=None, **values):
        """What BillCraft sends. Returns the supplier or the error."""
        revision = revision or self.read(supplier)["revision"]
        self.env.cr.flush()
        self.authenticate(None, None)
        reply = self.request("POST", "update_vendor", key=key, status=status, json={
            "company": str(self.company.id), "expected": {"id": str(supplier.id), "revision": revision}, "values": values})
        return reply["vendor"] if status == 200 else reply["error"]

    def changed(self):
        self.commit()
        found = self.poll(self.position, accepts=KINDS)
        self.position = found["position"]
        return {int(id) for id in found.get("vendors", [])}

    def requests(self):
        self.commit()
        found = self.poll(self.position, accepts=KINDS)
        self.position = found["position"]
        return found["requests"]

    def state(self, **options):
        found = self.call("suppliers", **options)
        self.assertIsInstance(found, dict, found)
        return found

    def entry(self, supplier, *details, condition="decide", **changes):
        """A linked vendor in BillCraft's list. A detail is the field, the step, and both values."""
        return {
            "vendor": f"v-{supplier.id}", "name": supplier.name, "record": str(supplier.id), "label": supplier.name, "condition": condition,
            "problem": None, "version": "v1", "url": None, "changed_at": 1798711200, "changed_by": "Ada", "read_at": 1798711260,
            "details": [
                {"field": field, "step": step, "billcraft": billcraft, "erp": erp, "by_hand": field == "bank", "name_taken": False,
                 **({"address": ADDRESS} if field == "postal_address" else {})}
                for field, step, billcraft, erp in details], **changes}

    def loose(self, name, *matches, **changes):
        return {"id": f"v-{name}", "name": name, "version": "v1", "url": None, "details": [["name", name]], "matches": [
            {"id": str(partner.id), "name": partner.name, "reason": "vat_id"} for partner in matches], **changes}

    def share(self, waiting=(), billcraft=(), suggested=(), linked=(), **changes):
        """BillCraft answers the request for its list."""
        self.assertEqual(self.call("suppliers/search", waiting=0, billcraft=0), {})
        [request] = self.requests()
        self.answer(request, data={
            "version": 1, "made_at": "2026-12-31T10:00:00Z", "url": "https://billcraft.example.com/vendors", "waiting": list(waiting),
            "waiting_count": len(waiting), "billcraft": list(billcraft), "billcraft_count": len(billcraft), "suggested": list(suggested),
            "linked": [str(id) for id in linked], **changes})
        return request

    def choose(self, entry):
        detail = entry["details"][0]
        return {"vendor": entry["vendor"], "field": detail["field"], "billcraft": detail["billcraft"], "erp": detail["erp"]}

    # Reading

    def test_a_supplier_has_its_address_and_first_bank_account(self):
        state = self.env.ref("base.state_us_5")
        supplier = self.supplier(vat="ATU12345675", website="https://example.com", email="ada@example.com", street="Old street 1", street2="Floor 2",
                                 zip="1010", city="Wien", state_id=state.id, country_id=state.country_id.id)
        # People and other addresses of the supplier do not count.
        self.env["res.partner"].create({"parent_id": supplier.id, "type": "invoice", "name": "Other", "city": "Graz", "email": "other@example.com"})
        self.account(supplier, OTHER_IBAN, sequence=1, company_id=self.other_company.id)
        self.account(supplier, OTHER_IBAN.replace("DE89", "DE88"), sequence=20)
        account = self.account(supplier, "AT61 1904 3002 3457 3201", bank_bic="BKAUATWW", sequence=2)
        found = self.read(supplier)
        self.assertEqual(found["values"], {
            "name": supplier.name, "vat_id": supplier.vat, "email": "ada@example.com", "website": "https://example.com", "iban": IBAN, "bic": "BKAUATWW",
            "address": {"street": "Old street 1", "street2": "Floor 2", "postal_code": "1010", "city": "Wien", "region": state.name, "country": "US"}})
        self.assertTrue(found["active"] and found["changed_at"].endswith("Z") and found["changed_by"])
        revision = found["revision"]
        account.bank_bic = "GIBAATWW"
        self.assertNotEqual(self.read(supplier)["revision"], revision)
        supplier.active = False
        self.assertFalse(self.read(supplier)["active"])

    def test_merged_and_deleted_suppliers(self):
        one, two, three, gone = (self.supplier() for _ in range(4))
        contact = self.env["res.partner"].create({"name": "Ada", "parent_id": three.id})
        self.changed()
        ids = one.id, two.id, gone.id, contact.id, 999999999
        wizard = self.env["base.partner.merge.automatic.wizard"]
        wizard._merge([one.id, two.id], two)
        wizard._merge([two.id, three.id], three)
        gone.unlink()
        self.commit()
        found = self.lookup(*ids)
        self.assertEqual([row and int(row["id"]) for row in found.values()], [three.id, three.id, None, three.id, None])
        self.assertLessEqual({*ids[:3], three.id}, self.changed())
        self.env["res.partner"].browse(three.id).unlink()
        self.assertEqual(self.lookup(ids[0]), {str(ids[0]): None})

    def test_all_suppliers_are_listed_in_pages(self):
        supplier, prospect = self.supplier(), self.supplier(supplier_rank=0)
        others = [self.supplier(active=False), self.supplier(company_id=self.other_company.id), self.supplier(supplier_rank=0, customer_rank=1),
                  self.company.partner_id, self.person.partner_id]
        found, cursor = [], None
        with patch.object(main, "VENDOR_PAGE", 7):
            while True:
                page = self.request("GET", "list_vendors", params={"company": str(self.company.id), **({"cursor": cursor} if cursor else {})})
                found += [int(row["id"]) for row in page["items"]]
                if not (cursor := page["next_cursor"]):
                    break
        self.assertEqual((len(found), found), (len(set(found)), sorted(found)))
        self.assertLessEqual({supplier.id, prospect.id}, set(found))
        self.assertFalse({partner.id for partner in others} & set(found))

    # Changes from BillCraft

    def test_billcraft_changes_a_supplier_without_an_echo(self):
        supplier = self.supplier(phone="123")
        person = self.env["res.partner"].create({"name": "Ada", "parent_id": supplier.id, "email": "ada@example.com"})
        self.changed()
        found = self.update(supplier, name="New name", website="example.org", email="office@example.org", address=ADDRESS)
        self.assertEqual(found, self.read(supplier))
        self.assertEqual((found["values"]["name"], found["values"]["email"], found["values"]["address"], found["changed_by"]),
                         ("New name", "office@example.org", ADDRESS, None))
        self.assertEqual((supplier.phone, person.email), ("123", "ada@example.com"))
        self.assertEqual(self.changed(), set())
        # Odoo keeps what BillCraft does not know.
        found = self.update(supplier, address={**ADDRESS, "city": "Steyr", "country": ""})
        self.assertEqual((found["values"]["address"]["city"], found["values"]["address"]["country"]), ("Steyr", "AT"))
        # A repeated request says that it is outdated.
        self.update(supplier, "outdated", 409, name="Other")
        found = self.update(supplier, email="", address=dict.fromkeys(ADDRESS, ""))
        self.assertEqual((found["values"]["email"], found["values"]["address"]), ("", dict.fromkeys(ADDRESS, "")))

    def test_billcraft_can_only_change_the_synced_details(self):
        supplier = self.supplier()
        with mute_logger("odoo.http"):
            for values in ({"iban": IBAN}, {"name": "A", "bic": "BKAUATWW"}, {"tax_id": "1"}, {"active": False}, {"address": {"city": "Linz"}}, {}, {"name": 1},
                           {"name": ""}, {"website": "a.example", "address": {**ADDRESS, "country": "XX"}},
                           {"website": "a.example", "address": {**ADDRESS, "region": "Nowhere"}}):
                self.update(supplier, status=400, **values)
        self.assertEqual(self.read(supplier)["values"]["website"], "")

    def test_an_update_needs_the_sync_and_the_right(self):
        supplier = self.supplier()
        self.poll(self.position, accepts=["upload"])
        self.update(supplier, status=403, name="A")
        self.poll(self.position, accepts=KINDS)
        # Contacts of users stay out of reach.
        self.update(self.person.partner_id, status=403, name="A")
        self.update(supplier, status=403, name="A", key=self._key(self.person))
        self.service.group_ids = self.env.ref("billcraft_connector.group_connector")
        self.update(supplier, status=403, name="A")
        self.assertEqual(self.read(supplier)["values"]["name"], supplier.name)

    # Changes in Odoo

    def test_every_change_is_reported_once_billcraft_follows(self):
        supplier, other = self.supplier(), self.supplier()
        self.changed()
        supplier.city = "Graz"
        self.assertEqual(self.changed(), {supplier.id})
        supplier.comment = "Nothing for BillCraft"
        self.assertEqual(self.changed(), set())
        account = self.account(supplier)
        self.assertEqual(self.changed(), {supplier.id})
        account.partner_id = other
        self.assertEqual(self.changed(), {supplier.id, other.id})
        account.sudo().unlink()
        self.assertEqual(self.changed(), {other.id})
        # The company that can no longer use it hears about that.
        other.company_id = self.other_company
        self.assertEqual(self.changed(), {other.id})
        # Suppliers of another company are not reported.
        self.supplier(company_id=self.other_company.id).city = "Graz"
        self.assertEqual(self.changed(), set())
        # While the sync is off, nothing is stored or sent.
        supplier.city = "Wien"
        self.commit()
        self.assertNotIn("vendors", self.poll(self.position, accepts=["upload"]))
        supplier.city = "Linz"
        self.commit()
        self.assertFalse(self.env["billcraft.change"].sudo().search([]))

    def test_a_failure_does_not_keep_anybody_from_saving(self):
        supplier = self.supplier()
        with patch.object(type(self.env["billcraft.change"]), "_billcraft_note_vendors", side_effect=ValueError), \
                mute_logger("odoo.addons.billcraft_connector.models.res_partner"):
            supplier.city = "Graz"
        self.assertEqual(supplier.city, "Graz")

    # The page

    def test_differences_are_listed_and_a_value_of_billcraft_is_saved(self):
        supplier = self.supplier(street="Old street 1", zip="1010", city="Wien", country_id=self.env.ref("base.at").id, website="http://a.example")
        self.changed()
        text = "Old street 1, 1010 Wien, AT"
        request = self.share([self.entry(
            supplier, ("postal_address", "conflict", "Hauptstraße 1, 4020 Linz, AT", text), ("website", "to_erp", "http://b.example", "http://a.example"))])
        self.assertEqual(request["input"], {"skip_waiting": 0, "skip_billcraft": 0})
        found = self.state()
        self.assertEqual((found["state"], found["count"], found["bank"], found["create"], found["waiting"]), ("on", 1, True, True, False))
        [entry] = found["entries"]
        self.assertEqual((entry["supplier"]["record"], entry["changed_by"], entry["asked"]), (str(supplier.id), "Ada", False))
        self.assertEqual([(row["changed"], row["savable"], row["erp"]) for row in entry["details"]], [(False, True, text), (False, True, "http://a.example")])
        self.assertEqual(self.call("suppliers/save", **self.choose(entry)), {"changed": False})
        self.assertEqual(self.read(supplier)["values"]["address"], ADDRESS)
        # BillCraft hears about it, and sends a new list.
        found = self.poll(self.position, accepts=KINDS)
        self.position = found["position"]
        self.assertEqual((found["vendors"], [row["kind"] for row in found["requests"]]), ([str(supplier.id)], [vendors.FIND]))
        [entry] = self.state()["entries"]
        self.assertEqual((entry["details"][0]["changed"], entry["details"][0]["erp"]), (True, "Hauptstraße 1, 4020 Linz, AT"))
        self.assertEqual(self.call("suppliers/save", **self.choose(entry)), {"changed": True})

    def test_nothing_is_saved_over_a_later_change(self):
        supplier = self.supplier(website="http://old.example")
        self.share([self.entry(supplier, ("website", "conflict", "http://new.example", "http://old.example"))])
        [entry] = self.state()["entries"]
        supplier.website = "http://later.example"
        for method in ("save", "keep"):
            self.assertEqual(self.call(f"suppliers/{method}", **self.choose(entry)), {"changed": True})
        self.assertEqual(supplier.website, "http://later.example")

    def test_a_new_bank_account_needs_a_person_with_the_right(self):
        supplier = self.supplier()
        first = self.account(supplier, OTHER_IBAN)
        self.share([self.entry(supplier, ("bank", "to_erp", f"{IBAN} BKAUATWWXXX", OTHER_IBAN), condition="waiting")])
        [entry] = self.state()["entries"]
        with patch.object(type(self.env["billcraft.vendor.request"]), "_billcraft_may_change_accounts", return_value=False):
            self.assertFalse(self.state()["bank"])
            self.assertIn("bank accounts", self.call("suppliers/save", **self.choose(entry)))
        self.assertEqual(self.read(supplier)["values"]["iban"], OTHER_IBAN)
        # BillCraft can have withdrawn the account of an older list.
        with patch.object(vendors, "BANK_FRESH", 0):
            self.assertIn("compare the supplier again", self.call("suppliers/save", **self.choose(entry)))
        self.assertEqual(self.call("suppliers/save", **self.choose(entry)), {"changed": False})
        found = self.read(supplier)["values"]
        self.assertEqual((found["iban"], found["bic"]), (IBAN, "BKAUATWWXXX"))
        # Odoo itself decides who can trust an account. The previous one stays, and going back uses it again.
        self.assertFalse(supplier.bank_ids.filtered(lambda bank: bank != first).allow_out_payment)
        self.assertTrue(first.active)
        self.share([self.entry(supplier, ("bank", "to_erp", OTHER_IBAN, f"{IBAN} BKAUATWWXXX"), condition="waiting")])
        [entry] = self.state()["entries"]
        self.assertEqual(self.call("suppliers/save", **self.choose(entry)), {"changed": False})
        self.assertEqual((self.read(supplier)["values"]["iban"], len(supplier.bank_ids)), (OTHER_IBAN, 2))
        # Nobody brings an archived account back by accident.
        (supplier.bank_ids - first).active = False
        self.share([self.entry(supplier, ("bank", "to_erp", f"{IBAN} BKAUATWWXXX", OTHER_IBAN), condition="waiting")])
        [entry] = self.state()["entries"]
        self.assertIn("archived", self.call("suppliers/save", **self.choose(entry)))

    def test_other_accounts_are_added_beside_the_first_one(self):
        supplier = self.supplier()
        first = self.account(supplier)
        # BillCraft cannot use an account without an IBAN, even if it is the first one.
        self.account(supplier, "12345").sequence = first.sequence - 1
        found = self.read(supplier)
        self.assertEqual((found["values"]["iban"], found["other_accounts"]), (IBAN, []))
        third = "GB82WEST12345698765432"
        text = f"{OTHER_IBAN} COBADEFF, {third}"
        self.share([self.entry(supplier, ("other_banks", "to_erp", text, ""), condition="waiting")])
        [entry] = self.state()["entries"]
        self.assertTrue(entry["details"][0]["savable"])
        with patch.object(type(self.env["billcraft.vendor.request"]), "_billcraft_may_change_accounts", return_value=False):
            self.assertIn("bank accounts", self.call("suppliers/save", **self.choose(entry)))
        self.assertEqual(self.call("suppliers/save", **self.choose(entry)), {"changed": False})
        found = self.read(supplier)
        self.assertEqual(found["other_accounts"], [{"iban": OTHER_IBAN, "bic": "COBADEFF"}, {"iban": third, "bic": ""}])
        self.assertEqual((found["values"]["iban"], supplier._billcraft_accounts()[:1]), (IBAN, first))
        # Only a person removes an account.
        self.share([self.entry(supplier, ("other_banks", "to_erp", "", text), condition="waiting")])
        [entry] = self.state()["entries"]
        self.assertFalse(entry["details"][0]["savable"])
        supplier.bank_ids.filtered(lambda bank: bank.sanitized_account_number == third).active = False
        self.assertEqual([row["iban"] for row in self.read(supplier)["other_accounts"]], [OTHER_IBAN])

    def test_starting_and_keeping_ask_billcraft(self):
        one, two, three = self.supplier(), self.supplier(), self.supplier(website="http://erp.example")
        self.share([self.entry(one, condition="start"), self.entry(two, condition="start"),
                    self.entry(three, ("website", "conflict", "http://billcraft.example", "http://erp.example"))])
        entries = self.state()["entries"]
        chosen = [{"vendor": row["vendor"], "version": row["version"]} for row in entries[:2]]
        self.assertEqual(self.call("suppliers/start", chosen=[{**chosen[0], "version": "old"}]), {"changed": True})
        self.assertEqual(self.call("suppliers/start", chosen=chosen), {"changed": False})
        self.assertIn("still working", self.call("suppliers/start", chosen=chosen[:1]))
        self.assertEqual(self.call("suppliers/keep", **self.choose(entries[2])), {"changed": False})
        found = self.state()
        self.assertEqual([row["asked"] for row in found["entries"]], [True, True, True])
        first, second = self.requests()
        self.assertEqual((first["kind"], first["input"]), (vendors.START, {"vendors": chosen}))
        self.assertEqual((second["kind"], second["input"]), (vendors.KEEP, {
            "vendor": entries[2]["vendor"], "field": "website", "billcraft": "http://billcraft.example", "erp": "http://erp.example"}))
        self.answer(first)
        self.answer(second, "refused", "changed")
        self.assertEqual({row["kind"]: (row["state"], row["reason"]) for row in self.state()["requests"]},
                         {vendors.START: ("done", None), vendors.KEEP: ("failed", "changed")})
        self.assertEqual([row["kind"] for row in self.requests()], [vendors.FIND])

    def test_vendors_without_a_supplier_are_linked_or_created(self):
        similar, name = self.supplier(), self.new("Water")
        details = [["name", name], ["tax_id", "12"], ["contact_email", "w@example.com"], ["postal_address", "text"], ["bank", f"{IBAN} BKAUATWW"]]
        self.share(billcraft=[self.loose("Similar", similar), self.loose(name, details=details, address=ADDRESS)])
        one, two = self.state()["vendors"]
        self.assertEqual([(row["record"], row["reason"]) for row in one["matches"]], [(str(similar.id), "vat_id")])
        link = {"vendor": one["id"], "version": one["version"], "record": str(similar.id)}
        self.assertEqual(self.call("suppliers/link", **{**link, "version": "old"}), {"changed": True})
        self.assertEqual(self.call("suppliers/link", **link), {"changed": False})
        chosen = {"vendor": two["id"], "version": two["version"]}
        found = self.call("suppliers/create_supplier", **chosen)
        self.assertEqual((found["changed"], found["left"]), (False, ["tax_id", "bank"]))
        created = self.env["res.partner"].browse(int(found["record"]))
        self.assertEqual(created.supplier_rank, 1)
        self.assertEqual(self.read(created)["values"], {
            "name": name, "vat_id": "", "website": "", "email": "w@example.com", "address": ADDRESS, "iban": "", "bic": ""})
        self.assertIn("still working", self.call("suppliers/create_supplier", **chosen))
        requests = {row["input"]["vendor"]: row for row in self.requests()}
        self.assertEqual({id: row["input"] for id, row in requests.items()}, {one["id"]: link, two["id"]: {**chosen, "record": str(created.id)}})
        # Until the next list, nobody links or creates it again. After a failure, the page offers what was created.
        self.answer(requests[one["id"]])
        self.answer(requests[two["id"]], "refused", "changed")
        [left] = self.state()["vendors"]
        self.assertEqual((left["id"], [(row["record"], row["reason"]) for row in left["matches"]]), (two["id"], [(str(created.id), "tried")]))
        self.assertEqual(self.call("suppliers/link", **link), {"changed": True})

    def test_a_contact_with_the_same_vat_id_is_not_created_again(self):
        customer = self.supplier(supplier_rank=0, customer_rank=1, vat="ATU12345675")
        self.share(billcraft=[self.loose("Same", details=[["name", "Same"], ["vat_id", customer.vat]])])
        [found] = self.state()["vendors"]
        self.assertIn(customer.name, self.call("suppliers/create_supplier", vendor=found["id"], version=found["version"]))
        self.assertFalse(self.env["billcraft.vendor.request"].sudo().search([]))

    def test_suppliers_without_a_vendor_are_created_in_billcraft(self):
        plain, similar, linked = self.supplier(), self.supplier(), self.supplier()
        newest = self.supplier()
        suggested = [{"id": str(similar.id), "matches": [{"id": "v-1", "name": "Alike", "reason": "vat_id"}]}]
        self.share(suggested=suggested, linked=[linked.id])
        rows = self.state()["without"]["suppliers"]
        self.assertEqual((rows[0]["name"], rows[0]["matches"][0]["name"], rows[1]["name"], rows[1]["matches"]), (similar.name, "Alike", newest.name, []))
        self.assertNotIn(linked.name, [row["name"] for row in rows])
        [found] = [row for row in rows if row["name"] == plain.name]
        chosen = {"record": found["id"], "version": found["version"]}
        self.assertEqual(self.call("suppliers/create_vendor", **{**chosen, "version": "old"}), {"changed": True})
        self.assertEqual(self.call("suppliers/create_vendor", **chosen), {"changed": False})
        [request] = self.requests()
        self.assertEqual((request["kind"], request["input"]), (vendors.CREATE, chosen))
        self.answer(request)
        self.assertNotIn(plain.name, [row["name"] for row in self.state()["without"]["suppliers"]])

    def test_people_need_the_rights(self):
        supplier = self.supplier(website="http://a.example")
        self.share([self.entry(supplier, ("website", "conflict", "http://b.example", "http://a.example"))])
        [entry] = self.state()["entries"]
        self._user("reader", "base.group_user", "account.group_account_invoice")
        reader = self.env["res.users"].search([("login", "=", "reader")])
        reader.group_ids -= self.env.ref("base.group_partner_manager")
        if not reader.has_group("base.group_partner_manager"):
            self.assertEqual(self.state(login="reader"), {"state": "limited"})
            for method in ("save", "keep"):
                self.assertIn("right to change", self.call(f"suppliers/{method}", login="reader", **self.choose(entry)))
        self._user("stranger", "base.group_user")
        self.assertIsInstance(self.call("suppliers", login="stranger"), str)
        self.assertIsInstance(self.call("suppliers", company=self.other_company), str)
        self.assertEqual(supplier.website, "http://a.example")

    def test_the_section_follows_billcrafts_setting(self):
        self.share()
        self.poll(self.position, accepts=["upload"])
        self.assertEqual(self.state(), {"state": "off"})
        self.assertFalse(self.connection.vendors)
        self.assertIn("sync is off", self.call("suppliers/search", waiting=0, billcraft=0))
        self.poll(self.position, accepts=KINDS)
        self.share(version=2)
        self.assertEqual((self.state()["problem"], self.state()["checked"]), ("unsupported", None))
        self.connection.unlink()
        self.assertEqual(self.state(), {"state": "hidden"})
