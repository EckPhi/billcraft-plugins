"""Which invoice a credit note may belong to, and the amounts that a person enters."""
from decimal import Decimal
import importlib
from pathlib import Path
import sys
import types
import unittest

# A package without its own code, because that needs ERPNext.
sys.modules["erp_files"] = types.ModuleType("erp_files")
sys.modules["erp_files"].__path__ = [str(Path(__file__).resolve().parents[1] / "server/erpnext/billcraft_connector")]
assignments = importlib.import_module("erp_files.assignments")

NOTE = {"id": "n1", "number": "C-1", "vendor": "v1", "vendor_name": "Energy", "credited": "R-1", "open": Decimal("30"), "currency": "EUR",
        "refunds": [], "payments": [], "numbers": ["C-1000"], "references": [], "ibans": [], "held": False, "due": None, "date": None}


def invoice(id, **changes):
    return {"id": id, "number": id, "date": None, "due": "2026-12-15", "open": Decimal("100"), "obstacle": None, **changes}


class SuggestionTests(unittest.TestCase):
    def suggest(self, matches, *invoices, **changes):
        found = assignments.suggest({**NOTE, **changes}, matches, invoices)
        return found["named"], found["chosen"]

    def test_only_one_open_invoice_with_the_number_is_chosen(self):
        first, second = invoice("a"), invoice("b")
        one, two = ("a", Decimal(100)), ("b", Decimal(100))
        self.assertEqual(self.suggest([one], first, second), ("open", ["a"]))
        self.assertEqual(self.suggest([one, two], first, second), ("several", []))
        self.assertEqual(self.suggest([], first), ("unknown", []))
        self.assertEqual(self.suggest([], first, credited=None), (None, []))
        self.assertEqual(self.suggest([("a", Decimal(0))], second), ("paid", []))
        self.assertEqual(self.suggest([one], second), ("hidden", []))
        self.assertEqual(self.suggest([one], {**first, "obstacle": "held"}), ("blocked", []))
        self.assertEqual(self.suggest([one], first, refunds=[1]), ("open", []))
        self.assertEqual(self.suggest([one], first, payments=["P"]), ("open", []))

    def test_the_named_one_is_first_and_never_hidden(self):
        rows = [invoice(f"i{number:02}", due=None if number == 0 else f"2026-11-{number % 28 + 1:02}") for number in range(60)]
        found = assignments.suggest(NOTE, [("i00", Decimal(100))], rows)
        self.assertEqual((found["candidates"][0]["id"], len(found["candidates"]), found["hidden"]), ("i00", 50, 10))
        self.assertEqual([row["named"] for row in found["candidates"][:2]], [True, False])

    def test_a_refund_needs_two_signs(self):
        booking = {"id": "b", "date": "2026-12-11", "text": "", "vendor": None, "counterparty": None, "iban": None, "currency": "EUR", "open": Decimal("30")}
        for changes, expected in (({}, False), ({"counterparty": "Energy GmbH"}, True), ({"text": "Refund C-1000"}, True),
                                  ({"vendor": "v1", "open": Decimal("29")}, False), ({"vendor": "v1", "text": "C-1000", "open": Decimal("29")}, True),
                                  ({"counterparty": "Energy", "currency": "USD"}, False)):
            self.assertEqual("n1" in assignments.refunds([NOTE], [{**booking, **changes}]), expected, changes)


class AmountTests(unittest.TestCase):
    def test_only_amounts_with_the_digits_of_the_currency(self):
        self.assertEqual(assignments.shares('[{"id": "b", "amount": "1.50"}, {"id": "a", "amount": "2"}]', 2), {"a": Decimal(2), "b": Decimal("1.5")})
        self.assertEqual(assignments.shares([{"id": "a", "amount": "1.500"}], 2), {"a": Decimal("1.5")})
        for given in ([], {}, None, "1", [1], [{}], [{"id": "a", "amount": 1}], [{"id": 1, "amount": "1"}], [{"id": "a", "amount": "1"}] * 2,
                      *([{"id": "a", "amount": amount}] for amount in ("0", "-1", "1.001", "+1", "1e2", "NaN", "1,5", " 1", "١"))):
            with self.assertRaises(ValueError, msg=given):
                assignments.shares(given, 2)
        with self.assertRaises(ValueError):
            assignments.shares([{"id": "a", "amount": "1.5"}], 0)

    def test_the_token_changes_with_everything_that_is_shown(self):
        amounts = {"a": Decimal("10")}
        plan = assignments.plan(NOTE, {"a": invoice("a")}, amounts)
        self.assertEqual((plan["assigned"], plan["rest"]["amount"], plan["invoices"][0]["left"]["amount"]), ({"amount": "10", "currency": "EUR"}, "20", "90"))
        for note, found in (({**NOTE, "open": Decimal(31)}, invoice("a")), (NOTE, invoice("a", open=Decimal(99)))):
            self.assertNotEqual(assignments.plan(note, {"a": found}, amounts)["token"], plan["token"])


if __name__ == "__main__":
    unittest.main()
