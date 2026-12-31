"""Which invoices the BillCraft page of both ERP modules suggests for a bank booking."""
from decimal import Decimal
import importlib.util
from pathlib import Path
import unittest

SERVER = Path(__file__).resolve().parents[1] / "server"
ERPNEXT, ODOO = (SERVER / f"{name}/billcraft_connector/suggestions.py" for name in ("erpnext", "odoo-community"))
spec = importlib.util.spec_from_file_location("erp_suggestions", ERPNEXT)
suggestions = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suggestions)


def invoice(id, number, amount="100", vendor="energy", **values):
    return {"id": id, "vendor": vendor, "vendor_name": f"{vendor} GmbH", "numbers": [number], "references": [], "ibans": [],
            "currency": "EUR", "open": Decimal(amount), "date": "2026-12-01", "due": "2026-12-15", **values}


def booking(text="", amount="100", **values):
    return {"text": text, "date": "2026-12-11", "vendor": None, "counterparty": None, "iban": None, "currency": "EUR", "open": Decimal(amount), **values}


class SuggestionTests(unittest.TestCase):
    def suggest(self, invoices, found):
        result = suggestions.Invoices(invoices).suggest(found)
        return {row["id"]: row["reasons"] for row in result["candidates"]}, result["chosen"]

    def test_both_modules_have_the_same_file(self):
        self.assertEqual(ERPNEXT.read_bytes(), ODOO.read_bytes())

    def test_a_number_counts_as_a_whole(self):
        rows = [invoice("1", "RE-2026/0815", "7")]
        for text in ("RE-2026/0815", "Invoice re 2026 0815, thanks", "RE20260815", "x;RE-2026/0815;y"):
            self.assertEqual(self.suggest(rows, booking(text)), ({"1": ["number"]}, []), text)
        for text in ("RE-2026/08157", "ARE-2026/0815", "RE-2026", "0815", "RE-2026/0815-2"):
            self.assertEqual(self.suggest(rows, booking(text)), ({}, []), text)
        # These appear in many texts by chance.
        for number in ("12", "2026", "Rent", "", None):
            self.assertEqual(self.suggest([invoice("1", number, "7")], booking("Rent 12 2026")), ({}, []), number)

    def test_one_sign_alone_is_not_enough(self):
        energy = booking(counterparty="ENERGY GMBH")
        self.assertEqual(self.suggest([invoice("1", "R-1000")], booking()), ({"1": ["amount"]}, []))
        self.assertEqual(self.suggest([invoice("1", "R-1000", "7")], energy), ({"1": ["vendor"]}, []))
        self.assertEqual(self.suggest([invoice("1", "R-1000")], energy), ({"1": ["vendor", "amount"]}, ["1"]))
        self.assertEqual(self.suggest([invoice("1", "R-1000", "7")], {**energy, "text": "R-1000"}), ({"1": ["number", "vendor"]}, ["1"]))

    def test_a_date_in_the_text_is_no_number(self):
        for text in ("SEPA 2026-12-01", "SEPA 1.12.2026", "SEPA 01.12.26"):
            self.assertEqual(self.suggest([invoice("1", number, "7") for number in ("2026-12", "0112", "1.12")], booking(text)), ({}, []), text)

        for number in ("2026-11-17", "RE-2026-11-17-003"):
            self.assertEqual(self.suggest([invoice("1", number)], booking(f"Invoice {number}")), ({"1": ["number", "amount"]}, ["1"]))

        self.assertEqual(self.suggest([invoice("1", "2026-14", "7")], booking("Card 01.12.2026 14:05")), ({}, []))

    def test_two_numbers_with_a_separator(self):
        rows = [invoice("1", "10001"), invoice("2", "10002", "200")]
        for text in ("RE 10001/10002", "10001-10002", "10001, 10002"):
            self.assertEqual(self.suggest(rows, booking(text, "300", counterparty="energy"))[1], ["1", "2"], text)

    def test_an_invoice_after_the_booking_is_only_chosen_by_its_number(self):
        later = invoice("2", "R-2000", date="2026-12-12")
        energy = booking(counterparty="energy")
        self.assertEqual(self.suggest([later], energy), ({"2": ["vendor", "amount"]}, []))
        self.assertEqual(self.suggest([invoice("1", "R-1000"), later], energy)[1], ["1"])
        self.assertEqual(self.suggest([later], {**energy, "text": "R-2000"})[1], ["2"])

    def test_nothing_is_chosen_if_the_named_invoice_cannot_be_matched(self):
        rows = [invoice("1", "R-1000", currency="USD"), invoice("2", "R-2000")]
        named = booking("R-1000", counterparty="energy")
        self.assertEqual(self.suggest(rows, named)[1], [])
        rows[0] = invoice("1", "R-1000", held=True)
        self.assertEqual(self.suggest(rows, named), ({"2": ["vendor", "amount"], "1": ["number", "vendor", "amount"]}, []))

    def test_more_named_invoices_than_the_page_shows(self):
        rows = [invoice(str(number), f"R-{number}", "10") for number in range(1000, 1024)]
        text = " ".join(f"R-{number}" for number in range(1000, 1024))
        self.assertEqual(self.suggest(rows, booking(text, "240", counterparty="energy"))[1], [])

    def test_nothing_is_chosen_if_several_fit_equally(self):
        rows = [invoice("1", "R-1000"), invoice("2", "R-2000")]
        self.assertEqual(self.suggest(rows, booking(counterparty="energy"))[1], [])
        self.assertEqual(self.suggest(rows, booking("R-2000", counterparty="energy"))[1], ["2"])

    def test_several_named_invoices_are_chosen_if_the_sum_fits(self):
        rows = [invoice("1", "R-1000", "30"), invoice("2", "R-2000", "70"), invoice("3", "R-3000", "70")]
        named = booking("R-1000 R-2000", counterparty="energy")
        self.assertEqual(self.suggest(rows, named)[1], ["1", "2"])
        self.assertEqual(self.suggest(rows, {**named, "open": Decimal(99)})[1], [])
        rows[1]["vendor"] = "water"
        self.assertEqual(self.suggest(rows, {**named, "counterparty": None})[1], [])

    def test_the_iban_tells_whom_the_money_went_to(self):
        rows = [invoice("1", "R-1000", ibans=["AT61 1904 3002 3457 3201"]), invoice("2", "R-2000", vendor="water")]
        found = booking("R-2000", iban="at611904300234573201")
        self.assertEqual(self.suggest(rows, found), ({"1": ["iban", "amount"], "2": ["number", "amount"]}, []))
        self.assertEqual(self.suggest(rows, {**found, "text": ""})[1], ["1"])
        self.assertEqual(self.suggest(rows[1:], {**found, "vendor": "energy"}), ({"2": ["number", "amount"]}, []))

    def test_names_of_banks(self):
        self.assertTrue(suggestions.same_name(*map(suggestions.plain_name, ("MUELLER + SOEHNE", "Müller & Söhne GmbH"))))
        self.assertTrue(suggestions.same_name(*map(suggestions.plain_name, ("Stadtwerke Beispielhausen W", "Stadtwerke Beispielhausen Wasser GmbH"))))
        self.assertFalse(suggestions.same_name(*map(suggestions.plain_name, ("Müller", "Müller Bau GmbH"))))
        self.assertFalse(suggestions.same_name(*map(suggestions.plain_name, ("GmbH", "AG"))))

    def test_another_currency_is_shown_but_never_chosen(self):
        result = suggestions.Invoices([invoice("1", "R-1000", currency="USD")]).suggest(booking("R-1000", counterparty="energy"))
        self.assertEqual((result["candidates"][0]["payable"], result["chosen"]), (False, []))
        self.assertEqual(self.suggest([invoice("1", "R-1000", currency="USD")], booking()), ({}, []))

    def test_only_the_best_are_sent(self):
        rows = [invoice(f"{number:02}", f"R-{number + 1000}") for number in range(30)]
        result = suggestions.Invoices(rows).suggest(booking("R-1029"))
        self.assertEqual((len(result["candidates"]), result["hidden"], result["chosen"]), (20, 10, ["29"]))
        self.assertEqual(result["candidates"][0]["id"], "29")

    def test_the_first_due_is_paid_first(self):
        rows = [invoice("1", "", "30"), invoice("2", "", "50", due="2026-12-01"), invoice("3", "", "5", due=None)]
        self.assertEqual(suggestions.distribute(Decimal(60), rows[:2]), [("2", 50), ("1", 10)])
        self.assertEqual(suggestions.distribute(Decimal(100), rows), [("2", 50), ("1", 30), ("3", 5)])
        self.assertIsNone(suggestions.distribute(Decimal(50), rows[:2]))


if __name__ == "__main__":
    unittest.main()
