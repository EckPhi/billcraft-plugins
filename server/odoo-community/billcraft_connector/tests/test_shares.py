"""Bills that are divided among analytic accounts."""
from odoo import Command
from odoo.tests import HttpCase, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

# Not the class itself, because Odoo would run its tests again.
from . import test_connector


@tagged("post_install", "-at_install")
class TestShares(AccountTestInvoicingCommon, HttpCase):
    for _name in ("_user", "_key", "_tax", "new"):
        locals()[_name] = test_connector.TestConnector.__dict__[_name]
    for _name in ("call", "money", "draft", "taxed", "send", "create_bill", "read"):
        locals()[_name] = getattr(test_connector.TestConnector, _name)
    del _name

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.count = 0
        cls.company = cls.env.company
        cls.key = cls._key(cls._user("billcraft", "billcraft_connector.group_connector"))
        cls.vendor = cls.env["res.partner"].create({"name": "Müller & Co", "is_company": True})
        cls.tax = cls._tax(20)
        plans = cls.env["account.analytic.plan"].create([{"name": "Buildings"}, {"name": "Projects"}])
        cls.house_a, cls.house_b, cls.project = cls.env["account.analytic.account"].create([
            {"name": name, "plan_id": plan.id}
            for name, plan in (("House A", plans[0]), ("House B", plans[0]), ("Project", plans[1]))])

    def divide(self, *parts, tags=(), status=200, **changes):
        """Each part has an account, a percentage, a total and the taxes."""
        currency = changes.get("total", self.money("0"))["currency"]
        shares = [{"tag": str(account.id), "percent": percent, "total": self.money(total, currency),
                   "taxes": [self.money(tax, currency) for tax in taxes]} for account, percent, total, *taxes in parts]
        draft = self.draft(**{"kind": "invoice", "credited_invoice": None, "shares": shares,
                              "tags": [str(tag.id) for tag in tags], **changes})
        return draft, self.send(draft, name="divided_invoice", status=status)

    def update(self, draft, bill, *parts, **changes):
        expected = {"id": str(bill.id), "revision": self.read(bill)["revision"]}
        return self.divide(*parts, **{**{name: draft[name] for name in ("document", "invoice_number", "total", "subtotal", "taxes")},
                                      "expected": expected, **changes})

    def totals(self, bill):
        return {int(share["tag"]): share["total"]["amount"] for share in self.read(bill)["shares"]}

    def analytic(self, bill):
        """The posted net amounts on each account. Costs are negative in Odoo."""
        return self.amounts(bill.invoice_line_ids)

    def amounts(self, lines):
        column = self.house_a.plan_id._column_name()
        return {line[column].id: line.amount for line in lines.analytic_line_ids}

    def test_the_parts_are_posted_with_their_exact_amounts(self):
        a, b = self.house_a.id, self.house_b.id
        for kind, sign in (("invoice", -1), ("credit_note", 1)):
            # Odoo would calculate 1665.00 and 8335.00 from the percentages.
            _, bill = self.divide((self.house_a, "16.65", "1664.60"), (self.house_b, "83.35", "8335.40"),
                                  total=self.money("10000.00"), kind=kind)
            line = bill.invoice_line_ids
            self.assertEqual(line.analytic_distribution, {str(a): 16.65, str(b): 83.35})
            bill.action_post()
            self.assertEqual(self.analytic(bill), {a: sign * 1664.60, b: sign * 8335.40})
            self.assertEqual(self.totals(bill), {a: "1664.60", b: "8335.40"})
            # A person can post it again.
            bill.button_draft()
            bill.action_post()
            self.assertEqual(self.analytic(bill), {a: sign * 1664.60, b: sign * 8335.40})

    def test_a_taxed_bill_posts_the_net_amounts(self):
        a, b = self.house_a.id, self.house_b.id
        draft, bill = self.divide((self.house_a, "60", "72.06", "12.01"), (self.house_b, "40", "48.04", "8.01"), **self.taxed())
        self.assertEqual(bill.invoice_line_ids.tax_ids, self.tax)
        bill.action_post()
        self.assertEqual(self.analytic(bill), {a: -60.05, b: -40.03})
        # This tax is a part of the costs, so Odoo divides it too.
        self.assertEqual(self.amounts(bill.line_ids.filtered("tax_line_id")), {a: -12.01, b: -8.01})
        self.assertEqual(self.totals(bill), {a: "72.06", b: "48.04"})
        # Later, somebody moves the costs of the posted bill.
        bill.invoice_line_ids.analytic_distribution = {str(a): 50, str(b): 50}
        self.assertEqual(self.analytic(bill), {a: -50.04, b: -50.04})
        self.assertEqual(self.totals(bill), {a: "60.05", b: "60.05"})

    def test_other_percentages_with_the_same_totals_are_written(self):
        a, b = self.house_a.id, self.house_b.id
        draft, bill = self.divide((self.house_a, "40", "2.02", "0.34"), (self.house_b, "60", "3.04", "0.50"),
                                  **self.taxed(net="4.22", amount="0.84", total="5.06"))
        self.update(draft, bill, (self.house_a, "39.92", "2.02", "0.34"), (self.house_b, "60.08", "3.04", "0.50"))
        self.assertEqual(bill.invoice_line_ids.analytic_distribution, {str(a): 39.92, str(b): 60.08})
        bill.action_post()
        self.assertEqual(self.analytic(bill), {a: -1.68, b: -2.54})

    def test_a_foreign_bill_is_divided_in_both_currencies(self):
        eur = self.env.ref("base.EUR")
        eur.active = True
        self.env["res.currency.rate"].create(
            {"currency_id": eur.id, "company_id": self.company.id, "name": "2026-12-01", "rate": 0.9})
        _, bill = self.divide((self.house_a, "33.33", "33.33"), (self.house_b, "66.67", "66.67"), total=self.money("100.00", "EUR"))
        bill.action_post()
        amounts = self.analytic(bill)
        self.assertAlmostEqual(sum(amounts.values()), -bill.invoice_line_ids.balance)
        self.assertAlmostEqual(amounts[self.house_a.id], -37.03)
        self.assertEqual(self.totals(bill)[self.house_a.id], "33.33")

    def test_other_tags_hold_for_all_parts(self):
        a, b, project = self.house_a.id, self.house_b.id, self.project.id
        _, bill = self.divide((self.house_a, "50", "60.05"), (self.house_b, "50", "60.05"), tags=[self.project])
        self.assertEqual(bill.invoice_line_ids.analytic_distribution, {f"{a},{project}": 50, f"{b},{project}": 50})
        found = self.read(bill)
        self.assertEqual(found["tags"], [str(a), str(b), str(project)])
        self.assertEqual(self.totals(bill), {a: "60.05", b: "60.05"})
        bill.action_post()
        columns = self.project.plan_id._column_name()
        self.assertEqual(sum(bill.line_ids.analytic_line_ids.filtered(columns).mapped("amount")), -120.10)
        self.divide((self.house_a, "50", "60.05"), (self.project, "50", "60.05"), status=400)
        self.divide((self.house_a, "50", "60.05"), (self.project, "50", "60.05"), tags=[self.house_b], status=400)

    def test_edits_are_reported_and_split_lines_kept(self):
        a, b = self.house_a.id, self.house_b.id
        half = (self.house_a, "50", "60.05"), (self.house_b, "50", "60.05")
        draft, bill = self.divide(*half)
        before = self.read(bill)["revision"]
        bill.invoice_line_ids.analytic_distribution = {str(a): 70, str(b): 30}
        self.assertNotEqual(self.read(bill)["revision"], before)
        self.assertEqual(self.totals(bill), {a: "84.07", b: "36.03"})
        # After a decision in BillCraft, its shares replace those of the person.
        _, same = self.update(draft, bill, *half)
        self.assertEqual((same, self.totals(bill)), (bill, {a: "60.05", b: "60.05"}))
        line = bill.invoice_line_ids
        bill.write({"invoice_line_ids": [
            Command.update(line.id, {"price_unit": 60.05, "analytic_distribution": {str(a): 100}}),
            Command.create({"name": "House B", "price_unit": 60.05, "tax_ids": [], "analytic_distribution": {str(b): 100}})]})
        self.assertEqual(self.totals(bill), {a: "60.05", b: "60.05"})
        self.update(draft, bill, *half, due_date="2026-12-20")
        self.assertEqual(len(bill.invoice_line_ids), 2)
        self.update(draft, bill, (self.house_a, "60", "72.06"), (self.house_b, "40", "48.04"), status=409)
        bill.action_post()
        self.assertEqual(self.analytic(bill), {a: -60.05, b: -60.05})

    def test_a_copy_has_no_reviewed_amounts(self):
        _, bill = self.divide((self.house_a, "50", "60.05"), (self.house_b, "50", "60.05"))
        copy = bill.copy()
        self.assertFalse(copy.billcraft_shares)
        self.assertEqual(copy.invoice_line_ids.analytic_distribution, bill.invoice_line_ids.analytic_distribution)
        self.assertNotIn("shares", self.read(copy))
