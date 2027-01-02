import hashlib
import json
from decimal import Decimal

from werkzeug.exceptions import BadRequest, Conflict

from odoo import Command, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .. import records, routing


# The fields of a line that appear in the reply to BillCraft.
CONTENT = {"move_id", "analytic_distribution", "quantity", "price_unit", "discount", "tax_ids", "amount_currency"}
# The kinds of the protocol, and Odoo's types for them.
KINDS = {"invoice": "in_invoice", "credit_note": "in_refund"}


def _money(value, currency):
    """An exact amount for a reply, from Odoo's rounded float or a Decimal."""
    # "or 0" avoids a negative zero.
    return {"amount": f"{value or 0:.{currency.decimal_places}f}", "currency": currency.name,
            "scale": currency.decimal_places}


def _exact(value, currency):
    return Decimal(_money(value, currency)["amount"])


def _is_restricted(env):
    """Whether the user is the service account, without Odoo's own right to post bills."""
    return (not env.su and env.user.has_group("billcraft_connector.group_connector")
            and not env.user.has_group("account.group_account_invoice"))


class AccountMove(models.Model):
    _inherit = "account.move"

    billcraft_document = fields.Char("BillCraft Document", readonly=True, copy=False)
    billcraft_service_from = fields.Date("Service From", copy=False)
    billcraft_service_through = fields.Date("Service Through", copy=False)
    # Tells whether the bill's due date comes from BillCraft or from a person.
    billcraft_due_date = fields.Date("Reviewed Due Date", readonly=True, copy=False)
    # Evidence from the reviewed document. Nothing in Odoo pays or books from it.
    billcraft_payment = fields.Json("Reviewed Payment Details", readonly=True, copy=False)
    # Only set if the bill was created without an Odoo tax: {"vendor", "total", "subtotal", "taxes"}
    billcraft_tax_summary = fields.Json("Reviewed Tax Summary", readonly=True, copy=False)
    # Only a number. Odoo would reconcile a linked bill as soon as someone posts the credit note.
    billcraft_credited_invoice = fields.Char("Credited Bill", copy=False)
    # Only set if the bill is divided among analytic accounts: {"distribution", "total", "parts"}. Odoo rounds
    # the percentages, so the amounts of the parts are kept too.
    billcraft_shares = fields.Json("Reviewed Shares", readonly=True, copy=False)
    billcraft_reviewed = fields.Text("Reviewed Values", compute="_compute_billcraft_reviewed")

    _billcraft_document_unique = models.Constraint(
        "UNIQUE(company_id, billcraft_document)", "The company already has a bill for this BillCraft document.")

    @api.constrains("billcraft_service_from", "billcraft_service_through")
    def _check_billcraft_service_period(self):
        # BillCraft would refuse every reply that contains the bill.
        for move in self:
            start, end = move.billcraft_service_from, move.billcraft_service_through
            if start and end and start > end:
                raise ValidationError(self.env._("The service period ends before it starts."))

    @api.depends("billcraft_payment", "billcraft_tax_summary")
    def _compute_billcraft_reviewed(self):
        """The evidence as text, so that a person can choose the tax and check the payee."""
        for move in self:
            lines = []
            if summary := move.billcraft_tax_summary:
                if summary["subtotal"]:
                    lines.append(self.env._("Subtotal: %s", summary["subtotal"]["amount"]))
                for tax in summary["taxes"]:
                    lines.append(self.env._(
                        "Tax: rate %(rate)s, taxable %(taxable)s, tax %(amount)s", rate=tax["rate"] or "?",
                        taxable=(tax["taxable"] or {}).get("amount", "?"),
                        amount=(tax["amount"] or {}).get("amount", "?")))
            lines += [f"{name}: {value}" for name, value in (move.billcraft_payment or {}).items() if value]
            move.billcraft_reviewed = "\n".join(lines)

    # An API key also opens Odoo's general API, where writing these fields would skip the Confirm action.

    @api.model_create_multi
    def create(self, vals_list):
        moves = super().create(vals_list)
        # Checked afterwards, because the values can also come from the context.
        if _is_restricted(self.env) and any(move.state != "draft" or move.auto_post != "no" for move in moves):
            raise AccessError(self.env._("The BillCraft service account can only write draft bills."))
        moves._billcraft_check_direct()
        return moves

    def write(self, vals):
        if _is_restricted(self.env) and {"state", "auto_post", "auto_post_until", "auto_post_origin_id"} & vals.keys():
            raise AccessError(self.env._("The BillCraft service account can only write draft bills."))
        if not {"move_type", "journal_id", "company_id"} & vals.keys():
            return super().write(vals)
        # A change must not turn another record into a bill that could not be created.
        before = {move: (move.move_type, move.company_id) for move in self}
        result = super().write(vals)
        self.filtered(lambda move: before[move] != (move.move_type, move.company_id))._billcraft_check_direct()
        return result

    # Routing vendor bills through BillCraft

    billcraft_routed = fields.Boolean(compute="_compute_billcraft_routed")

    @api.depends("move_type", "company_id")
    @api.depends_context("uid")
    def _compute_billcraft_routed(self):
        """Whether Odoo would refuse this new bill. Shown before somebody fills it in."""
        for move in self:
            move.billcraft_routed = (
                not move._origin and move.move_type == "in_invoice" and not move._billcraft_exempt()
                and bool(self.env["billcraft.routing"]._billcraft_for(move.company_id)))

    def _billcraft_exempt(self):
        # Scheduled actions run as the superuser, for example to fetch electronic invoices.
        return (self.env.su or routing.is_allowed(self.env)
                or self.env.user.has_group("billcraft_connector.group_direct_bills"))

    def _billcraft_check_direct(self):
        """Refuses new vendor bills that a person creates without BillCraft."""
        if self._billcraft_exempt():
            return
        for move in self:
            if move.move_type != "in_invoice":
                continue
            if found := self.env["billcraft.routing"]._billcraft_for(move.company_id):
                found._billcraft_refuse()

    def _copy_recurring_entries(self):
        return super(AccountMove, routing.allow(self))._copy_recurring_entries()

    @api.model
    def message_new(self, msg_dict, custom_values=None):
        """An email to the address of a purchase journal goes to BillCraft instead of becoming a bill."""
        values = custom_values or {}
        if values.get("move_type") == "in_invoice":
            company = (self.env["account.journal"].browse(values.get("journal_id")).company_id
                       or self.env["res.company"].browse(values.get("company_id")) or self.env.company)
            if self.env["billcraft.routing"]._billcraft_for(company):
                return self.env["billcraft.upload"].sudo()._billcraft_receive_email(company, msg_dict)[0]
        return super().message_new(msg_dict, custom_values=custom_values)

    def message_update(self, msg_dict, update_vals=None):
        """An answer about an older bill can bring another invoice to the address of a purchase journal."""
        uploads = self.env["billcraft.upload"].sudo()
        alias = self.env.context.get("billcraft_alias")
        if alias and uploads._billcraft_pdfs(msg_dict):
            journal = self.env["account.journal"].sudo().search(
                [("type", "=", "purchase"), ("alias_id", "=", alias)], limit=1)
            if self.env["billcraft.routing"]._billcraft_for(journal.company_id):
                uploads._billcraft_receive_email(journal.company_id, msg_dict)
        return super().message_update(msg_dict, update_vals)

    # Reading

    @api.model
    def _billcraft_domain(self):
        return [("move_type", "in", list(KINDS.values())), ("company_id", "=", self.env.company.id)]

    @api.model
    def _billcraft_find(self, domain, matches=lambda bill: True):
        """The company's bills and credit notes, latest first.

        BillCraft takes a missing bill for a deleted one. So if the account may not read one of them, this
        fails. sudo only serves to notice that.
        """
        self.check_access("read")
        bills = self.sudo().search_fetch([*self._billcraft_domain(), *domain], ["ref"], order="id DESC")
        bills = bills.filtered(matches).sudo(False)
        if bills._filtered_access("read") != bills:
            raise AccessError(self.env._("The BillCraft service account cannot read a matching bill."))
        return bills

    def _billcraft_amounts(self):
        """Subtotal and taxes: the reviewed ones until a person changes what they depend on, then Odoo's."""
        self.ensure_one()
        currency, summary = self.currency_id, self.billcraft_tax_summary
        if (summary and self.state == "draft" and not self.invoice_line_ids.tax_ids
                and summary["vendor"] == str(self.commercial_partner_id.id)
                and summary["total"] == _money(self.amount_total, currency)):
            return {"subtotal": summary["subtotal"], "taxes": summary["taxes"]}
        return {"subtotal": _money(self.amount_untaxed, currency), "taxes": self._billcraft_taxes()}

    def _billcraft_kind(self):
        """The kind, and the number of the credited bill: the one that Odoo links, or else the reviewed one."""
        self.ensure_one()
        if self.move_type != KINDS["credit_note"]:
            return {"kind": "invoice", "credited_invoice": None}
        # The number of a linked bill is no secret for an account that may read the credit note.
        linked = self.sudo().reversed_entry_id.ref
        return {"kind": "credit_note", "credited_invoice": linked or self.billcraft_credited_invoice or None}

    def _billcraft_snapshot(self, credit_notes=False):
        from .. import bank

        # An adapter that doesn't know refunds would show a credit note with an open amount as never refunded.
        settlement = bank.settlement(self) if credit_notes or self.move_type != bank.CREDIT_NOTE else None
        assignments = bank.assignments(self)
        files = self.env["ir.attachment"].search([
            ("res_model", "=", self._name), ("res_id", "=", self.id), ("billcraft_sha256", "!=", False)], order="id")
        return {
            **self._billcraft_content(),
            **({"settlement": settlement} if settlement is not None else {}),
            **({"assignments": assignments} if assignments is not None else {}),
            "url": records.url(self),
            "attachments": [{"id": str(file.id), "sha256": file.billcraft_sha256} for file in files],
        }

    def _billcraft_content(self):
        """The values of the bill with their revision."""
        self.ensure_one()
        currency = self.currency_id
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
            **self._billcraft_amounts(),
            "payment": self.billcraft_payment or None,
        }
        if self.billcraft_shares:
            # Left out otherwise, so that all other bills keep their revision.
            values["shares"] = self._billcraft_current_shares()
        kind = self._billcraft_kind()
        # Bills keep the revision that they had before the module supported credit notes.
        content = values if kind["kind"] == "invoice" else {**values, **kind}
        revision = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        return {**values, **kind, "revision": revision}

    def _billcraft_taxes(self):
        """The taxes as Odoo has recorded them on the bill's journal items. Those of a credit note are positive."""
        # Odoo has the opposite sign on the items of a credit note.
        sign = -1 if self.move_type == KINDS["credit_note"] else 1
        currency, company_currency = self.currency_id, self.company_currency_id
        tax_lines = self.line_ids.filtered("tax_line_id")
        result = []
        for tax in (tax_lines.tax_line_id | self.invoice_line_ids.tax_ids.flatten_taxes_hierarchy()).sorted("id"):
            lines = tax_lines.filtered(lambda line: line.tax_line_id == tax)
            amount = sign * sum(lines.mapped("amount_currency"))
            # Each item names the taxes on it. For a tax on a tax, this includes the line of the first tax.
            base_lines = self.line_ids.filtered(lambda line: tax in line.tax_ids.flatten_taxes_hierarchy())
            base = sign * sum(base_lines.mapped("amount_currency"))
            # Odoo also records the base, but only in the company's currency. Each part of a tax repeats it.
            recorded = {company_currency.round(sign * sum(part.mapped("tax_base_amount")))
                        for part in lines.grouped("tax_repartition_line_id").values()}
            if len(recorded) > 1:
                base = None
            elif recorded and currency == company_currency:
                base = recorded.pop()
            elif recorded:
                # Confirms the items above, which Odoo has converted and rounded one by one.
                difference = abs(recorded.pop() - sign * sum(base_lines.mapped("balance")))
                if company_currency.compare_amounts(difference, company_currency.rounding * len(base_lines)) > 0:
                    base = None
            # The rate is only in the tax's settings, which can have changed since. BillCraft has no negative
            # rates, as for a withholding tax. The amount still shows the sign.
            rate = None
            if (base is not None and tax.amount_type == "percent" and tax.amount >= 0
                    and currency.compare_amounts(base * tax.amount / 100, amount) == 0):
                rate = f"{Decimal(str(tax.amount)).normalize():f}"
            result.append({"rate": rate, "taxable": None if base is None else _money(base, currency),
                           "amount": _money(amount, currency)})
        return result

    def _billcraft_undivided_line(self):
        """The only line of a divided bill, if nobody has changed the distribution or the total since."""
        self.ensure_one()
        reviewed = self.billcraft_shares
        lines = self.invoice_line_ids.filtered(lambda line: line.display_type == "product")
        if (reviewed and len(lines) == 1 and lines.analytic_distribution == reviewed["distribution"]
                and reviewed["total"] == _money(self.amount_total, self.currency_id)):
            return lines
        return lines.browse()

    def _billcraft_current_shares(self):
        """What falls on each analytic account, with the taxes: the reviewed amounts until a person changes them."""
        self.ensure_one()
        reviewed = self.billcraft_shares
        if self._billcraft_undivided_line():
            return [{"tag": part["tag"], "total": part["total"]} for part in reviewed["parts"]]
        plan = self.env["account.analytic.account"].browse(
            [int(part["tag"]) for part in reviewed["parts"]]).exists().root_plan_id
        amounts = {}
        for line in self.invoice_line_ids:
            for key, percent in (line.analytic_distribution or {}).items():
                for account in self.env["account.analytic.account"].browse(map(int, key.split(","))).exists():
                    if account.root_plan_id in plan:
                        share = Decimal(str(line.price_total)) * Decimal(str(percent)) / 100
                        amounts[account.id] = amounts.get(account.id, 0) + share
        # Rounded up to each part, so that all parts together are the total.
        result, before, done = [], Decimal(0), Decimal(0)
        for account, amount in sorted(amounts.items()):
            before += amount
            rounded = _exact(self.currency_id.round(float(before)), self.currency_id)
            result.append({"tag": str(account), "total": _money(rounded - done, self.currency_id)})
            done = rounded
        return result

    def _billcraft_analytic_amounts(self, line):
        """The balance of the line on each part of a divided bill, or None if Odoo has to calculate it."""
        undivided = self and self._billcraft_undivided_line()
        if not undivided or line.analytic_distribution != undivided.analytic_distribution:
            return None
        # The line has the net amounts if Odoo knows the tax, and otherwise the whole ones. The line of a tax
        # that is a part of the costs has the same distribution.
        names = ["tax"] if line.tax_line_id else ["net", "gross"] if line == undivided else []
        for name in names:
            weights = {part["key"]: Decimal(part[name]) for part in self.billcraft_shares["parts"]}
            whole = sum(weights.values())
            if whole and abs(whole) == abs(_exact(line.amount_currency, self.currency_id)):
                break
        else:
            return None
        currency, balance = self.company_currency_id, _exact(line.balance, self.company_currency_id)
        result, before, done = {}, Decimal(0), Decimal(0)
        for key, weight in weights.items():
            before += weight
            rounded = _exact(currency.round(float(balance * before / whole)), currency)
            result[key] = float(rounded - done)
            done = rounded
        return result

    # Writing

    @api.model
    def _billcraft_editable(self, bill_id, document):
        """The draft bill for the document, locked until the transaction ends."""
        bill = self._billcraft_find([("id", "=", records.number(bill_id))])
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
    def _billcraft_save(self, draft, kind="invoice"):
        expected = draft["expected"]
        if expected:
            bill = self._billcraft_editable(expected["id"], draft["document"])
            if bill.move_type != KINDS[kind]:
                raise Conflict("The draft is of the other kind.")
            if bill._billcraft_snapshot()["revision"] != expected["revision"]:
                raise Conflict("The bill has changed.")
            routing.as_billcraft(bill).write(bill._billcraft_values(draft, kind))
        else:
            # The unique constraint also refuses a bill that this account or transaction cannot see.
            if self.search_count([*self._billcraft_domain(), ("billcraft_document", "=", draft["document"])]):
                raise Conflict("The company already has a bill for this document.")
            bill = routing.as_billcraft(routing.allow(self)).create({
                "move_type": KINDS[kind],
                "company_id": self.env.company.id,
                "billcraft_document": draft["document"],
                **self._billcraft_values(draft, kind),
            }).with_env(self.env)
        # Check what the database holds, not what was assigned.
        self.env.flush_all()
        self.env.invalidate_all()
        if _exact(bill.amount_total, bill.currency_id) != draft["total"]:
            raise BadRequest("Odoo would store another total.")
        return bill

    def _billcraft_values(self, draft, kind):
        vendor = records.find(self.env, "vendor", [draft["vendor"]])
        if not vendor:
            raise BadRequest("Unknown vendor.")
        currency = self._billcraft_currency(draft)
        period = draft["service_period"] or {"from": False, "through": False}
        values = {
            "ref": draft["invoice_number"],
            "billcraft_service_from": period["from"],
            "billcraft_service_through": period["through"],
            "billcraft_due_date": draft["due_date"] or False,
            "billcraft_payment": draft["payment"] or False,
            "billcraft_credited_invoice": draft["credited_invoice"] or False,
            **self._billcraft_lines(draft, vendor, currency, kind == "credit_note"),
        }
        # Writing the same value again would reset what Odoo derives from it and a person has changed.
        if self.commercial_partner_id != vendor:
            values["partner_id"] = vendor.id
        if self.currency_id != currency:
            values["currency_id"] = currency.id
        # Odoo requires an accounting date. Without a reviewed one it follows the invoice date, until a person
        # enters another. Always set together with the invoice date, because Odoo would calculate it again.
        follows = not self or self.date == self.invoice_date
        if self.invoice_date != draft["invoice_date"]:
            values["invoice_date"] = draft["invoice_date"]
            values["date"] = draft["invoice_date"] if follows else self.date
        if draft["posting_date"]:
            values["date"] = draft["posting_date"]
        due, term = draft["due_date"], self.invoice_payment_term_id
        # A reviewed date replaces the vendor's payment term, so a term on the bill explains the date instead.
        removed = not term and self.billcraft_due_date and self.billcraft_due_date == self.invoice_date_due
        if not due and (not self or removed):
            term = vendor.property_supplier_payment_term_id
            values["invoice_payment_term_id"] = term.id
            if not term:
                values["invoice_date_due"] = False
        elif due and (not term or due != self.invoice_date_due or {"partner_id", "invoice_date"} & values.keys()):
            # A payment term would replace the reviewed due date.
            if term and term != self.partner_id.property_supplier_payment_term_id:
                raise Conflict("A person has chosen a payment term that gives another due date.")
            values.update(invoice_payment_term_id=False, invoice_date_due=due)
        return values

    def _billcraft_lines(self, draft, vendor, currency, refund):
        """One line with the reviewed amounts and tags. What a person entered is kept, or this fails."""
        shares = self._billcraft_shares(draft, currency)
        distribution = shares["distribution"] if shares else self._billcraft_distribution(draft["tags"])
        summary = self._billcraft_summary(draft, vendor, currency)
        lines = self.invoice_line_ids.filtered(lambda line: line.display_type == "product")
        same_amounts = lines and self._billcraft_has_amounts(summary)
        old_vendor = self.commercial_partner_id
        if same_amounts and old_vendor != vendor and (lines.tax_ids or len(lines) == 1):
            # Another tax can apply to the new vendor.
            tax = self._billcraft_tax(draft, vendor, currency, refund)
            if lines.tax_ids not in (tax, self._billcraft_tax(draft, old_vendor, currency, refund)):
                raise Conflict("A person has chosen a tax.")
            same_amounts = lines.tax_ids == tax
        tags = {str(tag) for tag in lines.distribution_analytic_account_ids.ids}
        same_tags = lines and tags == draft["tags"] | {share["tag"] for share in draft["shares"]}
        if shares or self.billcraft_shares:
            same_tags = (same_tags and shares and self.billcraft_shares
                         and [{"tag": part["tag"], "total": part["total"]} for part in shares["parts"]]
                         == self._billcraft_current_shares()
                         # Other percentages can give the same totals, but not the same net amounts.
                         and (len(lines) > 1 or lines.analytic_distribution == shares["distribution"]))
        if len(lines) > 1 and not (same_amounts and same_tags):
            raise Conflict("A person has split the bill into several lines.")
        values = {}
        if not same_tags:
            # BillCraft shows other shares of a divided bill, and only replaces them if a person decides so.
            if not self.billcraft_shares and any(share != 100 for share in (lines.analytic_distribution or {}).values()):
                raise Conflict("A person has distributed the bill among analytic accounts.")
            # Always set, so that Odoo adds no tag that nobody reviewed. The same applies to the tax below.
            values["analytic_distribution"] = distribution
        if not lines:
            if account := self._billcraft_account(vendor, refund):
                values["account_id"] = account.id
        elif old_vendor != vendor and len(lines) == 1:
            # Without an account of the vendor, Odoo uses the one of the journal.
            default, positions = self.journal_id.default_account_id, self.env["account.fiscal.position"]
            automatic = (self._billcraft_account(old_vendor, refund, usable=False)
                         | self.fiscal_position_id.map_account(default))
            account = self._billcraft_account(vendor, refund) or positions._get_fiscal_position(vendor).map_account(default)
            # Another account is the choice of a person.
            if account and lines.account_id in automatic and lines.account_id != account:
                # Together with the tax, because Odoo would otherwise add the default one of the account.
                values.update(account_id=account.id, tax_ids=[Command.set(lines.tax_ids.ids)])
        result = {"billcraft_tax_summary": self.billcraft_tax_summary and summary}
        if shares or self.billcraft_shares:
            result["billcraft_shares"] = shares
        if not same_amounts:
            if self.billcraft_tax_summary and lines.tax_ids:
                raise Conflict("A person has chosen a tax.")
            tax = self._billcraft_tax(draft, vendor, currency, refund)
            values.update(
                quantity=1, discount=0, tax_ids=[Command.set(tax.ids)],
                price_unit=float(draft["taxes"][0]["taxable"] if tax else draft["total"]))
            result["billcraft_tax_summary"] = not tax and summary
        if values:
            result["invoice_line_ids"] = [Command.update(lines.id, values) if lines else Command.create(values)]
        return result

    def _billcraft_account(self, vendor, refund, usable=True):
        """The account that people have chosen for the vendor in this company. Empty if there is none."""
        name = "billcraft_credit_account_id" if refund else "billcraft_bill_account_id"
        account = vendor.with_company(self.env.company)[name]
        if usable and account and not account.active:
            # Odoo's default could be wrong without anybody noticing.
            raise BadRequest("The account of the vendor is archived.")
        return account

    def _billcraft_has_amounts(self, summary):
        """Whether the bill already has the reviewed amounts, as far as they are known."""
        def amounts(taxes):
            return sorted(json.dumps([tax["taxable"], tax["amount"]], sort_keys=True) for tax in taxes)

        found = self._billcraft_amounts()
        return (summary["total"] == _money(self.amount_total, self.currency_id)
                and summary["subtotal"] in (None, found["subtotal"])
                and (not summary["taxes"] or amounts(summary["taxes"]) == amounts(found["taxes"])))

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
        for share in draft["shares"]:
            amounts += [share["total"], *share["taxes"]]
        if any(amount is not None and amount != _exact(amount, currency) for amount in amounts):
            raise BadRequest("An amount has more decimal places than the currency.")
        return currency

    def _billcraft_tax(self, draft, vendor, currency, refund):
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
        result = tax.compute_all(
            float(reviewed["taxable"]), currency=currency, partner=vendor, is_refund=refund)
        untaxed, total = _exact(result["total_excluded"], currency), _exact(result["total_included"], currency)
        agrees = (untaxed, total - untaxed, total) == (reviewed["taxable"], reviewed["amount"], draft["total"])
        return tax if agrees else Tax

    def _billcraft_summary(self, draft, vendor, currency):
        def money(value):
            return None if value is None else _money(value, currency)

        return {
            "vendor": str(vendor.id),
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

    def _billcraft_shares(self, draft, currency):
        """The distribution of a divided bill, and the amounts of its parts. False for other bills."""
        if not draft["shares"]:
            return False
        others = records.find(self.env, "tag_target", draft["tags"])
        accounts = records.find(self.env, "tag_target", {share["tag"] for share in draft["shares"]})
        if len(others) != len(draft["tags"]) or len(accounts) != len({share["tag"] for share in draft["shares"]}):
            raise BadRequest("Unknown tag.")
        # Each plan distributes the whole amount. Only the shares divide one.
        if len(accounts.root_plan_id) != 1 or len((others | accounts).root_plan_id) != len(others) + 1:
            raise BadRequest("The shares need analytic accounts of one plan, which no other tag uses.")
        distribution, parts = {}, []
        for account in accounts.sorted("id"):
            # Several tags can have the same account.
            shares = [share for share in draft["shares"] if records.number(share["tag"]) == account.id]
            total = sum(share["total"] for share in shares)
            taxes = sum(tax or 0 for share in shares for tax in share["taxes"])
            key = ",".join(str(id) for id in sorted((others | account).ids))
            distribution[key] = float(sum(share["percent"] for share in shares))
            parts.append({"tag": str(account.id), "key": key, "total": _money(total, currency),
                          "gross": str(total), "net": str(total - taxes), "tax": str(taxes)})
        return {"distribution": distribution, "total": _money(draft["total"], currency), "parts": parts}

    def _billcraft_attach(self, file_name, content, sha256):
        """Creates the attachment directly. Posting it as a message could start an import into the bill."""
        self.ensure_one()
        Attachment = self.env["ir.attachment"]
        target = {"res_model": self._name, "res_id": self.id, "billcraft_sha256": sha256}
        file = Attachment.search([(name, "=", value) for name, value in target.items()]) or Attachment.create({
            **target, "name": file_name, "raw": content, "mimetype": "application/pdf"})
        # Odoo only logs a failure to write the file, so read it again.
        file.invalidate_recordset()
        if hashlib.sha256(file.raw or b"").hexdigest() != sha256:
            raise OSError("Odoo has not stored the file.")
        return file


class AccountMoveLine(models.Model):
    _inherit = "account.move.line"

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        lines._billcraft_note_bills()
        return lines

    def unlink(self):
        self._billcraft_note_bills()
        return super().unlink()

    def _billcraft_note_bills(self):
        """A person or an import can change lines without the bill, for example in the list of journal items."""
        changes = self.env["billcraft.change"]
        if changes._billcraft_companies():
            changes._billcraft_note(bills=self.sudo().move_id)

    def _prepare_analytic_lines(self):
        """The reviewed amounts of a divided bill. Percentages with two digits would give others."""
        amounts = self.move_id._billcraft_analytic_amounts(self)
        if amounts is None:
            return super()._prepare_analytic_lines()
        return [{**self._prepare_analytic_distribution_line(self.analytic_distribution[key], key, {}), "amount": -amount}
                for key, amount in amounts.items() if not self.company_currency_id.is_zero(amount)]

    def write(self, vals):
        # The access rules only check the bill that the line belongs to before.
        # Odoo itself writes the same bill again.
        if "move_id" in vals and self.move_id.ids != [vals["move_id"]] and _is_restricted(self.env):
            raise AccessError(self.env._("The BillCraft service account cannot move lines to another bill."))
        noted = self if CONTENT & vals.keys() else self.browse()
        noted._billcraft_note_bills()
        result = super().write(vals)
        noted._billcraft_note_bills()
        return result
