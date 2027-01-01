"""The BillCraft page that both ERP modules contain, and what they accept for it."""
import ast
import csv
import html
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

SERVER = Path(__file__).resolve().parents[1] / "server"
ERPNEXT, ODOO = SERVER / "erpnext/billcraft_connector", SERVER / "odoo-community/billcraft_connector"
PAGE = ERPNEXT / "billcraft_connector/page/billcraft"
# A package without its own code, because that needs ERPNext.
sys.modules["erp_files"] = types.ModuleType("erp_files")
sys.modules["erp_files"].__path__ = [str(ERPNEXT)]
overview, unlinked, vendors = (importlib.import_module(f"erp_files.{name}") for name in ("overview", "unlinked", "vendors"))
BROWSER = os.environ.get("CHROME_PATH") or next(
    filter(None, map(shutil.which, ("google-chrome", "chromium", "chromium-browser"))), None)

ENTRY = {"id": "1", "kind": "review", "title": "<img src=x onerror=alert(1)>", "invoice_number": "R-1", "invoice_date": "2026-12-01",
         "month": None, "amount": {"amount": "1234.50", "currency": "EUR"}, "due": None, "url": "https://bc.example.com/#/open/o/inbox/1"}
STATE = {
    "companies": [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}], "company": "a", "inbox": None,
    "connection": {"state": "active", "seen": "2026-12-31T10:00:00Z", "problem": None},
    "overview": {"state": "on", "received": "2026-12-31T10:00:00Z", "sections": [
        {"id": "inbox", "count": 63, "url": "https://bc.example.com/#/open/o/inbox",
         "entries": [{**ENTRY, "id": str(number)} for number in range(7)]},
        {"id": "issues", "count": 0, "url": None, "entries": []},
        {"id": "later", "count": 1, "url": None, "entries": [{**ENTRY, "kind": "later", "url": None}]}]},
    "uploads": {"allowed": True, "possible": True, "recent": [
        {"id": "u1", "file_name": "old.pdf", "state": "failed", "text": "Try again later.", "at": "2026-12-31T09:00:00Z"}]},
}

EUROS = {"amount": "100.0", "currency": "EUR"}
INVOICE = {"id": "i1", "reasons": ["number", "amount"], "payable": True, "held": False, "vendor": "<b>Energy</b>", "number": "R-1",
           "date": "2026-12-01", "due": "2026-12-15", "open": EUROS}
BOOKING = {"id": "b1", "date": "2026-12-11", "account": "Bank", "title": "Energy", "text": "R-1", "amount": EUROS, "open": EUROS,
           "candidates": [INVOICE, {**INVOICE, "id": "i2", "number": "R-2"}, {**INVOICE, "id": "i3", "payable": False}],
           "chosen": ["i1"], "hidden": 0, "payments": []}
BANK = {"state": "on", "allowed": True, "undo": True, "more": False, "incomplete": False,
        "bookings": [BOOKING, {**BOOKING, "id": "b2", "title": "Salary", "candidates": [], "chosen": []}],
        "matched": [{"id": "m1", "date": "2026-12-10", "at": None, "title": "Water", "amount": EUROS, "invoices": ["W-1"]}]}

CANDIDATE = {"id": "i1", "number": "R-1", "date": "2026-12-01", "due": "2026-12-15", "open": {"amount": "20.10", "currency": "EUR"},
             "obstacle": None, "named": True}
NOTE = {"id": "n1", "vendor": "<b>Energy</b>", "number": "C-1", "date": "2026-12-02", "credited": "R-1", "named": "open", "at_once": None,
        "total": EUROS, "open": {"amount": "30.0", "currency": "EUR"}, "refunds": [], "payments": [], "chosen": ["i1"], "hidden": 0,
        "candidates": [CANDIDATE, {**CANDIDATE, "id": "i2", "number": "R-2", "named": False, "open": EUROS},
                       {**CANDIDATE, "id": "i3", "number": "R-3", "named": False, "obstacle": "held"}]}
CREDITS = {"state": "on", "allowed": True, "undo": True, "more": False, "incomplete": False, "more_assigned": False,
           "notes": [NOTE], "drafts": [{**NOTE, "id": "n2", "vendor": "Water", "at_once": "R-9"}],
           "assigned": [{"id": "a1", "date": "2026-12-10", "vendor": "Water", "amount": EUROS, "note": {"id": "n8", "number": "C-8"},
                         "invoice": {"id": "i8", "number": "R-8"}},
                        {"id": None, "date": "2026-12-09", "vendor": "Gas", "amount": EUROS, "note": {"id": "n7", "number": "C-7"},
                         "invoice": {"id": "i7", "number": "R-7"}}]}

TOTAL = {"amount": "120.10", "currency": "EUR"}
OPEN = {"id": "d1", "version": "v1", "vendor": "<b>Energy</b>", "vendor_record": "7", "kind": "invoice", "invoice_number": "R-1",
        "invoice_date": "2026-12-01", "due_date": None, "total": {**TOTAL, "scale": 2}, "url": "https://bc.example.com/#/open/o/invoices/d1",
        "obstacle": None, "matches": [{"record": "e1", "basis": "invoice_number", "linked": False}]}
FOUND = {"version": 1, "made_at": "2026-12-31T10:00:00Z", "count": 3, "skip": 0, "linked": ["e9"],
         "entries": [OPEN, {**OPEN, "id": "d2", "matches": []}]}
RECORD = {"record": "e1", "revision": "r1", "state": "posted", "name": "PINV-1", "vendor": "Energy", "vendor_record": "7", "kind": "invoice",
          "invoice_number": " r-1", "invoice_date": "2026-12-01", "due_date": "2026-12-15", "total": {**TOTAL, "amount": "120.1"}}


IBAN, OTHER_IBAN = "AT611904300234573201", "DE89370400440532013000"
PARTS = {"street": "Hauptstraße 1", "street2": "", "postal_code": "4020", "city": "Linz", "region": "", "country": "AT"}
DETAIL = {"field": "vat_id", "step": "conflict", "billcraft": "ATU1", "erp": "ATU2", "by_hand": False, "name_taken": False, "address": None}
ENTRY_OF_VENDOR = {"vendor": "v1", "name": "<b>Energy</b>", "record": "s1", "label": "Energy", "condition": "decide", "problem": None, "version": "1",
                   "url": "https://bc.example.com/#/open/o/vendors", "changed_at": 1798711200, "changed_by": "Ada", "details": [DETAIL]}
VENDOR = {"id": "v2", "name": "Water", "version": "1", "url": None, "details": [["name", "Water"], ["postal_address", "Hauptstraße 1, 4020 Linz, AT"],
          ["tax_id", "12"], ["bank", IBAN]], "address": PARTS, "matches": [{"id": "s2", "name": "Water Ltd", "reason": "iban"}]}
COMPARED = {"version": 1, "url": "https://bc.example.com/#/open/o/vendors", "waiting_count": 60, "waiting": [ENTRY_OF_VENDOR],
            "billcraft_count": 1, "billcraft": [VENDOR], "suggested": [{"id": "s2", "matches": [{"id": "v2", "name": "Water", "reason": "iban"}]}],
            "linked": ["s1"]}


class VendorTests(unittest.TestCase):
    def stored(self, asked="", **changes):
        return vendors.received(asked, {"outcome": "done", "data": {**COMPARED, **changes}})["vendors"]

    def describe(self, stored, requests=(), vat_id="ATU2"):
        values = {"name": "Energy", "vat_id": vat_id, "email": "", "website": "", "address": PARTS, "iban": "", "bic": ""}
        return vendors.describe(stored, None, time.time(), False, True, list(requests), lambda ids: {
            id: {"id": id, "record": id, "name": id, "values": values, "revision": "1"} for id in ids if id != "gone"})

    def test_only_a_list_of_this_version_is_stored(self):
        stored = json.loads(self.stored("50 0", secret=1, waiting=[{**ENTRY_OF_VENDOR, "acceptance": "auto"}]))
        self.assertNotIn("secret", stored)
        self.assertEqual((stored["waiting"], stored["skipped"]), ([ENTRY_OF_VENDOR], {"waiting": 50, "billcraft": 0}))
        for changes in ({"version": 2}, {"waiting_count": -1}, {"billcraft_count": True}, {"waiting": None}, {"linked": [1]},
                        {"waiting": [{**ENTRY_OF_VENDOR, "version": ""}]}, {"waiting": [{**ENTRY_OF_VENDOR, "url": "javascript:x"}]},
                        {"waiting": [{**ENTRY_OF_VENDOR, "details": [{**DETAIL, "by_hand": 1}]}]},
                        {"billcraft": [{**VENDOR, "details": [["name"]]}]}, {"billcraft": [{**VENDOR, "address": {"street": 1}}]}):
            result = vendors.received("", {"outcome": "done", "data": {**COMPARED, **changes}})
            self.assertEqual((result.get("vendors"), result["vendors_problem"]), (None, "unsupported"), changes)
        self.assertEqual(vendors.received("", {"outcome": "refused"})["vendors_problem"], "unavailable")

    def test_only_synced_details_can_be_changed_by_billcraft(self):
        self.assertEqual(vendors.checked_update({"name": " Energy\n Ltd "}), {"name": "Energy Ltd"})
        self.assertEqual(vendors.checked_update({"address": PARTS}), {"address": PARTS})
        for values in (None, {}, {"iban": IBAN}, {"name": "x", "bic": ""}, {"name": 1}, {"name": "x" * 5000}, {"address": "x"},
                       {"address": {**PARTS, "state": "x"}}, {"address": {**PARTS, "city": None}}, {"disabled": "1"}):
            self.assertIsNone(vendors.checked_update(values), values)

    def test_values_are_written_as_billcraft_writes_them(self):
        values = {"name": " A\u00a0 B ", "address": PARTS, "iban": "at61 1904 3002 3457 3201", "bic": "bkauatww"}
        self.assertEqual(vendors.value("postal_address", values), "Hauptstraße 1, 4020 Linz, AT")
        self.assertEqual(vendors.value("bank", values), f"{IBAN} BKAUATWW")
        self.assertEqual(vendors.value("bank", {"iban": "", "bic": ""}), "")
        self.assertEqual(vendors.value("name", values), "A B")
        self.assertTrue(vendors.same_bic("BKAUATWWXXX", "bkauatww"))

    def test_other_bank_accounts_are_one_detail(self):
        others = vendors.other_accounts(IBAN, [(IBAN, ""), ("gb82 west 1234 5698 7654 32", None), (OTHER_IBAN, "cobadeff"), (OTHER_IBAN, ""), ("12345", "")])
        self.assertEqual(others, [{"iban": OTHER_IBAN, "bic": "COBADEFF"}, {"iban": "GB82WEST12345698765432", "bic": ""}])
        text = vendors.value("other_banks", {"other_accounts": others})
        self.assertEqual(text, f"{OTHER_IBAN} COBADEFF, GB82WEST12345698765432")
        self.assertEqual(vendors.value("other_banks", {"other_accounts": []}), "")
        detail = {**DETAIL, "field": "other_banks", "billcraft": text}
        self.assertEqual(vendors.update_of({**detail, "erp": ""}), {"other_accounts": others})
        self.assertEqual(vendors.update_of({**detail, "erp": OTHER_IBAN}), {"other_accounts": others[1:]})
        # A person removes what BillCraft no longer has.
        self.assertIsNone(vendors.update_of({**detail, "billcraft": "", "erp": text}))
        new = {**VENDOR, "details": [*VENDOR["details"], ["other_banks", text]]}
        self.assertEqual(vendors.new_supplier(new), ({"name": "Water", "address": PARTS}, ["tax_id", "bank", "other_banks"]))
        values = {"name": "Water", "other_accounts": others}
        sent = vendors.reply({"id": "s", "values": values})
        self.assertEqual(sent, {"id": "s", "values": {"name": "Water"}, "other_accounts": others})

    def test_a_new_supplier_gets_what_can_be_saved(self):
        self.assertEqual(vendors.new_supplier(VENDOR), ({"name": "Water", "address": PARTS}, ["tax_id", "bank"]))
        self.assertEqual(vendors.new_supplier({**VENDOR, "address": None})[1], ["postal_address", "tax_id", "bank"])

    def test_the_page_shows_the_present_values_and_what_is_asked_for(self):
        found = self.describe(self.stored())
        [entry], [vendor] = found["entries"], found["vendors"]
        self.assertEqual((entry["details"][0]["changed"], entry["supplier"]["record"], entry["asked"]), (False, "s1", False))
        self.assertEqual((found["next"], vendor["matches"][0]["record"]), ({"waiting": 1, "billcraft": None}, "s2"))
        [entry] = self.describe(self.stored(), vat_id="ATU3")["entries"]
        self.assertEqual((entry["details"][0]["erp"], entry["details"][0]["changed"]), ("ATU3", True))
        asked = {"kind": vendors.KEEP, "input": json.dumps({"vendor": "v1"}), "state": "waiting", "at": time.time()}
        self.assertTrue(self.describe(self.stored(), [asked])["entries"][0]["asked"])
        [entry] = self.describe(self.stored(waiting=[{**ENTRY_OF_VENDOR, "record": "gone"}]))["entries"]
        self.assertEqual((entry["supplier"], entry["label"]), (None, "Energy"))

    def test_suppliers_without_a_vendor(self):
        stored = self.stored()
        self.assertEqual(vendors.without_vendor(stored, [], ["s1", "s3", "s2"])[0], ["s2", "s3"])
        created = {"kind": vendors.CREATE, "input": json.dumps({"record": "s3"}), "state": "done", "at": time.time() + 1}
        self.assertEqual(vendors.without_vendor(stored, [created], ["s1", "s3", "s2"])[0], ["s2"])
        # The vendor can be gone again since an older request.
        self.assertEqual(vendors.without_vendor(stored, [{**created, "at": 1}], ["s3"])[0], ["s3"])


class SharedFileTests(unittest.TestCase):
    def test_both_modules_have_the_same_files(self):
        static = ODOO / "static/src/page"
        for one, other in ((ERPNEXT / "overview.py", ODOO / "overview.py"), (PAGE / "shared.js", static / "shared.js"),
                           (ERPNEXT / "unlinked.py", ODOO / "unlinked.py"), (ERPNEXT / "vendors.py", ODOO / "vendors.py"),
                           (ERPNEXT / "assignments.py", ODOO / "assignments.py"),
                           (PAGE / "billcraft.css", static / "billcraft.css")):
            self.assertEqual(one.read_bytes(), other.read_bytes(), one)


class OverviewTests(unittest.TestCase):
    def section(self, **changes):
        return {"version": 1, "sections": [{"id": "inbox", "count": 1, "url": None, "entries": [{**ENTRY, **changes}]}]}

    def test_only_known_fields_are_stored(self):
        stored = json.loads(overview.clean({**self.section(iban="AT00"), "secret": 1}))
        self.assertEqual(stored, {"made_at": None, "sections": [
            {"id": "inbox", "count": 1, "url": None, "entries": [ENTRY]}]})
        self.assertEqual(overview.describe(json.dumps(stored), 1)["received"], "1970-01-01T00:00:01Z")

    def test_kinds_and_sections_of_a_later_billcraft_are_kept(self):
        self.assertIn('"kind": "new_kind"', overview.clean(self.section(kind="new_kind")))

    def test_anything_else_is_refused(self):
        for changes in ({"id": None}, {"kind": 1}, {"title": []}, {"url": "javascript:alert(1)"}, {"url": "/x"}, {"url": 1},
                        {"amount": "1"}, {"amount": {"amount": 1, "currency": "EUR"}},
                        {"amount": {"amount": "1", "currency": "<b>"}}, {"title": "\0"}):
            with self.assertRaises(ValueError, msg=changes):
                overview.clean(self.section(**changes))
        section = self.section()["sections"][0]
        for found in (None, [], {}, {"version": 2, "sections": []}, {"version": 1, "sections": [None]},
                      {"version": 1, "sections": [{**section, "count": -1}]}, {"version": 1, "sections": [{**section, "count": True}]},
                      {"version": 1, "sections": [{**section, "entries": [ENTRY] * 101}]}):
            with self.assertRaises(ValueError, msg=found):
                overview.clean(found)


class UnlinkedTests(unittest.TestCase):
    def stored(self, **changes):
        return unlinked.received({"outcome": "done", "data": {**FOUND, **changes}})["unlinked"]

    def describe(self, stored, links=(), records=None, hidden=(), **options):
        records = {"e1": RECORD} if records is None else records
        return unlinked.describe(stored, None, options.get("answered", time.time()), options.get("waiting", False), True, list(links),
                                 lambda ids: ({id: records[id] for id in ids if id in records}, set(hidden)))

    def link(self, state, at, **changes):
        return {"document": "d1", "record": "e1", "state": state, "reason": None, "at": at, **changes}

    def test_only_a_list_of_this_version_is_stored(self):
        stored = json.loads(self.stored(secret=1, entries=[{**OPEN, "iban": "AT00"}]))
        self.assertEqual(set(stored), {"count", "skip", "linked", "entries", "at"})
        self.assertEqual(stored["entries"], [{**OPEN, "total": TOTAL}])
        for changes in ({"version": 2}, {"count": -1}, {"skip": True}, {"linked": [1]}, {"linked": None}, {"entries": [{}]},
                        {"entries": [{**OPEN, "url": "javascript:x"}]}, {"entries": [{**OPEN, "matches": [{"record": "e1"}]}]}):
            result = unlinked.received({"outcome": "done", "data": {**FOUND, **changes}})
            self.assertEqual((result.get("unlinked"), result["unlinked_problem"]), (None, "unsupported"), changes)
        self.assertEqual(unlinked.received({"outcome": "done"})["unlinked_problem"], "unsupported")
        self.assertEqual(unlinked.received({"outcome": "refused", "reason": "rejected"})["unlinked_problem"], "unavailable")

    def test_every_difference_is_named(self):
        entry = json.loads(self.stored())["entries"][0]
        self.assertEqual(unlinked.differences(entry, RECORD), ["due_date"])
        other = {**RECORD, "vendor_record": "8", "kind": "credit_note", "invoice_number": None, "invoice_date": None, "due_date": None,
                 "total": {"amount": "120.10", "currency": "USD"}}
        self.assertEqual(unlinked.differences(entry, other), ["vendor", "kind", "invoice_number", "invoice_date", "total"])

    def test_what_a_person_cannot_see_is_only_counted(self):
        matches = [*OPEN["matches"], {"record": "e2", "basis": "document", "linked": False}, {"record": "deleted", "basis": "document", "linked": False}]
        [entry] = self.describe(self.stored(entries=[{**OPEN, "matches": matches}]), hidden=["e2"])["entries"]
        self.assertEqual(([match["name"] for match in entry["matches"]], entry["hidden"]), (["PINV-1"], 1))
        self.assertNotIn("e2", json.dumps(entry["matches"]))

    def test_links_count_as_soon_as_billcraft_has_confirmed_them(self):
        stored, now = self.stored(), time.time() + 1
        [first, _second] = self.describe(stored, [self.link("waiting", now)])["entries"]
        self.assertEqual((first["asked"]["state"], first["matches"][0]["linked"]), ("waiting", False))
        # Somebody linked the same ERP invoice with another document after BillCraft had made the list.
        [first, _second] = self.describe(stored, [self.link("linked", now, document="d3")])["entries"]
        self.assertTrue(first["matches"][0]["linked"])
        # BillCraft can have removed an older link, for example with a restored backup. Its list counts.
        [first, _second] = self.describe(stored, [self.link("linked", now - 100, document="d3")])["entries"]
        self.assertFalse(first["matches"][0]["linked"])
        self.assertEqual(unlinked.unlinked_records(stored, [self.link("failed", now, record="e3")], ["e1", "e3", "e9"]), ["e3"])
        # The page already shows e1 as a possible match, and e9 is linked.
        for link, left in ((self.link("waiting", 0, record="e3"), []), (self.link("linked", now, record="e3"), []),
                           (self.link("linked", now - 100, record="e3"), ["e3"])):
            self.assertEqual(unlinked.unlinked_records(stored, [link], ["e3"]), left)
        self.assertIsNone(unlinked.chosen(stored, "d1", "v2", "e1"))
        self.assertIsNone(unlinked.chosen(stored, "d2", "v1", "e1"))
        self.assertEqual(unlinked.chosen(stored, "d1", "v1", "e1")["id"], "d1")

    def test_the_next_part_starts_after_what_is_left(self):
        found = self.describe(self.stored(count=60, skip=50))
        self.assertEqual((found["next"], found["due"]), (52, False))
        after = unlinked.without(self.stored(count=60, skip=50), "d1")
        self.assertEqual((self.describe(after)["next"], self.describe(after)["count"]), (51, 59))
        self.assertIsNone(self.describe(self.stored(count=2))["next"])
        self.assertTrue(self.describe(None, answered=0)["due"])
        self.assertFalse(self.describe(None, answered=0, waiting=True)["due"])


class GermanTests(unittest.TestCase):
    """Every text has a German one. In ERPNext, those of the browser need a context, because all apps share the others."""

    def javascript(self, *files):
        return {json.loads(text) for file in files for text in re.findall(r'(?<![\w$])(?:_t|__)\(\s*("(?:[^"\\]|\\.)*")', file.read_text())}

    def python(self, folder):
        calls = [node for file in folder.rglob("*.py") if "tests" not in file.parts
                 for node in ast.walk(ast.parse(file.read_text())) if isinstance(node, ast.Call) and node.args]
        return {call.args[0].value for call in calls
                if getattr(call.func, "id", getattr(call.func, "attr", None)) == "_" and isinstance(call.args[0], ast.Constant)}

    def erpnext(self):
        with open(ERPNEXT / "translations/de.csv", newline="") as file:
            rows = list(csv.reader(file))
        found = {(row[0], *row[2:]): row[1] for row in rows}
        self.assertEqual(len(found), len(rows))
        return found

    def odoo(self):
        text = (ODOO / "i18n/de.po").read_text()
        found = {}
        for comments, source, german in re.findall(r'((?:^#.*\n)+)msgid (".+")\nmsgstr (".+")$', text, re.MULTILINE):
            self.assertNotIn(json.loads(source), found)
            found[json.loads(source)] = json.loads(german), set(re.findall(r"^#\. odoo-(\w+)$", comments, re.MULTILINE))
        # The first one is the header.
        self.assertEqual(len(found), text.count("\nmsgid ") - 1)
        return found

    def erpnext_forms(self):
        """What forms and lists show, with the context that ERPNext looks for. The names of doctypes and roles have none."""
        shown, custom = set(), mock.Mock()
        packages = {name: mock.MagicMock() for name in (
            "frappe", "frappe.custom", "frappe.custom.doctype", "frappe.custom.doctype.custom_field", "billcraft_connector")}
        with mock.patch.dict(sys.modules, {
                **packages, "frappe.custom.doctype.custom_field.custom_field": types.SimpleNamespace(create_custom_fields=custom),
                "billcraft_connector.routing": types.SimpleNamespace(ROLE="BillCraft Direct Bills")}):
            sys.modules.pop("erp_files.install", None)
            importlib.import_module("erp_files.install").prepare()
        fields = dict(custom.call_args.args[0])
        for file in (ERPNEXT / "billcraft_connector/doctype").glob("*/*.json"):
            doctype = json.loads(file.read_text())
            shown.add((doctype["name"],))
            fields[doctype["name"]] = doctype["fields"]
        for doctype, added in fields.items():
            for field in added:
                texts = [field.get("label"), field.get("description")]
                if field["fieldtype"] == "Select":
                    texts += field["options"].split("\n")
                shown |= {(text, doctype) for text in texts if text}
                # ERPNext looks for these descriptions without a context.
                if field["fieldtype"] in ("Table", "Section Break") and field.get("description"):
                    shown.add((field["description"],))
        return shown | {("BillCraft Direct Bills",)}

    def test_erpnext_has_all_texts(self):
        scripts = [PAGE / "billcraft.js", *(ERPNEXT / "public/js").glob("*.js"), *(ERPNEXT / "billcraft_connector/doctype").glob("*/*.js")]
        browser = self.javascript(PAGE / "shared.js", *scripts)
        # These come from variables: the states of an upload, and why a PDF is refused.
        browser |= {"Accepted", "Already in BillCraft", "Failed", "Not Sent"}
        server = self.python(ERPNEXT) | {"ERPNext cannot read this PDF.", "ERPNext does not accept PDFs with scripts."}
        self.assertEqual(set(self.erpnext()),
                         {(text, "BillCraft") for text in browser} | {(text,) for text in server} | self.erpnext_forms())
        for file in scripts:
            self.assertEqual(re.findall(r'(?<![\w$])__\((?!(?:"[^"]*"|\w+), (?:null|\[.*?\]), "BillCraft"\)).*', file.read_text()), [], file)

    def test_erpnext_has_the_menu(self):
        menu = json.loads((ERPNEXT / "billcraft_connector/sidebar/billcraft/billcraft.json").read_text())
        # ERPNext looks for them without a context. Frappe has the first two, and the third is the same in German.
        known = {"Overview", "Configuration", "Uploads"} | {text for text, *context in self.erpnext() if not context}
        self.assertEqual({item["label"] for item in menu["items"]} - known, set())

    def test_odoo_has_all_texts(self):
        found = self.odoo()
        browser = self.javascript(ODOO / "static/src/page/shared.js", ODOO / "static/src/page/page.js")
        self.assertEqual({text for text, (_, kinds) in found.items() if "javascript" in kinds}, browser)
        self.assertEqual({text for text, (_, kinds) in found.items() if "python" in kinds}, self.python(ODOO))

    def test_both_say_the_same_with_the_same_values(self):
        erpnext, odoo = self.erpnext(), {text: german for text, (german, _) in self.odoo().items()}
        for (text, *_), german in [*erpnext.items(), *(((text,), german) for text, german in odoo.items())]:
            values = [sorted(re.findall(r"%\(\w+\)s|%\w|\{\d\}", either)) for either in (text, german)]
            self.assertEqual(*values, text)
            self.assertEqual(german, odoo.get(text, german))


@unittest.skipUnless(BROWSER, "needs Chrome or Chromium")
class PageTests(unittest.TestCase):
    """Each test runs a script on the page. It returns what to compare."""

    def run_page(self, script, state=STATE, bank=None, links=None, suppliers=None, credits=None):
        page = f"""<!doctype html><meta charset="utf-8"><style>{(PAGE / "billcraft.css").read_text()}</style><div id="root"></div>
<pre id="result"></pre><script>{(PAGE / "shared.js").read_text()}</script><script>
const state = {json.dumps(state).replace("<", chr(92) + "u003c")}, calls = [];
const erp = {{ erp: "Example ERP", locale: "en-US", _t: (text) => text, uploadLink: (id) => "/upload/" + id,
  load: async (company) => {{ calls.push(["load", company]); return {{ ...state, company: company || state.company }}; }},
  upload: async (company, file) => {{ calls.push(["upload", company, file.name]); return {{ state: "accepted", text: "Done." }}; }},
  retry: async (id) => {{ calls.push(["retry", id]); return {{ state: "waiting", text: "" }}; }} }};
const bank = {json.dumps(bank).replace("<", chr(92) + "u003c")};
if (bank) erp.bank = {{ link: ({{ id }}) => "/booking/" + id, matchNote: "Books on %s.", undoNote: "Cancels it.",
  load: async (company, limit) => {{ calls.push(["bank", company, limit]); return structuredClone(bank); }},
  prepare: async (company, booking, invoices) => {{ calls.push(["prepare", booking, invoices]); return {{ token: "t", vendor: "Energy",
    date: "2026-12-11", paid: {{ amount: "90", currency: "EUR" }}, rest: {{ amount: "10", currency: "EUR" }},
    invoices: [{{ id: "i1", number: "R-1", paid: {{ amount: "90", currency: "EUR" }}, left: {{ amount: "0", currency: "EUR" }} }}] }}; }},
  match: async (...given) => {{ calls.push(["match", ...given]); bank.bookings.shift(); return {{}}; }},
  undo: async (...given) => {{ calls.push(["undo", ...given]); bank.matched = []; return {{}}; }} }};
const links = {json.dumps(links).replace("<", chr(92) + "u003c")};
if (links) erp.links = {{ address: ({{ name }}) => "/invoice/" + name,
  load: async (company) => {{ calls.push(["links", company]); return structuredClone(links); }},
  search: async (...given) => {{ calls.push(["search", ...given]); links.due = false; return {{}}; }},
  link: async (...given) => {{ calls.push(["link", ...given]); return {{ changed: false }}; }} }};
const suppliers = {json.dumps(suppliers).replace("<", chr(92) + "u003c")};
if (suppliers) {{
  const answer = (name, reply = {{ changed: false }}) => async (...given) => {{ calls.push([name, ...given]); return reply; }};
  erp.suppliers = {{ address: ({{ record }}) => "/supplier/" + record, search: answer("compare"), start: answer("start"), keep: answer("keep"),
    save: answer("save"), link: answer("connect"), createSupplier: answer("create", {{ changed: false, left: ["bank", "tax_id"] }}),
    createVendor: answer("createVendor"), load: async () => structuredClone(suppliers) }};
}}
const credits = {json.dumps(credits).replace("<", chr(92) + "u003c")};
if (credits) erp.credits = {{ address: (id) => "/record/" + id, booking: ({{ id }}) => "/booking/" + id, assignNote: "Books it.", undoNote: "Cancels it.",
  load: async (...given) => {{ calls.push(["credits", ...given]); return structuredClone(credits); }},
  prepare: async (company, note, shares) => {{ calls.push(["prepare", note, shares]); return {{ token: "t", vendor: "Energy", number: "C-1",
    assigned: {{ amount: "25.15", currency: "EUR" }}, rest: {{ amount: "4.85", currency: "EUR" }},
    invoices: [{{ id: "i1", number: "R-1", assigned: {{ amount: "20.10", currency: "EUR" }}, left: {{ amount: "0.00", currency: "EUR" }} }}] }}; }},
  assign: async (...given) => {{ calls.push(["assign", ...given]); credits.notes = []; return {{}}; }},
  undo: async (...given) => {{ calls.push(["undo", ...given]); credits.assigned = []; return {{}}; }} }};
const root = document.getElementById("root"), $ = (query) => root.querySelector(query), $$ = (query) => [...root.querySelectorAll(query)];
const wait = (time = 20) => new Promise((done) => setTimeout(done, time));
(async () => {{ {script} }})().catch((error) => ({{ error: String(error) }}))
  .then((found) => {{ document.getElementById("result").textContent = JSON.stringify(found); }});
</script>"""
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder, "page.html")
            file.write_text(page)
            dom = subprocess.run(
                [BROWSER, "--headless", "--no-sandbox", "--disable-gpu", f"--user-data-dir={folder}/profile",
                 "--virtual-time-budget=5000", "--dump-dom", file.as_uri()],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=60, check=True).stdout
        return json.loads(html.unescape(re.search(r'<pre id="result">(.*?)</pre>', dom, re.DOTALL)[1]))

    def test_open_work_uploads_and_the_company(self):
        found = self.run_page("""
            const page = billcraftPage.mount(root, erp);
            await page.refresh();
            const first = { rows: $$("a.bc-row").length, title: $(".bc-title").textContent, images: $$("img").length,
                amount: $(".bc-amount").textContent, counts: $$(".bc-count").map((node) => node.textContent),
                link: $("a.bc-row").href, empty: root.textContent.includes("There are no open issues.") };
            const more = $('[data-key="inbox/more"]');
            more.focus(); more.click();
            const all = [$$("a.bc-row").length, document.activeElement.dataset.key, root.textContent.includes("56 more are only")];
            $('[data-key="retry/u1"]').click();
            await wait();
            const transfer = new DataTransfer();
            transfer.items.add(new File(["%PDF-"], "a.pdf"));
            $(".bc-drop").dispatchEvent(new DragEvent("drop", { dataTransfer: transfer }));
            await wait();
            const said = $("[role=status]").textContent;
            $("select").value = "b"; $("select").dispatchEvent(new Event("change"));
            await wait();
            page.close();
            return { first, all, said, calls };
        """)
        self.assertEqual(found["first"], {
            "rows": 5, "title": ENTRY["title"], "images": 0, "amount": "€1,234.50", "counts": ["63", "0", "1"],
            "link": ENTRY["url"], "empty": True})
        self.assertEqual(found["all"], [7, "inbox/more", True])
        self.assertEqual(found["said"], "a.pdf: In BillCraft. Done.")
        self.assertEqual(found["calls"], [["load", None], ["retry", "u1"], ["load", "a"], ["upload", "a", "a.pdf"],
                                          ["load", "a"], ["load", "b"]])

    def links(self, **changes):
        entry = {**OPEN, "total": TOTAL, "hidden": 0, "asked": None}
        match = {**RECORD, "basis": "invoice_number", "linked": False, "differences": ["due_date"]}
        return {"state": "on", "active": True, "checked": "2026-12-31T10:00:00Z", "problem": None, "waiting": False, "due": False,
                "allowed": True, "count": 60, "skip": 0, "next": 50, "links": [],
                "entries": [{**entry, "matches": [match, {**match, "record": "e2", "name": "PINV-2", "linked": True}]},
                            {**entry, "id": "d2", "matches": [], "hidden": 2}, {**entry, "id": "d3", "matches": [], "obstacle": "vendor"},
                            {**entry, "id": "d4", "matches": []}],
                "missing": {"count": 1, "more": False, "invoices": [{"record": "e5", "name": "PINV-5", "vendor": "Water", "invoice_number": "W-1",
                                                                    "invoice_date": "2026-12-02", "total": TOTAL}]}, **changes}

    def test_a_person_compares_and_links_an_invoice(self):
        found = self.run_page("""
            const page = billcraftPage.mount(root, erp);
            await page.refresh();
            const chips = $$(".bc-links .bc-chip").map((node) => node.textContent);
            $('[data-key="links/d1"]').click();
            const differs = $$(".bc-link-match:first-of-type .bc-link-differs").map((row) => [...row.children].map((cell) => cell.textContent));
            const buttons = $$(".bc-links .bc-primary").length;
            $('[data-key="links/d1/e1/link"]').click();
            const asked = [document.activeElement.dataset.key, calls.filter(([name]) => name === "link").length];
            links.entries[0].asked = { state: "waiting", reason: null, record: "e1" };
            links.links = [{ id: "l1", title: "R-1", name: "PINV-1", state: "waiting", reason: null, person: "Ada", at: "2026-12-31T10:00:00Z" }];
            $('[data-key="links/d1/e1/yes"]').click(); await wait();
            const waits = [$(".bc-links .bc-chip").textContent, !!$('[data-key="links/d1"]')];
            links.entries.shift(); links.links[0].state = "linked";
            await page.refresh();
            return { chips, differs, buttons, asked, waits, link: calls.find(([name]) => name === "link"), bold: $$("b").length,
                said: $("[role=status]").textContent, after: $$(".bc-links .bc-chip").map((node) => node.textContent) };
        """, links=self.links())
        self.assertEqual(found, {
            "chips": ["Possible match", "No free match", "Not checked", "No match"],
            "differs": [["Due dateDifferent", "–", "Dec 15, 2026"]], "buttons": 1, "asked": ["links/d1/e1/no", 0],
            "waits": ["Waiting for BillCraft", False],
            "link": ["link", "a", {"document": "d1", "version": "v1", "record": "e1", "revision": "r1"}], "bold": 0,
            "said": "R-1 · PINV-1 was linked.", "after": ["No free match", "Not checked", "No match", "Linked"]})

    def test_a_change_shows_the_new_values_instead_of_linking(self):
        found = self.run_page("""
            const page = billcraftPage.mount(root, erp);
            await page.refresh();
            erp.links.link = async () => { throw new Error("not this one"); };
            let given;
            links.entries[0].matches[0] = { ...links.entries[0].matches[0], revision: "r2", total: { amount: "99", currency: "EUR" }, differences: ["total"] };
            page.close();
            const second = billcraftPage.mount(root, { ...erp, links: { ...erp.links, link: async (company, values) => { given = values.revision; return { changed: true }; } } });
            await second.refresh();
            $('[data-key="links/d1"]').click(); $('[data-key="links/d1/e1/link"]').click(); $('[data-key="links/d1/e1/yes"]').click();
            await wait();
            const changed = [given, $(".bc-links .bc-choice .bc-bad").textContent, $(".bc-link-differs").textContent, !!$('[data-key="links/d1/e1/yes"]')];
            // Another version of the invoice in BillCraft.
            $('[data-key="links/d1/e1/link"]').click();
            links.entries[0].version = "v2";
            await second.refresh();
            changed.push($(".bc-links .bc-choice .bc-bad").textContent, !!$('[data-key="links/d1/e1/yes"]'));
            // The ERP invoice changes while the person is asked to confirm.
            $('[data-key="links/d1/e1/link"]').click();
            links.entries[0].matches[0].revision = "r3";
            await second.refresh();
            return [...changed, $(".bc-links .bc-choice .bc-bad").textContent, !!$('[data-key="links/d1/e1/yes"]')];
        """, links=self.links())
        self.assertEqual(found, [
            "r2", "Something has changed in the meantime. These are the present values. Compare them again.", "TotalDifferent€120.10€99.00",
            False, "The invoice in BillCraft has changed. Compare it again.", False,
            "Something has changed in the meantime. These are the present values. Compare them again.", False])

    def test_the_end_of_a_part_is_not_the_end_of_the_list(self):
        script = """
            const page = billcraftPage.mount(root, erp);
            await page.refresh();
            const text = $(".bc-links").textContent;
            $('[data-key="links/next"]')?.click(); await wait();
            return [text, calls.filter(([name]) => name === "search")];
        """
        text, searches = self.run_page(script, links=self.links(entries=[], count=13, next=0))
        self.assertIn("All invoices of this part are linked.", text)
        self.assertEqual(searches, [["search", "a", 0]])
        text, searches = self.run_page(script, links=self.links(entries=[], count=0, next=None))
        self.assertIn("No invoice is without a link.", text)
        self.assertEqual(searches, [])

    def test_a_refused_link_and_the_rest_of_the_list(self):
        found = self.run_page("""
            const page = billcraftPage.mount(root, erp);
            links.due = true;
            links.links = [{ id: "l1", title: "R-1", name: "PINV-1", state: "waiting", reason: null, person: "Ada", at: "2026-12-31T10:00:00Z" }];
            await page.refresh();
            const automatic = calls.filter(([name]) => name === "search");
            Object.assign(links.links[0], { state: "failed", reason: "record_linked" });
            await page.refresh();
            const said = $("[role=status]").textContent;
            const texts = [];
            for (const id of ["d2", "d3", "d4"]) { $(`[data-key="links/${id}"]`).click(); texts.push($(".bc-links .bc-choice").textContent); }
            $('[data-key="links/next"]').click(); await wait();
            const transfer = new DataTransfer();
            transfer.items.add(new File(["%PDF-"], "w.pdf"));
            const input = $('[data-key="missing/e5/file"]');
            input.files = transfer.files; input.dispatchEvent(new Event("change")); await wait();
            return { automatic, said, texts, last: calls.filter(([name]) => name === "search").pop(), upload: calls.find(([name]) => name === "upload"),
                missing: $(".bc-missing a").href.endsWith("/invoice/PINV-5") };
        """, links=self.links())
        self.assertEqual(found["automatic"], [["search", "a", 0]])
        self.assertEqual(found["said"], "R-1 was not linked. The invoice in Example ERP already belongs to another one in BillCraft.")
        self.assertIn("2 more invoices may fit, but you cannot see them.", found["texts"][0])
        self.assertIn("does not know which supplier", found["texts"][1])
        self.assertIn("has no invoice with this number", found["texts"][2])
        self.assertEqual((found["last"], found["upload"], found["missing"]), (["search", "a", 50], ["upload", "a", "w.pdf"], True))

    def test_who_cannot_link_and_another_company(self):
        script = """
            const page = billcraftPage.mount(root, { ...erp, load: async (company) => ({ ...state, company: company || "a" }) });
            await page.refresh();
            $('[data-key="links/d1"]')?.click();
            const shown = [$(".bc-links").textContent, $$(".bc-links .bc-primary").length, $$(".bc-links section, .bc-missing section").length];
            erp.links.load = () => new Promise(() => {});
            $("select").value = "b"; $("select").dispatchEvent(new Event("change")); await wait();
            return [...shown, $(".bc-links").textContent + $(".bc-missing").textContent];
        """
        text, buttons, sections, other = self.run_page(script, links=self.links(allowed=False))
        self.assertNotIn("Energy", other)
        self.assertIn("You need the right to change supplier invoices", text)
        self.assertEqual((buttons, sections), (0, 2))
        for state, part, count in (("off", "An administrator can turn on", 1), ("limited", "You can only see some", 1), ("hidden", "", 0)):
            text, buttons, sections, _other = self.run_page(script, links={"state": state})
            self.assertIn(part, text)
            self.assertEqual((buttons, sections), (0, count))

    def suppliers(self, *entries, **changes):
        shown = {"field": "vat_id", "step": "conflict", "billcraft": "ATU1", "erp": "ATU2", "by_hand": False, "name_taken": False,
                 "changed": False, "savable": True}
        entry = {"vendor": "v1", "version": "1", "title": "<b>Energy</b>", "label": "Energy", "condition": "decide", "problem": None,
                 "url": "https://bc.example.com/", "changed_by": "Ada", "changed_at": None, "asked": False,
                 "supplier": {"id": "s1", "record": "s1", "name": "Energy"}, "details": [shown]}
        entries = [{**entry, "vendor": f"v{number}", **{**given, **({"details": [{**shown, **detail} for detail in given["details"]]} if "details" in given else {})}}
                   for number, given in enumerate(entries or [{}], 1)]
        match = {"id": "s2", "record": "s2", "name": "Water Ltd", "reason": "iban"}
        return {"state": "on", "active": True, "checked": "2026-12-31T10:00:00Z", "problem": None, "waiting": False, "url": None, "due": False,
                "count": len(entries), "vendor_count": 1, "skipped": {"waiting": 0, "billcraft": 0}, "next": {"waiting": None, "billcraft": None},
                "entries": entries, "bank": True, "create": True, "requests": [],
                "vendors": [{"id": "w1", "name": "Water", "version": "1", "url": None, "details": [["bank", IBAN]], "asked": False, "matches": [match]}],
                "without": {"count": 60, "suppliers": [
                    {"id": "s2", "record": "s2", "name": "Water Ltd", "version": "r2", "asked": False, "details": [["vat_id", ""]],
                     "matches": [{"id": "w1", "name": "Water", "reason": "iban"}]},
                    {"id": "s3", "record": "s3", "name": "Paper", "version": "r3", "asked": False, "details": [["vat_id", "ATU3"]], "matches": []}]},
                **changes}

    SUPPLIERS = """
        const page = billcraftPage.mount(root, erp);
        await page.refresh();
        const click = async (key) => {
            const node = $(`[data-key="suppliers/${key}"]`);
            if (!node) throw new Error(`No ${key}`);
            node.click(); await wait();
        };
        const has = (key) => !!$(`[data-key="suppliers/${key}"]`), said = () => $("[role=status]").textContent;
        const did = () => calls.filter(([name]) => !["load", "compare"].includes(name));
    """

    def test_a_person_decides_which_value_is_right(self):
        found = self.run_page(self.SUPPLIERS + """
            const chip = $(".bc-suppliers .bc-chip").textContent;
            await click("waiting/v1");
            const row = [...$(".bc-link-differs").children].map((cell) => cell.textContent);
            await click("waiting/v1/vat_id/save");
            const saved = said();
            await click("waiting/v1/vat_id/keep");
            // The supplier has changed since the page was loaded.
            erp.suppliers.save = async () => ({ changed: true });
            await click("waiting/v1/vat_id/save");
            const changed = [said(), calls.filter(([name]) => name === "compare")];
            // The first new version comes from the person's own decision.
            suppliers.entries[0].version = "2";
            await page.refresh();
            const own = !$(".bc-choice .bc-bad")?.textContent.includes("present values");
            suppliers.entries[0].version = "3";
            await page.refresh();
            const newer = $(".bc-choice .bc-bad").textContent;
            suppliers.entries[0].details[0].changed = true;
            await page.refresh();
            return { chip, row, saved, changed, own, newer, did: did(), later: [$(".bc-suppliers .bc-chip").textContent, has("waiting/v1/vat_id/save")], bold: $$("b").length };
        """, suppliers=self.suppliers())
        values = {"vendor": "v1", "field": "vat_id", "billcraft": "ATU1", "erp": "ATU2"}
        self.assertEqual(found, {
            "chip": "Needs a decision", "row": ["VAT ID", "ATU1", "ATU2"], "saved": "VAT ID was saved.",
            "changed": ["Something has changed in the meantime. BillCraft compares the supplier again.", [["compare", "a", 0, 0]]],
            "own": True, "newer": "Something has changed in the meantime. These are the present values.",
            "did": [["save", "a", values], ["keep", "a", values]], "later": ["Waiting for BillCraft", False], "bold": 0})

    def test_a_bank_account_needs_a_second_look(self):
        bank = {"details": [{"field": "bank", "step": "to_erp", "billcraft": IBAN, "erp": OTHER_IBAN}]}
        script = self.SUPPLIERS + """
            await click("waiting/v1");
            const text = $(".bc-choice").textContent;
            if (!has("waiting/v1/bank/save")) return [text];
            await click("waiting/v1/bank/save");
            const asked = [$(".bc-link-confirm").textContent, document.activeElement.dataset.key, did().length];
            const before = suppliers.entries[0].details[0].billcraft;
            // Another account does not take over the confirmation.
            suppliers.entries[0].details[0].billcraft = "AT99";
            await page.refresh();
            const other = has("waiting/v1/bank/yes");
            suppliers.entries[0].details[0].billcraft = before;
            await page.refresh();
            await click("waiting/v1/bank/yes");
            return [text, asked, other, did()];
        """
        text, asked, other, did = self.run_page(script, suppliers=self.suppliers(bank))
        self.assertIn("after a person confirms it here", text)
        self.assertIn(f"Payments then go to {IBAN}", asked[0])
        self.assertIn(OTHER_IBAN, asked[0])
        self.assertEqual((asked[1:], other), (["suppliers/waiting/v1/bank/no", 0], False))
        self.assertEqual(did, [["save", "a", {"vendor": "v1", "field": "bank", "billcraft": IBAN, "erp": OTHER_IBAN}]])
        [text] = self.run_page(script, suppliers=self.suppliers(bank, bank=False))
        self.assertIn("You need the right to change bank accounts", text)

    def test_only_missing_accounts_are_added(self):
        third = "GB82WEST12345698765432"
        values = {"field": "other_banks", "billcraft": f"{OTHER_IBAN} COBADEFF, {third}", "erp": OTHER_IBAN}
        script = self.SUPPLIERS + """
            await click("waiting/v1");
            const text = $(".bc-choice").textContent;
            if (!has("waiting/v1/other_banks/save")) return [text];
            await click("waiting/v1/other_banks/save");
            const asked = $(".bc-link-confirm").textContent;
            await click("waiting/v1/other_banks/yes");
            return [text, asked, did()];
        """
        text, asked, did = self.run_page(script, suppliers=self.suppliers({"details": [{**values, "step": "to_erp"}]}))
        self.assertIn("Other bank accounts", text)
        self.assertIn(f"The supplier then also has {third}.", asked)
        self.assertNotIn(OTHER_IBAN, asked)
        self.assertEqual(did, [["save", "a", {"vendor": "v1", **values}]])
        gone = {**values, "billcraft": "", "step": "to_erp", "savable": False}
        [text] = self.run_page(script, suppliers=self.suppliers({"details": [gone]}))
        self.assertIn("disable it on the supplier in Example ERP", text)

    def test_nothing_starts_before_the_preview(self):
        found = self.run_page(self.SUPPLIERS + """
            const chips = $$(".bc-suppliers .bc-chip").map((node) => node.textContent);
            await click("waiting/v1");
            const preview = [$$(".bc-supplier-step").map((node) => node.textContent), $$(".bc-supplier-step button").length, did().length];
            await click("waiting/v1/start"); await click("same");
            return { chips, preview, did: did() };
        """, suppliers=self.suppliers(
            {"condition": "start", "details": [
                {"step": "to_erp"}, {"field": "name", "step": "from_erp"}, {"field": "bank", "step": "from_erp"}, {"field": "website"}]},
            {"condition": "start", "details": []}, {"condition": "start", "details": []},
            {"condition": "missing", "details": [], "supplier": None}))
        self.assertEqual(found["chips"], ["Not started"] * 3 + ["Not found"])
        self.assertEqual(found["preview"], [[
            "Goes to Example ERP.", "Goes to BillCraft.", "Goes to BillCraft after a person confirms it there.",
            "Different on both sides. After the start, a person chooses."], 0, 0])
        self.assertEqual(found["did"], [["start", "a", [{"vendor": "v1", "version": "1"}]],
                                        ["start", "a", [{"vendor": "v2", "version": "1"}, {"vendor": "v3", "version": "1"}]]])

    def test_suppliers_on_one_side_are_linked_or_created(self):
        found = self.run_page(self.SUPPLIERS + """
            const titles = $$(".bc-single h2").map((node) => node.textContent);
            await click("vendor/w1"); await click("vendor/w1/s2/link");
            await click("vendor/w1");
            const select = $('[data-key="suppliers/vendor/w1/other"]');
            select.value = "s3"; select.dispatchEvent(new Event("change")); await click("vendor/w1/link");
            await click("vendor/w1"); await click("vendor/w1/create");
            const created = said();
            await click("erp/s2"); await click("erp/s2/w1/link");
            await click("erp/s3"); await click("erp/s3/create");
            suppliers.requests = [{ id: "r1", kind: "create_vendor", title: "Paper", state: "waiting", reason: null, person: "Ada", at: "2026-12-31T10:00:00Z" }];
            suppliers.without.suppliers[1].asked = true;
            await page.refresh();
            const waits = [has("erp/s3"), $$(".bc-single .bc-chip").pop().textContent];
            Object.assign(suppliers.requests[0], { state: "failed", reason: "same_name" });
            await page.refresh();
            return { titles, created, waits, did: did(), failed: said() };
        """, suppliers=self.suppliers())
        link = {"vendor": "w1", "version": "1"}
        self.assertNotIn("error", found)
        self.assertEqual(found["titles"], ["Suppliers only in BillCraft 1", "Suppliers only in Example ERP 60"])
        self.assertEqual(found["did"], [
            ["connect", "a", {**link, "record": "s2"}], ["connect", "a", {**link, "record": "s3"}], ["create", "a", link],
            ["connect", "a", {**link, "record": "s2"}], ["createVendor", "a", {"record": "s3", "version": "r3"}]])
        self.assertIn("its bank account waits here for a confirmation. Enter these details yourself: Tax ID.", found["created"])
        self.assertEqual(found["waits"], [False, "Waiting for BillCraft"])
        self.assertEqual(found["failed"], "Paper: BillCraft already has a vendor with this name. Link the two instead.")

    def test_an_old_list_is_renewed_and_the_sync_can_be_off(self):
        script = """
            erp.suppliers.search = async (...given) => { calls.push(["compare", ...given]); suppliers.due = false; };
            const page = billcraftPage.mount(root, erp);
            await page.refresh();
            $('[data-key="suppliers/waiting/next"]')?.click(); await wait();
            return [$(".bc-suppliers").textContent, $$(".bc-suppliers section, .bc-single section").length, calls.filter(([name]) => name === "compare")];
        """
        _text, count, compared = self.run_page(script, suppliers=self.suppliers(due=True, next={"waiting": 50, "billcraft": None}))
        self.assertEqual((count, compared), (3, [["compare", "a", 0, 0], ["compare", "a", 50, 0]]))
        text, count, _compared = self.run_page(script, suppliers=self.suppliers(entries=[], count=0, checked=None, vendors=[], without=None))
        self.assertEqual(count, 1)
        self.assertIn("BillCraft compares the suppliers now.", text)
        for state, part, sections in (("off", "Sync vendors with the ERP", 1), ("limited", "You need the right", 1), ("hidden", "", 0)):
            text, count, compared = self.run_page(script, suppliers={"state": state})
            self.assertIn(part, text)
            self.assertEqual((count, compared), (sections, []))

    def test_the_page_says_what_is_missing(self):
        def text(connection="active", state="unknown", **uploads):
            return self.run_page("""
                await billcraftPage.mount(root, erp).refresh();
                return [root.textContent, $$("input").length];
            """, {**STATE, "connection": {**STATE["connection"], "state": connection, "problem": "credential"},
                  "overview": {"state": state, "received": None, "sections": []}, "uploads": {**STATE["uploads"], **uploads}})
        found, inputs = text("never", possible=False)
        self.assertIn("BillCraft has not connected yet", found)
        self.assertIn("does not accept uploads", found)
        self.assertEqual(inputs, 0)
        found, inputs = text("away", "off")
        self.assertIn("BillCraft is not connected right now", found)
        self.assertIn("rejected the credential", found)
        self.assertIn("Files wait in Example ERP", found)
        self.assertIn("Show open work in the ERP", found)
        self.assertEqual(inputs, 1)
        found, inputs = text(allowed=False)
        self.assertIn("Update BillCraft", found)
        self.assertNotIn("rejected the credential", found)
        self.assertEqual(inputs, 0)

    def test_failures_keep_what_is_shown(self):
        found = self.run_page("""
            const page = billcraftPage.mount(root, erp);
            await page.refresh();
            const failing = billcraftPage.mount(root, { ...erp, load: async () => { throw new Error("No access."); } });
            await failing.refresh();
            const nothing = root.textContent;
            let works = true;
            const sometimes = billcraftPage.mount(root, { ...erp, load: async () => { if (!works) throw new Error(""); return state; },
                upload: async () => { throw new Error("Only PDF files are possible."); } });
            await sometimes.refresh();
            works = false;
            const transfer = new DataTransfer();
            transfer.items.add(new File(["x"], "a.txt"));
            $(".bc-drop").dispatchEvent(new DragEvent("drop", { dataTransfer: transfer }));
            await wait();
            return [nothing, root.textContent, $$("a.bc-row").length];
        """)
        self.assertEqual(found[0], "No access. Try again")
        self.assertIn("The connection to Example ERP was interrupted.", found[1])
        self.assertIn("a.txtOnly PDF files are possible.Not sent", found[1])
        self.assertEqual(found[2], 5)

    def test_another_company_shows_nothing_of_the_first(self):
        found = self.run_page("""
            let answer;
            const page = billcraftPage.mount(root, { ...erp, load: (company) => company === "b"
                ? new Promise((done, fail) => { answer = { done, fail }; }) : Promise.resolve(state) });
            const choose = (id) => { $("select").focus(); $("select").value = id; $("select").dispatchEvent(new Event("change")); };
            const shown = () => [$("select")?.value, $$("a.bc-row, input, .bc-chip").length, document.activeElement.dataset.key];
            await page.refresh();
            choose("b");
            const loading = shown();
            answer.fail(new Error("")); await wait();
            const failed = shown();
            $('[data-key="again"]').click(); answer.done({ ...state, company: "b" }); await wait();
            const loaded = [$("select").value, $$("input").length];
            choose("a"); await wait();
            choose("b"); answer.fail(Object.assign(new Error("No access."), { refused: true })); await wait();
            const refused = root.textContent;
            $("button").click(); await wait();
            return { loading, failed, loaded, refused, after: $("select").value };
        """)
        self.assertEqual(found, {"loading": ["b", 0, "company"], "failed": ["b", 0, "company"], "loaded": ["b", 1],
                                 "refused": "No access. Try again", "after": "a"})

    def test_a_refused_repetition_is_visible(self):
        found = self.run_page("""
            const page = billcraftPage.mount(root, { ...erp, retry: async () => { throw new Error("The file is missing."); } });
            await page.refresh();
            const button = $('[data-key="retry/u1"]');
            button.focus(); button.click();
            await wait();
            const shown = [$(".bc-recent .bc-main").textContent, document.activeElement.dataset.key];
            // The ERP has finished it after all.
            Object.assign(state.uploads.recent[0], { at: "2026-12-31T09:05:00Z", text: "Rejected." });
            await page.refresh();
            return [...shown, $(".bc-recent .bc-main").textContent];
        """)
        self.assertEqual(found, ["old.pdfThe file is missing.", "retry/u1", "old.pdfRejected."])

    def test_a_booking_is_only_matched_after_the_amounts_were_confirmed(self):
        found = self.run_page("""
            const page = billcraftPage.mount(root, erp);
            await page.refresh(); await wait();
            const click = async (key) => { const node = $(`[data-key="${key}"]`); node.focus(); node.click(); await wait(); };
            const before = [$(".bc-bank .bc-count").textContent, $$(".bc-bank .bc-chip").map((node) => node.textContent), $$("b").length];
            await click("booking/b1");
            const boxes = $$(".bc-pick input").map((node) => node.checked);
            await click("booking/b1/check");
            const plan = $(".bc-choice").textContent, focused = document.activeElement.dataset.key;
            const early = calls.filter(([name]) => name === "match").length;
            // A double click books once.
            const button = $('[data-key="booking/b1/match"]');
            button.click(); button.click();
            await wait();
            page.close();
            return { before, boxes, plan, focused, early, said: $("[role=status]").textContent, rows: $$(".bc-bank li").length,
                calls: calls.filter(([name]) => name !== "load") };
        """, bank=BANK)
        self.assertEqual(found["before"], ["2", ["Suggestion", "No open invoice fits"], 0])
        self.assertEqual(found["boxes"], [True, False])
        for text in ("€90.00 goes to: Energy", "R-1€90.00Paid in full", "€10.00 of the booking stays open.", "Books on Dec 11, 2026."):
            self.assertIn(text, found["plan"])
        self.assertEqual((found["focused"], found["early"], found["rows"]), ("booking/b1/match", 0, 1))
        self.assertEqual(found["said"], "Energy, €90.00 was matched.")
        self.assertEqual(found["calls"], [["bank", "a", 50], ["prepare", "b1", ["i1"]], ["match", "a", "b1", ["i1"], "t"], ["bank", "a", 50]])

    def test_a_refused_match_has_to_be_checked_again(self):
        found = self.run_page("""
            erp.bank.match = async () => { throw new Error("It has changed."); };
            const page = billcraftPage.mount(root, erp);
            await page.refresh(); await wait();
            for (const step of ["", "/check", "/match"]) { $(`[data-key="booking/b1${step}"]`).click(); await wait(); }
            const text = $(".bc-choice").textContent, again = !!$('[data-key="booking/b1/check"]');
            $("select").value = "b"; $("select").dispatchEvent(new Event("change"));
            const other = [$$(".bc-choice").length, $$(".bc-bank li").length];
            await wait();
            page.close();
            return [text.includes("It has changed."), again, other, $$(".bc-choice").length];
        """, bank=BANK)
        self.assertEqual(found, [True, True, [0, 0], 0])

    def test_a_match_is_only_undone_after_a_question(self):
        found = self.run_page("""
            const page = billcraftPage.mount(root, erp);
            await page.refresh(); await wait();
            $('[data-key="undo/m1"]').click(); await wait();
            const asked = [$(".bc-matched .bc-choice").textContent, document.activeElement.dataset.key, calls.some(([name]) => name === "undo")];
            $('[data-key="undo/m1/yes"]').click(); await wait();
            page.close();
            return [asked, calls.filter(([name]) => name === "undo"), $(".bc-matched").textContent, $("[role=status]").textContent];
        """, bank=BANK)
        self.assertEqual(found, [["Cancels it.Undo matchKeep match", "undo/m1/no", False], [["undo", "a", "m1"]], "",
                                 "The match with W-1 was undone."])

    def test_bookings_without_rights_or_with_another_screen(self):
        script = """
            const opened = [];
            erp.bank.openScreen = async (...given) => { opened.push(given); };
            const page = billcraftPage.mount(root, erp);
            await page.refresh(); await wait();
            $('[data-key="booking/b1"]')?.click(); await wait();
            $('[data-key="booking/b1/screen"]')?.click(); await wait();
            page.close();
            return [$(".bc-bank").textContent.includes("You need more accounting rights"), $$(".bc-pick input").length,
                !!$('[data-key="booking/b1/check"]'), opened, $$(".bc-bank section, .bc-matched section").length];
        """
        self.assertEqual(self.run_page(script, bank={**BANK, "allowed": False}), [True, 0, False, [], 2])
        self.assertEqual(self.run_page(script, bank={**BANK, "screen": True}), [False, 0, False, [["a", "b1"]], 2])
        self.assertEqual(self.run_page(script, bank={"state": "hidden"}), [False, 0, False, [], 0])

    def test_a_booking_with_a_waiting_payment_and_an_invoice_that_somebody_else_pays(self):
        bank = {**BANK, "bookings": [{**BOOKING, "payments": ["<b>PAY-1</b>"], "chosen": [], "candidates": [
            INVOICE, {**INVOICE, "id": "i2"}, {**INVOICE, "id": "i3", "payable": False, "held": True}]}]}
        found = self.run_page("""
            const page = billcraftPage.mount(root, erp);
            await page.refresh(); await wait();
            const text = $(".bc-bank").textContent;
            $('[data-key="booking/b1"]').click();
            for (const id of ["i1", "i2"]) $(`[data-key="invoice/b1/${id}"]`).click();
            const held = $(".bc-choice").textContent.includes("On hold in");
            bank.bookings[0].candidates.shift();
            await page.refresh(); await wait();
            $('[data-key="booking/b1/check"]').click(); await wait();
            page.close();
            return [text.includes("<b>PAY-1</b> has the same amount"), text.includes("Payment exists"), held, calls.filter(([name]) => name === "prepare")];
        """, bank=bank)
        self.assertEqual(found, [True, True, True, [["prepare", "b1", ["i2"]]]])

    def test_a_credit_note_is_only_assigned_after_the_amounts_were_confirmed(self):
        found = self.run_page("""
            const page = billcraftPage.mount(root, erp);
            await page.refresh(); await wait();
            const click = async (key) => { const node = $(`[data-key="${key}"]`); node.focus(); node.click(); await wait(); };
            const before = [$(".bc-credits .bc-count").textContent, $$(".bc-credits .bc-chip").map((node) => node.textContent), $$("b").length,
                $(".bc-credits").textContent.includes("it reduces invoice R-9"), !!$('[data-key="credit/n2"]')];
            await click("credit/n1");
            const boxes = $$(".bc-credits input[type=checkbox]").map((node) => node.checked), first = $('[data-key="credit/n1/i1/amount"]').value;
            await click("credit/n1/i2");
            // 30 - 20.10, without the error of a binary number.
            const rest = $('[data-key="credit/n1/i2/amount"]').value;
            const type = (value) => { const node = $('[data-key="credit/n1/i2/amount"]'); node.value = value; node.dispatchEvent(new Event("input")); };
            type(""); await click("credit/n1/check");
            const empty = $(".bc-choice").textContent.includes("Enter an amount for each chosen invoice.");
            type("5.05"); await click("credit/n1/check");
            const plan = $(".bc-choice").textContent, focused = document.activeElement.dataset.key, early = calls.some(([name]) => name === "assign");
            // A double click books once.
            const button = $('[data-key="credit/n1/assign"]');
            button.click(); button.click();
            await wait();
            page.close();
            return { before, boxes, first, rest, empty, plan, focused, early, said: $("[role=status]").textContent, calls: calls.filter(([name]) => name !== "load") };
        """, credits=CREDITS, bank=BANK)
        self.assertEqual(found["before"], ["2", ["Suggestion", "Draft"], 0, True, False])
        self.assertEqual((found["boxes"], found["first"], found["rest"], found["empty"]), ([True, False], "20.10", "9.90", True))
        for text in ("€25.15 of this credit note goes to:", "R-1€20.10Settled in full", "€4.85 of the credit note stays open.", "Books it."):
            self.assertIn(text, found["plan"])
        self.assertEqual((found["focused"], found["early"], found["said"]), ("credit/n1/assign", False, "Energy, €25.15 was assigned."))
        shares = [{"id": "i1", "amount": "20.10"}, {"id": "i2", "amount": "5.05"}]
        self.assertEqual(found["calls"], [["bank", "a", 50], ["credits", "a", 50, 10], ["prepare", "n1", shares], ["assign", "a", "n1", shares, "t"],
                                          ["credits", "a", 50, 10], ["bank", "a", 50]])

    def test_a_refused_assignment_has_to_be_checked_again(self):
        found = self.run_page("""
            erp.credits.assign = async () => { throw new Error("It has changed."); };
            const page = billcraftPage.mount(root, erp);
            await page.refresh(); await wait();
            for (const step of ["", "/check", "/assign"]) { $(`[data-key="credit/n1${step}"]`).click(); await wait(); }
            const text = $(".bc-choice").textContent, again = !!$('[data-key="credit/n1/check"]');
            $("select").value = "b"; $("select").dispatchEvent(new Event("change"));
            const other = [$$(".bc-choice").length, $$(".bc-credits li, .bc-assigned li").length];
            await wait();
            page.close();
            return [text.includes("It has changed."), again, other, $$(".bc-choice").length];
        """, credits=CREDITS)
        self.assertEqual(found, [True, True, [0, 0], 0])

    def test_an_assignment_is_only_undone_after_a_question(self):
        found = self.run_page("""
            const page = billcraftPage.mount(root, erp);
            await page.refresh(); await wait();
            const text = $(".bc-assigned").textContent, buttons = $$(".bc-assigned button").length;
            $('[data-key="assigned/a1"]').click(); await wait();
            const asked = [$(".bc-assigned .bc-choice").textContent, document.activeElement.dataset.key, calls.some(([name]) => name === "undo")];
            $('[data-key="assigned/a1/yes"]').click(); await wait();
            page.close();
            return [text.includes("To undo this, cancel the credit note there."), buttons, asked, calls.filter(([name]) => name === "undo"),
                $(".bc-assigned").textContent, $("[role=status]").textContent];
        """, credits=CREDITS)
        self.assertEqual(found, [True, 1, ["Cancels it.Undo assignmentKeep assignment", "assigned/a1/no", False], [["undo", "a", "a1"]], "",
                                 "The assignment of C-8 was undone."])

    def test_credit_notes_without_rights_or_with_a_refund(self):
        script = """
            const page = billcraftPage.mount(root, erp);
            await page.refresh(); await wait();
            $('[data-key="credit/n1"]')?.click(); await wait();
            const text = $(".bc-credits").textContent;
            page.close();
            return [$(".bc-credits .bc-chip")?.textContent, text.includes("You need more accounting rights"), $$(".bc-credits input").length,
                !!$('[data-key="credit/n1/check"]'), $('[data-key="credit/n1/refund/r1"]')?.getAttribute("href"),
                text.includes("Several invoices of this supplier have the number R-1.")];
        """
        self.assertEqual(self.run_page(script, credits={**CREDITS, "allowed": False}), ["Suggestion", True, 0, False, None, False])
        self.assertEqual(self.run_page(script, credits={"state": "hidden"}), [None, False, 0, False, None, False])
        refund = {"id": "r1", "date": "2026-12-11", "title": "Energy", "open": EUROS}
        note = {**NOTE, "named": "several", "chosen": [], "refunds": [refund]}
        self.assertEqual(self.run_page(script, credits={**CREDITS, "notes": [note]}), ["Refund?", False, 2, True, "/booking/r1", True])

    def test_an_invoice_that_somebody_else_pays_is_no_longer_picked(self):
        found = self.run_page("""
            const page = billcraftPage.mount(root, erp);
            await page.refresh(); await wait();
            $('[data-key="credit/n1"]').click(); $('[data-key="credit/n1/i2"]').click();
            const amount = $('[data-key="credit/n1/i2/amount"]');
            amount.value = "7"; amount.dispatchEvent(new Event("input"));
            credits.notes[0].candidates.shift();
            await page.refresh(); await wait();
            $('[data-key="credit/n1/check"]').click(); await wait();
            page.close();
            return calls.filter(([name]) => name === "prepare");
        """, credits=CREDITS)
        self.assertEqual(found, [["prepare", "n1", [{"id": "i2", "amount": "7"}]]])


if __name__ == "__main__":
    unittest.main()
