"""The BillCraft page that both ERP modules contain, and what they accept for it."""
import html
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

SERVER = Path(__file__).resolve().parents[1] / "server"
ERPNEXT, ODOO = SERVER / "erpnext/billcraft_connector", SERVER / "odoo-community/billcraft_connector"
PAGE = ERPNEXT / "billcraft_connector/page/billcraft"
spec = importlib.util.spec_from_file_location("erp_overview", ERPNEXT / "overview.py")
overview = importlib.util.module_from_spec(spec)
spec.loader.exec_module(overview)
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


class SharedFileTests(unittest.TestCase):
    def test_both_modules_have_the_same_files(self):
        static = ODOO / "static/src/page"
        for one, other in ((ERPNEXT / "overview.py", ODOO / "overview.py"), (PAGE / "shared.js", static / "shared.js"),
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


@unittest.skipUnless(BROWSER, "needs Chrome or Chromium")
class PageTests(unittest.TestCase):
    """Each test runs a script on the page. It returns what to compare."""

    def run_page(self, script, state=STATE, bank=None):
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


if __name__ == "__main__":
    unittest.main()
