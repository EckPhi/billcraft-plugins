"""Vendors and tag targets."""
from werkzeug.exceptions import BadRequest

from odoo.http import request

MODELS = {"vendor": "res.partner", "tag_target": "account.analytic.account", "bank_account": "account.journal"}


def domain(env, kind):
    """The company's own records and the shared ones."""
    if kind not in MODELS:
        raise BadRequest("Unknown kind.")
    found = [*env[MODELS[kind]]._check_company_domain(env.company)]
    if kind == "bank_account":
        return [("company_id", "=", env.company.id), ("type", "=", "bank")]
    if kind == "vendor":
        # Odoo's commercial partners. The contacts and addresses of a company are not vendors.
        found += ["|", ("is_company", "=", True), ("parent_id", "=", False)]
    return found


def number(text):
    """The database ID, or 0 if no record can have this ID."""
    valid = isinstance(text, str) and text.isascii() and text.isdigit() and len(text) <= 10 and text[0] != "0"
    return int(text) if valid and int(text) < 2**31 else 0


def find(env, kind, ids):
    return env[MODELS[kind]].search([("id", "in", [number(text) for text in ids]), *domain(env, kind)])


def closeness(text, record):
    """Sorts equal values first, then those that start with the text, and then by label."""
    values = [(record.name or record.display_name or "").casefold()]
    if record._name == "res.partner":
        values.append((record.vat or "").casefold())
    text = text.casefold()
    return text not in values, not any(value.startswith(text) for value in values), values[0]


def url(record):
    """A link on the address that BillCraft uses, or None without HTTPS."""
    root = request.httprequest.url_root
    if root.startswith("https://"):
        return f"{root}mail/view?model={record._name}&res_id={record.id}"
    return None


def describe(record):
    if record._name == "res.partner":
        details = [record.vat, record.city]
    elif record._name == "account.journal":
        details = [record.code, record.currency_id.name or record.company_id.currency_id.name]
    else:
        details = [record.plan_id.name, record.code]
    return {
        "id": str(record.id),
        "label": record.name or record.display_name,
        "detail": ", ".join(filter(None, details)) or None,
        "url": url(record),
    }
