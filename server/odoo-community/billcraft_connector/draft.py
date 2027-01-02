"""Checks a draft request and converts its dates and amounts."""
import re
from datetime import date
from decimal import Decimal

from werkzeug.exceptions import BadRequest

# Odoo calculates with floats, which hold 15 digits exactly. The comparison with the stored total
# rejects a longer amount that does not survive.
AMOUNT = re.compile(r"-?[0-9]{1,15}(\.[0-9]{1,12})?")
RATE = re.compile(r"[0-9]{1,3}(\.[0-9]{1,12})?")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
MAX_ID = 255


def text(value, name, limit=MAX_ID):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise BadRequest(f"{name} is missing or invalid.")
    return value


def parse(data, kind="invoice", shares=()):
    currency = text(data["total"]["currency"], "currency", 3)

    def amount(value):
        if value["currency"] != currency:
            raise BadRequest("All amounts must have the currency of the total.")
        if not AMOUNT.fullmatch(value["amount"]):
            raise BadRequest("An amount is not a decimal string, or has too many digits for Odoo.")
        return Decimal(value["amount"])

    total = amount(data["total"])
    if total < 0:
        raise BadRequest("total must not be negative.")
    if not re.fullmatch(r"[0-9a-f]{64}", data["document_sha256"]):
        raise BadRequest("document_sha256 is invalid.")
    period = optional(_period, data["service_period"])
    if period and period["from"] > period["through"]:
        raise BadRequest("service_period ends before it starts.")
    taxes = [{"rate": optional(_rate, tax["rate"]), "taxable": optional(amount, tax["taxable"]),
              "amount": optional(amount, tax["amount"])} for tax in data["taxes"]]
    shares = [{"tag": text(share["tag"], "tag"), "percent": Decimal(_rate(share["percent"])),
               "total": amount(share["total"]), "taxes": [optional(amount, tax) for tax in share["taxes"]]}
              for share in shares]
    if shares:
        parts = zip(*([share["percent"], share["total"], *share["taxes"]] for share in shares), strict=True)
        whole = [Decimal(100), total, *(tax["amount"] for tax in taxes)]
        if [None if None in part else sum(part) for part in parts] != whole:
            raise BadRequest("The shares do not add up to the invoice.")
    return {
        "document": text(data["document"], "document"),
        "expected": optional(
            lambda value: {name: text(value[name], name) for name in ("id", "revision")}, data["expected"]),
        "vendor": text(data["vendor"], "vendor"),
        "tags": {text(tag, "tag") for tag in data["tags"]},
        "invoice_number": text(data["invoice_number"], "invoice_number"),
        "invoice_date": _date(data["invoice_date"]),
        "posting_date": optional(_date, data["posting_date"]),
        "due_date": optional(_date, data["due_date"]),
        "service_period": period,
        "currency": currency,
        "total": total,
        "subtotal": optional(amount, data["subtotal"]),
        "taxes": taxes,
        "shares": shares,
        "payment": optional(_payment, data["payment"]),
        "credited_invoice": None if kind == "invoice" else optional(
            lambda number: text(number, "credited_invoice"), data["credited_invoice"]),
    }


def optional(convert, value):
    return None if value is None else convert(value)


def _date(value):
    if not DATE.fullmatch(value):
        raise BadRequest("A date is not in the form YYYY-MM-DD.")
    return date.fromisoformat(value)


def _period(value):
    return {name: _date(value[name]) for name in ("from", "through")}


def _payment(value):
    return {name: optional(lambda found, name=name: text(found, name, 10_000), value[name])
            for name in ("payee", "iban", "bic", "reference", "remittance")}


def _rate(value):
    if not RATE.fullmatch(value):
        raise BadRequest("A tax rate is not a decimal string.")
    return value
