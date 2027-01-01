"""The vendor sync: suppliers for BillCraft, and the suppliers on the BillCraft page. test.py runs this in the container of start.py."""

import json
import random
import string
import sys
import unittest
import unittest.mock
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import admin
import frappe
from frappe.permissions import add_user_permission
from test_links import LinkTests
from test_live import LiveTests
from test_native import SETTINGS, NativeTests, new, send
from test_page import PageTests
from test_routing import API, PERSON, RoutingTests

from billcraft_connector import bank_matching, live, supplier_sync, suppliers, vendors

KINDS = [vendors.FIND, *vendors.ACTIONS]
IBAN, OTHER_IBAN = "AT611904300234573201", "DE89370400440532013000"
ADDRESS = {"street": "Hauptstraße 1", "street2": "", "postal_code": "4020", "city": "Linz", "region": "", "country": "AT"}


class VendorTests(unittest.TestCase):
    commit, user = NativeTests.commit, PageTests.user
    poll, elsewhere, setUpClass = LiveTests.poll, LiveTests.elsewhere, classmethod(RoutingTests.setUpClass.__func__)
    answer = LinkTests.answer

    def setUp(self):
        RoutingTests.setUp(self)
        frappe.get_doc("User", PERSON).add_roles("Purchase Master Manager")
        self.commit()
        self.reset()
        self.position = self.poll(None, accepts=KINDS)["position"]

    def reset(self):
        RoutingTests.reset(self)
        frappe.db.delete(supplier_sync.REQUEST)
        self.commit()

    # Helpers

    def stored(self, **values):
        doc = admin.supplier(new("Vendor"), **values)
        self.commit()
        return doc

    def party(self, doctype, supplier, **values):
        doc = admin.insert(doctype, links=[{"link_doctype": "Supplier", "link_name": supplier.name}], **values)
        self.commit()
        return doc

    def address(self, supplier, **values):
        return self.party("Address", supplier, **{"address_type": "Billing", "address_title": supplier.name, "address_line1": "Old street 1",
                                                  "city": "Wien", "pincode": "1010", "country": "Austria", **values})  # fmt: skip

    def account(self, supplier, iban=IBAN, **values):
        bank = admin.insert("Bank", bank_name=new("Bank"), swift_number=values.pop("bic", None))
        doc = admin.insert("Bank Account", account_name=supplier.name, bank=bank.name, iban=iban, party_type="Supplier", party=supplier.name, **values)
        self.commit()
        return doc

    def lookup(self, *ids):
        status, reply = send("read_vendors", body={"company": SETTINGS["company"], "ids": list(ids)})
        self.assertEqual(status, 200, reply)
        frappe.db.rollback()
        return {row["requested"]: row["vendor"] for row in reply["vendors"]}

    def read(self, supplier):
        return self.lookup(supplier.billcraft_id)[supplier.billcraft_id]

    def update(self, supplier, revision=None, **values):
        """What BillCraft sends. Returns the status and the supplier or the error."""
        revision = revision or self.read(supplier)["revision"]
        body = {"company": SETTINGS["company"], "expected": {"id": supplier.billcraft_id, "revision": revision}, "values": values}
        status, reply = send("update_vendor", body=body)
        frappe.db.rollback()
        return status, reply["vendor"] if status == 200 else reply

    def changed(self):
        found = self.poll(self.position, accepts=KINDS)
        self.position = found["position"]
        return found.get("vendors", [])

    def requests(self):
        found = self.poll(self.position, accepts=KINDS)
        self.position = found["position"]
        return found["requests"]

    def call(self, method, data=None, authorization=None, company=None):
        """The status, and the result or the messages."""
        self.commit()
        url, values = f"{API}method/billcraft_connector.supplier_sync.{method}", {"company": company or SETTINGS["company"], **(data or {})}
        body = None if data is None else json.dumps(values).encode()
        url = f"{url}?{urlencode(values)}" if data is None else url
        headers = {"Authorization": authorization or self.person, "Content-Type": "application/json"}
        try:
            with urlopen(Request(url, body, headers), timeout=100) as reply:
                return reply.status, json.loads(reply.read()).get("message")
        except HTTPError as error:
            with error:
                return error.code, str(json.loads(error.read()).get("_server_messages"))
        finally:
            frappe.db.rollback()

    def state(self, **options):
        status, found = self.call("state", **options)
        self.assertEqual(status, 200, found)
        return found

    def entry(self, supplier, *details, condition="decide", **changes):
        """A linked vendor in BillCraft's list. A detail is the field, the step, and both values."""
        return {
            "vendor": f"v-{supplier.name}", "name": supplier.name, "record": supplier.billcraft_id, "label": supplier.name, "condition": condition,
            "problem": None, "version": "v1", "url": None, "changed_at": 1798711200, "changed_by": "Ada", "read_at": 1798711260,
            "details": [
                {"field": field, "step": step, "billcraft": billcraft, "erp": erp, "by_hand": field == "bank", "name_taken": False,
                 **({"address": ADDRESS} if field == "postal_address" else {})}
                for field, step, billcraft, erp in details
            ], **changes,
        }  # fmt: skip

    def loose(self, name, *matches, **changes):
        return {"id": f"v-{name}", "name": name, "version": "v1", "url": None, "details": [["name", name]], "matches": [
            {"id": supplier.billcraft_id, "name": supplier.name, "reason": "vat_id"} for supplier in matches], **changes}  # fmt: skip

    def share(self, waiting=(), billcraft=(), suggested=(), linked=(), **changes):
        """BillCraft answers the request for its list."""
        self.assertEqual(self.call("search", {})[0], 200)
        [request] = self.requests()
        data = {"version": 1, "made_at": "2026-12-31T10:00:00Z", "url": "https://billcraft.example.com/vendors", "waiting": list(waiting),
                "waiting_count": len(waiting), "billcraft": list(billcraft), "billcraft_count": len(billcraft), "suggested": list(suggested),
                "linked": list(linked), **changes}  # fmt: skip
        self.answer(request, data=data)
        return request

    def choose(self, entry, **changes):
        detail = entry["details"][0]
        return {"vendor": entry["vendor"], "field": detail["field"], "billcraft": detail["billcraft"], "erp": detail["erp"], **changes}

    # Reading

    def test_a_supplier_has_its_primary_records(self):
        supplier = self.stored(tax_id="ATU12345678", website="https://example.com")
        bic = "".join(random.choices(string.ascii_uppercase, k=4)) + "ATWW"
        found = self.read(supplier)
        self.assertEqual((found["active"], found["values"]["address"]["city"], found["values"]["iban"]), (True, "", ""))
        self.address(supplier, address_line1="Other street", is_primary_address=0)
        main = self.address(supplier, address_line2="Floor 2", state="Vienna", is_primary_address=1)
        self.party("Contact", supplier, first_name="Ada", email_ids=[{"email_id": "ada@example.com", "is_primary": 1}])
        self.account(supplier, OTHER_IBAN)
        self.account(supplier, "AT61 1904 3002 3457 3201", bic=bic, is_default=1)
        revision, found = found["revision"], self.read(supplier)
        self.assertNotEqual(found["revision"], revision)
        self.assertEqual(found["values"], {
            "name": supplier.name, "vat_id": "ATU12345678", "email": "ada@example.com", "website": "https://example.com", "iban": IBAN, "bic": bic,
            "address": {"street": "Old street 1", "street2": "Floor 2", "postal_code": "1010", "city": "Wien", "region": "Vienna", "country": "AT"},
        })  # fmt: skip
        self.assertTrue(found["changed_at"].endswith("Z") and found["changed_by"])
        # Every value counts, also those of the other records.
        main.city = "Graz"
        main.save()
        self.commit()
        self.assertNotEqual(self.read(supplier)["revision"], found["revision"])
        supplier.reload().update({"disabled": 1}).save()
        self.commit()
        self.assertFalse(self.read(supplier)["active"])

    def test_renamed_merged_and_deleted_suppliers(self):
        one, two, three, gone = (self.stored() for _ in range(4))
        self.changed()
        frappe.rename_doc("Supplier", one.name, new("Renamed"))
        self.commit()
        self.assertEqual(self.read(one)["id"], one.billcraft_id)
        self.assertEqual(self.changed(), [one.billcraft_id])
        frappe.rename_doc("Supplier", frappe.db.get_value("Supplier", {"billcraft_id": one.billcraft_id}), two.name, merge=True)
        frappe.rename_doc("Supplier", two.name, three.name, merge=True)
        frappe.delete_doc("Supplier", gone.name)
        self.commit()
        found = self.lookup(one.billcraft_id, two.billcraft_id, gone.billcraft_id, "unknown")
        self.assertEqual([row and row["id"] for row in found.values()], [three.billcraft_id, three.billcraft_id, None, None])
        self.assertLessEqual({one.billcraft_id, two.billcraft_id, three.billcraft_id, gone.billcraft_id}, set(self.changed()))
        frappe.delete_doc("Supplier", three.name)
        self.commit()
        self.assertEqual(self.lookup(one.billcraft_id), {one.billcraft_id: None})

    def test_all_suppliers_are_listed_in_pages(self):
        active, disabled = self.stored(), self.stored(disabled=1)
        with unittest.mock.patch.object(suppliers, "PAGE", 7), unittest.mock.patch.object(suppliers.mapped_records, "url", return_value=None):
            found, cursor = [], None
            while True:
                page = suppliers.every(SETTINGS["company"], cursor)
                found += page["items"]
                if not (cursor := page["next_cursor"]):
                    break
        ids = [row["id"] for row in found]
        self.assertEqual((len(ids), ids), (len(set(ids)), sorted(ids)))
        self.assertIn(active.billcraft_id, ids)
        self.assertFalse({disabled.billcraft_id, SETTINGS["other_company_vendor"]} & set(ids))
        status, page = send("list_vendors", {"company": SETTINGS["company"]})
        self.assertEqual((status, page["items"][0]["id"]), (200, ids[0]))

    # Changes from BillCraft

    def test_billcraft_changes_a_supplier_without_an_echo(self):
        supplier = self.stored()
        self.changed()
        status, found = self.update(supplier, name="New name", vat_id="ATU87654321", website="example.org", email="office@example.org", address=ADDRESS)
        self.assertEqual(status, 200, found)
        self.assertEqual(found, self.read(supplier))
        self.assertEqual(found["values"], {"name": "New name", "vat_id": "ATU87654321", "website": "example.org", "email": "office@example.org",
                                           "address": ADDRESS, "iban": "", "bic": ""})  # fmt: skip
        self.assertIsNone(found["changed_by"])
        doc = frappe.get_doc("Supplier", supplier.name)
        self.assertEqual(doc.email_id, "office@example.org")
        self.assertIn("Linz", doc.primary_address)
        self.assertEqual(self.changed(), [])
        # The same records are changed the next time, and nothing exists twice.
        status, found = self.update(supplier, email="new@example.org", address={**ADDRESS, "city": "Steyr", "country": ""})
        self.assertEqual((status, found["values"]["email"], found["values"]["address"]["city"], found["values"]["address"]["country"]),
                         (200, "new@example.org", "Steyr", "AT"))  # fmt: skip
        self.assertEqual([len(suppliers.linked(doctype, supplier.name)) for doctype in ("Address", "Contact")], [1, 1])
        self.assertIn("Steyr", frappe.db.get_value("Supplier", supplier.name, "primary_address"))
        # A repeated request says that it is outdated.
        self.assertEqual(self.update(supplier, "outdated", name="Other")[0], 409)
        self.assertEqual(self.update(supplier, email="")[1]["values"]["email"], "")

    def test_other_details_of_the_records_stay(self):
        supplier = self.stored()
        address = self.address(supplier, state="Vienna", phone="123", is_primary_address=1)
        contact = self.party("Contact", supplier, first_name="Ada", last_name="L", email_ids=[
            {"email_id": "ada@example.com", "is_primary": 1}, {"email_id": "office@example.com"}])  # fmt: skip
        status, found = self.update(supplier, email="office@example.com", address=ADDRESS)
        self.assertEqual((status, found["values"]["address"]["region"]), (200, "Vienna"))
        self.assertEqual(address.reload().phone, "123")
        self.assertEqual({row.email_id: row.is_primary for row in contact.reload().email_ids}, {"ada@example.com": 0, "office@example.com": 1})

    def test_billcraft_can_only_change_the_synced_details(self):
        supplier = self.stored()
        for values in ({"iban": IBAN}, {"name": "A", "bic": "BKAUATWW"}, {"tax_id": "1"}, {"disabled": 1}, {"address": {"city": "Linz"}}, {}, {"name": 1}):
            self.assertEqual(self.update(supplier, **values)[0], 400, values)
        # ERPNext's own rules count, too. A failed update changes nothing.
        for values in ({"name": ""}, {"vat_id": "ATU1", "address": {**ADDRESS, "city": ""}}, {"vat_id": "ATU1", "address": dict.fromkeys(ADDRESS, "")},
                       {"vat_id": "ATU1", "address": {**ADDRESS, "country": "XX"}}, {"vat_id": "ATU1", "email": "not an address"}, {"name": "x" * 141}):  # fmt: skip
            self.assertEqual(self.update(supplier, **values)[0], 400, values)
        self.assertEqual(self.read(supplier)["values"]["vat_id"], "")
        # A change here would also change the other one.
        address = self.address(supplier)
        address.append("links", {"link_doctype": "Supplier", "link_name": self.stored().name})
        address.save()
        self.commit()
        self.assertEqual(self.update(supplier, address=ADDRESS)[0], 400)

    def test_an_update_needs_the_sync_and_the_right(self):
        supplier = self.stored()
        self.poll(self.position, accepts=["upload"])
        self.assertEqual(self.update(supplier, name="A")[0], 403)
        self.poll(self.position, accepts=KINDS)
        body = {"company": SETTINGS["company"], "expected": {"id": supplier.billcraft_id, "revision": self.read(supplier)["revision"]}, "values": {"name": "A"}}
        for authorization in (SETTINGS["readonly_authorization"], self.person):
            self.assertEqual(send("update_vendor", body=body, authorization=authorization)[0], 403)
        frappe.permissions.update_permission_property("Supplier", admin.ROLE, 0, "write", 0)
        self.commit()
        try:
            self.assertEqual(self.update(supplier, name="A")[0], 403)
        finally:
            frappe.permissions.update_permission_property("Supplier", admin.ROLE, 0, "write", 1)
            self.commit()
        self.assertEqual(self.read(supplier)["values"]["name"], supplier.name)

    # Changes in ERPNext

    def test_every_change_is_reported_once_billcraft_follows(self):
        supplier, other = self.stored(), self.stored()
        self.changed()
        address = self.address(supplier)
        self.assertEqual(self.changed(), [supplier.billcraft_id])
        address.append("links", {"link_doctype": "Supplier", "link_name": other.name})
        address.save()
        contact = self.party("Contact", supplier, first_name="Ada")
        self.commit()
        self.assertEqual(self.changed(), [supplier.billcraft_id, other.billcraft_id])
        account = self.account(supplier)
        self.assertEqual(self.changed(), [supplier.billcraft_id])
        account.party = other.name
        account.save()
        self.commit()
        self.assertEqual(self.changed(), [other.billcraft_id, supplier.billcraft_id])
        for doc in (account, contact, address):
            doc.delete()
        self.commit()
        self.assertEqual(self.changed(), [other.billcraft_id, supplier.billcraft_id])
        # While the sync is off, nothing is stored or sent.
        other.reload().save()
        self.commit()
        self.assertNotIn("vendors", self.poll(self.position, accepts=["upload"]))
        other.reload().save()
        self.commit()
        self.assertEqual(frappe.db.count(live.CHANGE), 0)

    def test_changes_wait_while_billcraft_is_away_and_never_become_notifications(self):
        supplier = self.stored()
        self.changed()
        RoutingTests.route(self, notify=1)
        frappe.db.set_value(live.CONNECTION, {"company": SETTINGS["company"]}, "seen", 1)
        supplier.reload().update({"website": "example.net"}).save()
        self.commit()
        from billcraft_connector import changes

        changes.deliver(SETTINGS["company"])
        self.assertEqual(self.billcraft.changes, [])
        self.assertEqual(self.changed(), [supplier.billcraft_id])

    def test_a_failure_does_not_keep_anybody_from_saving(self):
        supplier = self.stored()
        self.changed()
        with unittest.mock.patch.object(suppliers.live, "CONNECTION", "Missing"):
            supplier.reload().save()
        self.commit()
        self.assertEqual(self.changed(), [])

    # The page

    def test_differences_are_listed_and_a_value_of_billcraft_is_saved(self):
        supplier = self.stored(tax_id="ATU11111111")
        self.address(supplier)
        self.changed()
        text = "Old street 1, 1010 Wien, AT"
        request = self.share([self.entry(supplier, ("postal_address", "conflict", "Hauptstraße 1, 4020 Linz, AT", text), ("vat_id", "to_erp", "ATU22222222", "ATU11111111"))])
        self.assertEqual(request["input"], {"skip_waiting": 0, "skip_billcraft": 0})
        found = self.state()
        self.assertEqual((found["state"], found["count"], found["bank"], found["create"], found["waiting"]), ("on", 1, True, True, False))
        [entry] = found["entries"]
        self.assertEqual((entry["supplier"]["record"], entry["changed_by"], entry["asked"]), (supplier.name, "Ada", False))
        self.assertEqual([(row["changed"], row["savable"], row["erp"]) for row in entry["details"]], [(False, True, text), (False, True, "ATU11111111")])
        self.assertEqual(self.call("save", self.choose(entry)), (200, {"changed": False}))
        self.assertEqual(self.read(supplier)["values"]["address"], ADDRESS)
        # BillCraft hears about it, and sends a new list.
        found = self.poll(self.position, accepts=KINDS)
        self.position = found["position"]
        self.assertEqual((found["vendors"], [row["kind"] for row in found["requests"]]), ([supplier.billcraft_id], [vendors.FIND]))
        [entry] = self.state()["entries"]
        self.assertEqual((entry["details"][0]["changed"], entry["details"][0]["erp"]), (True, "Hauptstraße 1, 4020 Linz, AT"))
        self.assertEqual(self.call("save", self.choose(entry)), (200, {"changed": True}))

    def test_nothing_is_saved_over_a_later_change(self):
        supplier = self.stored(website="old.example.com")
        self.share([self.entry(supplier, ("website", "conflict", "new.example.com", "old.example.com"))])
        [entry] = self.state()["entries"]
        supplier.reload().update({"website": "later.example.com"}).save()
        self.commit()
        for method in ("save", "keep"):
            self.assertEqual(self.call(method, self.choose(entry)), (200, {"changed": True}))
        self.assertEqual(self.read(supplier)["values"]["website"], "later.example.com")

    def test_a_new_bank_account_needs_a_person_with_the_right(self):
        supplier = self.stored()
        first = self.account(supplier, OTHER_IBAN, is_default=1)
        bic = "".join(random.choices(string.ascii_uppercase, k=4)) + "ATWW"
        self.share([self.entry(supplier, ("bank", "to_erp", f"{IBAN} {bic}XXX", OTHER_IBAN), condition="waiting")])
        [entry] = self.state()["entries"]
        _, limited = self.user("Purchase Manager", "Purchase User")
        # This person can change suppliers, but no bank accounts.
        self.assertFalse(self.state(authorization=limited)["bank"])
        self.assertIn("bank accounts", self.call("save", self.choose(entry), authorization=limited)[1])
        # Only few people can create a bank in ERPNext.
        self.assertIn(bic, self.call("save", self.choose(entry))[1])
        self.assertEqual(self.read(supplier)["values"]["iban"], OTHER_IBAN)
        # BillCraft can have withdrawn the account of an older list.
        connection = {"company": SETTINGS["company"]}
        found = json.loads(frappe.db.get_value(live.CONNECTION, connection, "vendors"))
        frappe.db.set_value(live.CONNECTION, connection, "vendors", json.dumps({**found, "at": found["at"] - vendors.BANK_FRESH}))
        self.assertIn("compare the supplier again", self.call("save", self.choose(entry))[1])
        frappe.db.set_value(live.CONNECTION, connection, "vendors", json.dumps(found))
        admin.insert("Bank", bank_name=new("Bank"), swift_number=bic)
        self.assertEqual(self.call("save", self.choose(entry)), (200, {"changed": False}))
        found = self.read(supplier)["values"]
        self.assertEqual((found["iban"], found["bic"]), (IBAN, bic))
        # The previous one stays, but is no longer the default. Going back uses it again.
        self.assertEqual((first.reload().is_default, first.disabled), (0, 0))
        self.share([self.entry(supplier, ("bank", "to_erp", OTHER_IBAN, f"{IBAN} {bic}"), condition="waiting")])
        [entry] = self.state()["entries"]
        self.assertEqual(self.call("save", self.choose(entry)), (200, {"changed": False}))
        self.assertEqual(first.reload().is_default, 1)
        self.assertEqual(len(suppliers.accounts(supplier.name)), 2)
        # Nobody switches a disabled account on by accident.
        frappe.db.set_value("Bank Account", {"party": supplier.name, "iban": IBAN}, "disabled", 1)
        self.share([self.entry(supplier, ("bank", "to_erp", IBAN, OTHER_IBAN), condition="waiting")])
        [entry] = self.state()["entries"]
        self.assertIn("disabled", self.call("save", self.choose(entry))[1])
        # Another supplier at the same bank gets the same bank record.
        self.assertEqual(suppliers.bank_of("AT021904300000000000", ""), frappe.get_all("Bank Account", {"iban": ["like", "AT%"]}, pluck="bank", order_by="creation")[0])

    def test_other_accounts_are_added_beside_the_default_one(self):
        supplier = self.stored()
        first = self.account(supplier, is_default=1)
        self.assertEqual(self.read(supplier)["other_accounts"], [])
        third = "GB82WEST12345698765432"
        self.share([self.entry(supplier, ("other_banks", "to_erp", f"{OTHER_IBAN}, {third}", ""), condition="waiting")])
        [entry] = self.state()["entries"]
        self.assertTrue(entry["details"][0]["savable"])
        _, limited = self.user("Purchase Manager", "Purchase User")
        self.assertIn("bank accounts", self.call("save", self.choose(entry), authorization=limited)[1])
        for iban in (OTHER_IBAN, third):
            # A bank that ERPNext finds by the code in the IBAN.
            self.account(self.stored(), iban)
        self.assertEqual(self.call("save", self.choose(entry)), (200, {"changed": False}))
        found = self.read(supplier)
        self.assertEqual(([row["iban"] for row in found["other_accounts"]], found["values"]["iban"]), ([OTHER_IBAN, third], IBAN))
        self.assertEqual(first.reload().is_default, 1)
        # Matching uses all of them.
        self.assertEqual(sorted(bank_matching.supplier_ibans([supplier.name])[supplier.name]), sorted([IBAN, OTHER_IBAN, third]))
        # Only a person removes an account.
        self.share([self.entry(supplier, ("other_banks", "to_erp", OTHER_IBAN, self.text(found)), condition="waiting")])
        [entry] = self.state()["entries"]
        self.assertFalse(entry["details"][0]["savable"])
        frappe.db.set_value("Bank Account", {"party": supplier.name, "iban": third}, "disabled", 1)
        self.commit()
        self.assertEqual([row["iban"] for row in self.read(supplier)["other_accounts"]], [OTHER_IBAN])
        # BillCraft cannot use an account without an IBAN, even if it is the default one.
        self.account(supplier, None, bank_account_no="12345", is_default=1)
        self.assertEqual(self.read(supplier)["values"]["iban"], IBAN)

    @staticmethod
    def text(found):
        return vendors.value("other_banks", {"other_accounts": found["other_accounts"]})

    def test_starting_and_keeping_ask_billcraft(self):
        one, two, three = self.stored(), self.stored(), self.stored(website="erp.example.com")
        self.share([self.entry(one, condition="start"), self.entry(two, condition="start"),
                    self.entry(three, ("website", "conflict", "billcraft.example.com", "erp.example.com"))])  # fmt: skip
        entries = self.state()["entries"]
        chosen = [{"vendor": row["vendor"], "version": row["version"]} for row in entries[:2]]
        self.assertEqual(self.call("start", {"chosen": [{**chosen[0], "version": "old"}]}), (200, {"changed": True}))
        self.assertEqual(self.call("start", {"chosen": chosen}), (200, {"changed": False}))
        self.assertIn("still working", self.call("start", {"chosen": chosen[:1]})[1])
        self.assertEqual(self.call("keep", self.choose(entries[2])), (200, {"changed": False}))
        found = self.state()
        self.assertEqual([row["asked"] for row in found["entries"]], [True, True, True])
        self.assertEqual({row["state"] for row in found["requests"]}, {"waiting"})
        first, second = sorted(self.requests(), key=lambda row: row["kind"], reverse=True)
        self.assertEqual((first["kind"], first["input"]), (vendors.START, {"vendors": chosen}))
        self.assertEqual((second["kind"], second["input"]),
                         (vendors.KEEP, {"vendor": entries[2]["vendor"], "field": "website", "billcraft": "billcraft.example.com", "erp": "erp.example.com"}))  # fmt: skip
        self.answer(first)
        self.answer(second, "refused", "changed")
        self.assertEqual({row["kind"]: (row["state"], row["reason"]) for row in self.state()["requests"]},
                         {vendors.START: ("done", None), vendors.KEEP: ("failed", "changed")})  # fmt: skip
        self.assertEqual([row["kind"] for row in self.requests()], [vendors.FIND])

    def test_vendors_without_a_supplier_are_linked_or_created(self):
        similar, new_name = self.stored(tax_id="ATU33333333"), new("Water")
        details = [["name", new_name], ["vat_id", "ATU44444444"], ["tax_id", "12"], ["contact_email", "w@example.com"], ["postal_address", "text"],
                   ["bank", f"{IBAN} BKAUATWW"]]  # fmt: skip
        self.share(billcraft=[self.loose("Similar", similar), self.loose(new_name, details=details, address=ADDRESS)])
        one, two = self.state()["vendors"]
        self.assertEqual([(row["record"], row["reason"]) for row in one["matches"]], [(similar.name, "vat_id")])
        link = {"vendor": one["id"], "version": one["version"], "record": similar.billcraft_id}
        self.assertEqual(self.call("link", {**link, "version": "old"}), (200, {"changed": True}))
        self.assertEqual(self.call("link", link), (200, {"changed": False}))
        status, found = self.call("create_supplier", {"vendor": two["id"], "version": two["version"]})
        self.assertEqual((status, found["changed"], found["left"]), (200, False, ["tax_id", "bank"]))
        created = frappe.get_doc("Supplier", found["record"])
        self.assertEqual(self.read(created)["values"], {
            "name": new_name, "vat_id": "ATU44444444", "website": "", "email": "w@example.com", "address": ADDRESS, "iban": "", "bic": ""})  # fmt: skip
        self.assertIn("still working", self.call("create_supplier", {"vendor": two["id"], "version": two["version"]})[1])
        requests = {row["input"]["vendor"]: row for row in self.requests()}
        self.assertEqual({id: row["input"] for id, row in requests.items()},
                         {one["id"]: link, two["id"]: {"vendor": two["id"], "version": two["version"], "record": created.billcraft_id}})  # fmt: skip
        # Until the next list, nobody links or creates it again. After a failure, the page offers what was created.
        self.answer(requests[one["id"]])
        self.answer(requests[two["id"]], "refused", "changed")
        [left] = self.state()["vendors"]
        self.assertEqual((left["id"], [(row["record"], row["reason"]) for row in left["matches"]]), (two["id"], [(created.name, "tried")]))
        self.assertEqual(self.call("link", link), (200, {"changed": True}))

    def test_suppliers_without_a_vendor_are_created_in_billcraft(self):
        linked, similar, plain = self.stored(), self.stored(tax_id="ATU55555555"), self.stored()
        suggested = [{"id": similar.billcraft_id, "matches": [{"id": "v-1", "name": "Alike", "reason": "vat_id"}]}]
        self.share(suggested=suggested, linked=[linked.billcraft_id])
        found = self.state()["without"]
        first, second = found["suppliers"][:2]
        self.assertEqual((first["record"], first["matches"][0]["name"], second["record"], second["matches"]), (similar.name, "Alike", plain.name, []))
        self.assertNotIn(linked.name, [row["record"] for row in found["suppliers"]])
        chosen = {"record": second["id"], "version": second["version"]}
        self.assertEqual(self.call("create_vendor", {**chosen, "version": "old"}), (200, {"changed": True}))
        self.assertEqual(self.call("create_vendor", chosen), (200, {"changed": False}))
        [request] = self.requests()
        self.assertEqual((request["kind"], request["input"]), (vendors.CREATE, chosen))
        self.answer(request)
        self.assertNotIn(plain.name, [row["record"] for row in self.state()["without"]["suppliers"]])

    def test_people_need_the_rights(self):
        supplier = self.stored(website="a.example.com")
        self.share([self.entry(supplier, ("website", "conflict", "b.example.com", "a.example.com"))])
        [entry] = self.state()["entries"]
        _, reader = self.user("Accounts User")
        self.assertEqual(self.state(authorization=reader), {"state": "limited"})
        for method in ("save", "keep"):
            self.assertEqual(self.call(method, self.choose(entry), authorization=reader)[0], 403)
        email, limited = self.user("Accounts User", "Purchase Master Manager")
        self.assertEqual(self.state(authorization=limited)["state"], "on")
        add_user_permission("Supplier", supplier.name, email)
        self.assertEqual(self.state(authorization=limited), {"state": "limited"})
        _, stranger = self.user("Stock User")
        self.assertEqual(self.call("state", authorization=stranger)[0], 403)
        self.assertEqual(self.call("state", company=SETTINGS["other_company"])[0], 403)
        self.assertEqual(self.read(supplier)["values"]["website"], "a.example.com")

    def test_the_section_follows_billcrafts_setting(self):
        self.share()
        self.poll(self.position, accepts=["upload"])
        self.assertEqual(self.state(), {"state": "off"})
        self.assertFalse(frappe.db.get_value(live.CONNECTION, {"company": SETTINGS["company"]}, "vendors"))
        self.assertIn("sync is off", self.call("search", {})[1])
        self.poll(self.position, accepts=KINDS)
        self.share(version=2)
        self.assertEqual((self.state()["problem"], self.state()["checked"]), ("unsupported", None))
        RoutingTests.reset(self)
        self.assertEqual(self.state(), {"state": "hidden"})


if __name__ == "__main__":
    SETTINGS.update(json.loads(sys.argv.pop(1)))
    admin.connect()
    names = sys.argv[1:] or ["VendorTests"]
    # The imported classes have their own scripts.
    suite = unittest.defaultTestLoader.loadTestsFromNames(names, sys.modules["__main__"])
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
