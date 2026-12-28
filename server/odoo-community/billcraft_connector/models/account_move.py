import hashlib
import json
from decimal import Decimal

from werkzeug.exceptions import BadRequest, Conflict

from odoo import Command, api, fields, models
from odoo.exceptions import AccessError

from .. import records


def _money(value, currency):
    """An exact amount for a reply, from Odoo's rounded float or a Decimal."""
    # "or 0" avoids a negative zero.
    return {"amount": f"{value or 0:.{currency.decimal_places}f}", "currency": currency.name,
            "scale": currency.decimal_places}


def _exact(value, currency):
    return Decimal(_money(value, currency)["amount"])


class AccountMove(models.Model):
    _inherit = "account.move"

    billcraft_document = fields.Char("BillCraft Document", readonly=True, copy=False)
    billcraft_service_from = fields.Date("Service From", copy=False)
    billcraft_service_through = fields.Date("Service Through", copy=False)
    # Evidence from the reviewed document. Nothing in Odoo pays or books from it.
    billcraft_payment = fields.Json("Reviewed Payment Details", readonly=True, copy=False)
    # Only set if the bill was created without an Odoo tax: {"total", "subtotal", "taxes"}
    billcraft_tax_summary = fields.Json("Reviewed Tax Summary", readonly=True, copy=False)
    billcraft_reviewed = fields.Text("Reviewed Values", compute="_compute_billcraft_reviewed")

    _sql_constraints = [
        ("billcraft_document_unique", "UNIQUE(company_id, billcraft_document)",
         "The company already has a bill for this BillCraft document."),
    ]

    @api.depends("billcraft_payment", "billcraft_tax_summary", "amount_total", "currency_id",
                 "invoice_line_ids.tax_ids")
    def _compute_billcraft_reviewed(self):
        """The evidence as text, so that a person can choose the tax and check the payee."""
        for move in self:
            lines = []
            if summary := move._billcraft_current_summary():
                if summary["subtotal"]:
                    lines.append(self.env._("Subtotal: %s", summary["subtotal"]["amount"]))
                for tax in summary["taxes"]:
                    lines.append(self.env._(
                        "Tax: rate %(rate)s, taxable %(taxable)s, tax %(amount)s", rate=tax["rate"] or "?",
                        taxable=(tax["taxable"] or {}).get("amount", "?"),
                        amount=(tax["amount"] or {}).get("amount", "?")))
            lines += [f"{name}: {value}" for name, value in (move.billcraft_payment or {}).items() if value]
            move.billcraft_reviewed = "\n".join(lines)

    # An API key also opens Odoo's general API, where writing the state would skip the Confirm action.

    @api.model_create_multi
    def create(self, vals_list):
        if any(vals.get("state", "draft") != "draft" for vals in vals_list):
            self._billcraft_refuse_state()
        return super().create(vals_list)

    def write(self, vals):
        if "state" in vals:
            self._billcraft_refuse_state()
        return super().write(vals)

    def _billcraft_refuse_state(self):
        user = self.env.user
        if (not self.env.su and user.has_group("billcraft_connector.group_connector")
                and not user.has_group("account.group_account_invoice")):
            raise AccessError(self.env._("The BillCraft service account can only write draft bills."))

    # Reading

    @api.model
    def _billcraft_domain(self):
        return [("move_type", "=", "in_invoice"), ("company_id", "=", self.env.company.id)]

    def _billcraft_current_summary(self):
        """The reviewed tax summary, unless a person has since changed the total or entered a tax."""
        self.ensure_one()
        summary = self.billcraft_tax_summary
        total = _money(self.amount_total, self.currency_id)
        return summary if summary and summary["total"] == total and not self.invoice_line_ids.tax_ids else None

    def _billcraft_snapshot(self):
        self.ensure_one()
        currency = self.currency_id
        summary = self._billcraft_current_summary() or {
            "subtotal": _money(self.amount_untaxed, currency), "taxes": self._billcraft_taxes()}
        period = None
        if self.billcraft_service_from and self.billcraft_service_through:
            period = {"from": str(self.billcraft_service_from), "through": str(self.billcraft_service_through)}
        values = {
            "id": str(self.id),
            "state": "cancelled" if self.state == "cancel" else self.state,
            "document": self.billcraft_document or None,
            # The bill can name a contact of the vendor.
            "vendor": str(self.commercial_partner_id.id) if self.commercial_partner_id else None,
            "tags": [str(tag) for tag in sorted(self.invoice_line_ids.distribution_analytic_account_ids.ids)],
            "invoice_number": self.ref or None,
            "invoice_date": str(self.invoice_date) if self.invoice_date else None,
            "posting_date": str(self.date) if self.date else None,
            "due_date": str(self.invoice_date_due) if self.invoice_date_due else None,
            "service_period": period,
            "total": _money(self.amount_total, currency),
            "subtotal": summary["subtotal"],
            "taxes": summary["taxes"],
            "payment": self.billcraft_payment or None,
        }
        revision = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
        files = self.env["ir.attachment"].search([
            ("res_model", "=", self._name), ("res_id", "=", self.id), ("billcraft_sha256", "!=", False)], order="id")
        return {
            **values,
            "revision": revision,
            "url": records.url(self),
            "attachments": [{"id": str(file.id), "sha256": file.billcraft_sha256} for file in files],
        }

    def _billcraft_taxes(self):
        """The taxes that Odoo has calculated for the bill."""
        result = []
        for tax in self.invoice_line_ids.tax_ids.flatten_taxes_hierarchy().sorted("id"):
            taxable = sum(self.line_ids.filtered(
                lambda line: tax in line.tax_ids.flatten_taxes_hierarchy()).mapped("amount_currency"))
            amount = sum(self.line_ids.filtered(lambda line: line.tax_line_id == tax).mapped("amount_currency"))
            rate = f"{Decimal(str(tax.amount)).normalize():f}" if tax.amount_type == "percent" else None
            result.append({"rate": rate, "taxable": _money(taxable, self.currency_id),
                           "amount": _money(amount, self.currency_id)})
        return result

    # Writing

    @api.model
    def _billcraft_editable(self, bill_id, document):
        """The draft bill for the document, locked until the transaction ends."""
        bill = self.search([("id", "=", records.number(bill_id)), *self._billcraft_domain()])
        if not bill or bill.billcraft_document != document or bill.state != "draft":
            raise Conflict("There is no draft bill with this ID for the document.")
        bill.check_access("write")
        # SELECT FOR UPDATE would not be enough. A transaction that waited for an upload could not see
        # the new attachment and would store it again. After an UPDATE, PostgreSQL reports a serialization
        # failure instead, and Odoo repeats the waiting request. This one changes no value.
        self.env.cr.execute(
            "UPDATE account_move SET billcraft_document = billcraft_document WHERE id = %s", [bill.id],
            log_exceptions=False)
        return bill

    @api.model
    def _billcraft_save(self, draft):
        expected = draft["expected"]
        if expected:
            bill = self._billcraft_editable(expected["id"], draft["document"])
            if bill._billcraft_snapshot()["revision"] != expected["revision"]:
                raise Conflict("The bill has changed.")
            bill.write(bill._billcraft_values(draft))
        else:
            # The unique constraint also refuses a bill that this account or transaction cannot see.
            if self.search_count([*self._billcraft_domain(), ("billcraft_document", "=", draft["document"])]):
                raise Conflict("The company already has a bill for this document.")
            bill = self.create({
                "move_type": "in_invoice",
                "company_id": self.env.company.id,
                "billcraft_document": draft["document"],
                **self._billcraft_values(draft),
            })
        # Check what the database holds, not what was assigned.
        self.env.flush_all()
        self.env.invalidate_all()
        if _exact(bill.amount_total, bill.currency_id) != draft["total"]:
            raise BadRequest("Odoo would store another total.")
        return bill

    def _billcraft_values(self, draft):
        vendor = records.find(self.env, "vendor", [draft["vendor"]])
        if not vendor:
            raise BadRequest("Unknown vendor.")
        currency = self._billcraft_currency(draft)
        tax = self._billcraft_tax(draft, vendor, currency)
        line = {
            "quantity": 1,
            "discount": 0,
            "price_unit": float(draft["taxes"][0]["taxable"] if tax else draft["total"]),
            # Always set, so that Odoo adds no tax or tag that nobody reviewed.
            "tax_ids": [Command.set(tax.ids)],
            "analytic_distribution": self._billcraft_distribution(draft["tags"]),
        }
        if len(self.invoice_line_ids) == 1:
            # Keeps the account and label that a person may have chosen.
            lines = [Command.update(self.invoice_line_ids.id, line)]
        else:
            lines = [Command.clear(), Command.create(line)]
        # A payment term would replace the reviewed due date.
        term = self.env["account.payment.term"] if draft["due_date"] else vendor.property_supplier_payment_term_id
        period = draft["service_period"] or {"from": False, "through": False}
        values = {
            "partner_id": vendor.id,
            "ref": draft["invoice_number"],
            "invoice_date": draft["invoice_date"],
            # Odoo requires a date.
            "date": draft["posting_date"] or draft["invoice_date"],
            "currency_id": currency.id,
            "invoice_payment_term_id": term.id,
            "invoice_line_ids": lines,
            "billcraft_service_from": period["from"],
            "billcraft_service_through": period["through"],
            "billcraft_payment": draft["payment"] or False,
            "billcraft_tax_summary": not tax and self._billcraft_summary(draft, currency),
        }
        if not term:
            values["invoice_date_due"] = draft["due_date"] or False
        return values

    def _billcraft_currency(self, draft):
        currency = self.env["res.currency"].search([("name", "=", draft["currency"])])
        if not currency:
            raise BadRequest("The currency is not active in Odoo.")
        company = self.env.company
        # Odoo would use a later rate, or 1, if there is none for the date.
        if currency != company.currency_id and not self.env["res.currency.rate"].search_count([
            ("currency_id", "=", currency.id), ("company_id", "in", (False, company.root_id.id)),
            ("name", "<=", draft["invoice_date"]),
        ], limit=1):
            raise BadRequest("Odoo has no exchange rate for the invoice date.")
        amounts = [draft["total"], draft["subtotal"]]
        for tax in draft["taxes"]:
            amounts += [tax["taxable"], tax["amount"]]
        if any(amount is not None and amount != _exact(amount, currency) for amount in amounts):
            raise BadRequest("An amount has more decimal places than the currency.")
        return currency

    def _billcraft_tax(self, draft, vendor, currency):
        """The company's only purchase tax for the reviewed rate, if it gives exactly the reviewed amounts."""
        Tax = self.env["account.tax"]
        if len(draft["taxes"]) != 1:
            return Tax
        reviewed = draft["taxes"][0]
        if None in reviewed.values() or draft["subtotal"] not in (None, reviewed["taxable"]):
            return Tax
        company = self.env.company
        tax = Tax.search([
            *Tax._check_company_domain(company), ("type_tax_use", "=", "purchase"), ("amount_type", "=", "percent"),
            ("amount", "=", float(reviewed["rate"])), ("country_id", "=", company.account_fiscal_country_id.id)])
        if len(tax) != 1:
            return Tax
        # Odoo would use another tax for this vendor.
        position = self.env["account.fiscal.position"]._get_fiscal_position(vendor)
        if position and (position.foreign_vat or position.map_tax(tax) != tax):
            return Tax
        result = tax.compute_all(float(reviewed["taxable"]), currency=currency, partner=vendor)
        untaxed, total = _exact(result["total_excluded"], currency), _exact(result["total_included"], currency)
        agrees = (untaxed, total - untaxed, total) == (reviewed["taxable"], reviewed["amount"], draft["total"])
        return tax if agrees else Tax

    def _billcraft_summary(self, draft, currency):
        def money(value):
            return None if value is None else _money(value, currency)

        return {
            "total": money(draft["total"]),
            "subtotal": money(draft["subtotal"]),
            "taxes": [{"rate": tax["rate"], "taxable": money(tax["taxable"]), "amount": money(tax["amount"])}
                      for tax in draft["taxes"]],
        }

    def _billcraft_distribution(self, tags):
        accounts = records.find(self.env, "tag_target", tags)
        if len(accounts) != len(tags):
            raise BadRequest("Unknown tag.")
        # Each plan distributes the whole amount. Two accounts of one plan would have to share it.
        if len(accounts.root_plan_id) != len(accounts):
            raise BadRequest("Two tags belong to the same analytic plan, and no split between them was reviewed.")
        return {",".join(str(account) for account in sorted(accounts.ids)): 100} if accounts else False

    def _billcraft_attach(self, file_name, content, sha256):
        """Creates the attachment directly. Posting it as a message could start an import into the bill."""
        self.ensure_one()
        Attachment = self.env["ir.attachment"]
        target = {"res_model": self._name, "res_id": self.id, "billcraft_sha256": sha256}
        return Attachment.search([(name, "=", value) for name, value in target.items()]) or Attachment.create({
            **target, "name": file_name, "raw": content, "mimetype": "application/pdf"})
