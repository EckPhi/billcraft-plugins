"""Bank bookings on the BillCraft page. A person confirms each match, and Odoo books it with this person's rights."""
from datetime import timedelta
from decimal import Decimal

from odoo import Command, api, fields, models
from odoo.exceptions import AccessError, LockError, UserError

from .. import overview, suggestions
from ..bank import STATEMENT, payable
from .account_move import _exact

# How many bookings the page gets at first, and at most.
BOOKINGS, MAX_BOOKINGS = 50, 500
MAX_INVOICES = 2000
RECENT = 10
# A payment and its booking are rarely further apart.
PAYMENT_DAYS = timedelta(days=45)


def money(value, currency):
    return {"amount": str(value), "currency": currency.name}


def text_date(value):
    return value.isoformat() if value else None


class StatementLine(models.Model):
    _inherit = "account.bank.statement.line"

    billcraft_matched = fields.Datetime("Matched on the BillCraft Page", readonly=True, copy=False, index="btree_not_null")

    def action_undo_reconciliation(self):
        result = super().action_undo_reconciliation()
        self.filtered("billcraft_matched").billcraft_matched = False
        return result

    def _billcraft_open(self):
        """The journal item with the money that no bill or other account has yet, or nothing."""
        self.ensure_one()
        _liquidity, suspense, _others = self._seek_for_lines()
        return suspense if len(suspense) == 1 and suspense.amount_currency > 0 and not suspense.reconciled else suspense.browse()


class BillcraftBankMatching(models.AbstractModel):
    _name = "billcraft.bank.matching"
    _description = "Bank Bookings on the BillCraft Page"

    @api.model
    def _billcraft_screen(self):
        """Whether a module with a screen for matching is installed. This one is of Odoo Mates (om_account_reconcile)."""
        return hasattr(self.env[STATEMENT], "om_action_reconcile")

    @api.model
    def _billcraft_state(self, company, limit=BOOKINGS):
        """The open outgoing bookings of a company with the bills they may pay, and the last matches of this page."""
        self.env["billcraft.page"]._billcraft_check(company)
        Statement = self.env[STATEMENT]
        if not Statement.has_access("read"):
            return {"state": "hidden"}
        limit = max(1, min(int(limit), MAX_BOOKINGS))
        found = Statement.search([
            ("company_id", "=", company.id), ("journal_id.type", "=", "bank"), ("state", "=", "posted"),
            ("is_reconciled", "=", False), ("amount", "<", 0)], order="date desc, id desc", limit=limit + 1)
        # Odoo also calls a booking open that somebody wants to review, although nothing is left of it.
        lines = found[:limit].filtered(lambda line: line._billcraft_open())
        bills = self.env["account.move"].search([
            ("company_id", "=", company.id), ("move_type", "=", "in_invoice"), ("state", "=", "posted"),
            ("amount_residual", ">", 0)], order="invoice_date_due desc, id desc", limit=MAX_INVOICES + 1) if lines else ()
        known = {str(bill.id): self._billcraft_bill(bill) for bill in bills[:MAX_INVOICES]}
        prepared = suggestions.Invoices(known.values())
        allowed = Statement.has_access("write")
        waiting = self._billcraft_payments(company, lines)
        return {
            "state": "on", "allowed": allowed, "undo": allowed, "screen": self._billcraft_screen(),
            "bookings": [self._billcraft_booking(line, prepared, known, waiting) for line in lines],
            "more": len(found) > limit and limit < MAX_BOOKINGS, "incomplete": len(bills) > MAX_INVOICES,
            "matched": self._billcraft_matches(company),
        }

    @api.model
    def _billcraft_payments(self, company, lines):
        """Payments that somebody already entered, but that have no bank booking yet, by the journal and the amount.

        Without an outstanding account, Odoo keeps the bill of a payment open until the booking arrives.
        """
        if not lines or not self.env["account.payment"].has_access("read"):
            return {}
        found = {}
        for payment in self.env["account.payment"].search([
            ("company_id", "=", company.id), ("journal_id", "in", lines.journal_id.ids), ("payment_type", "=", "outbound"),
            ("state", "not in", ("draft", "canceled", "rejected")), ("is_matched", "=", False), ("move_id", "!=", False),
            ("date", ">=", min(lines.mapped("date")) - PAYMENT_DAYS), ("date", "<=", max(lines.mapped("date")) + PAYMENT_DAYS),
        ], order="date, id", limit=MAX_INVOICES):
            key = payment.journal_id, payment.currency_id, _exact(payment.amount, payment.currency_id)
            found.setdefault(key, []).append(payment)
        return found

    @api.model
    def _billcraft_bill(self, bill):
        """What a suggestion needs, and what the page shows of it."""
        vendor = bill.partner_id.commercial_partner_id
        payment = bill.billcraft_payment or {}
        return {
            "id": str(bill.id), "vendor": vendor.id, "vendor_name": vendor.name or "",
            "numbers": [bill.ref, bill.name], "references": [bill.payment_reference, payment.get("reference")],
            "ibans": [*vendor.bank_ids.mapped("account_number"), bill.partner_bank_id.account_number, payment.get("iban")],
            "currency": bill.currency_id.name, "open": _exact(bill.amount_residual, bill.currency_id),
            "due": text_date(bill.invoice_date_due), "number": bill.ref or bill.name, "date": text_date(bill.invoice_date or bill.date),
        }

    @api.model
    def _billcraft_booking(self, line, prepared, known, waiting):
        suspense = line._billcraft_open()
        currency = suspense.currency_id
        rest = _exact(suspense.amount_currency, currency)
        found = prepared.suggest({
            "text": line.payment_ref or "", "date": text_date(line.date), "vendor": line.partner_id.commercial_partner_id.id or None,
            "counterparty": line.partner_name, "iban": line.account_number, "currency": currency.name, "open": rest})
        for row in found["candidates"]:
            bill = known[row["id"]]
            row.update(vendor=bill["vendor_name"], number=bill["number"], date=bill["date"], due=bill["due"],
                       open={"amount": str(bill["open"]), "currency": bill["currency"]})
        payments = [payment.name or payment.display_name for payment in waiting.get((line.journal_id, currency, rest), [])
                    if abs(payment.date - line.date) <= PAYMENT_DAYS]
        if payments:
            # The booking probably belongs to it, and another match would count the money twice.
            found["chosen"] = []
        return {
            **found, "payments": payments[:3], "id": str(line.id), "entry": line.move_id.id, "date": text_date(line.date), "account": line.journal_id.name,
            "title": line.partner_name or line.partner_id.name or None, "text": line.payment_ref or None,
            "amount": money(-_exact(line.amount, line.currency_id), line.currency_id), "open": money(rest, currency),
        }

    @api.model
    def _billcraft_find(self, company, booking_id):
        """The booking, if the person can see it. It can have changed since the page showed it."""
        self.env["billcraft.page"]._billcraft_check(company)
        line = self.env[STATEMENT].search([
            ("id", "=", int(booking_id)), ("company_id", "=", company.id), ("journal_id.type", "=", "bank")])
        if not line:
            raise UserError(self.env._("The bank booking is no longer there."))
        return line

    @api.model
    def _billcraft_plan(self, company, line, bill_ids):
        """What a match would book. Raises an error with a text for people if it is not possible."""
        suspense = line._billcraft_open()
        if line.state != "posted" or line.amount >= 0 or not suspense:
            raise UserError(self.env._("The bank booking is already matched."))
        ids = sorted({int(id) for id in bill_ids})
        if not ids or len(ids) > suggestions.MAX_CANDIDATES:
            raise UserError(self.env._("Choose the bills that the booking pays."))
        bills = self.env["account.move"].search([
            ("id", "in", ids), ("company_id", "=", company.id), ("move_type", "=", "in_invoice")])
        if len(bills) != len(ids):
            raise UserError(self.env._("The bill is no longer there."))
        for bill in bills:
            if bill.state != "posted" or bill.amount_residual <= 0:
                raise UserError(self.env._("Bill %s is no longer open.", bill.ref or bill.name))
        currency = suspense.currency_id
        if bills.currency_id != currency:
            raise UserError(self.env._("The booking and the bill have different currencies. Match them in Odoo."))
        if len(bills.partner_id.commercial_partner_id) != 1:
            raise UserError(self.env._("One booking can only pay bills of the same vendor."))
        rest = _exact(suspense.amount_currency, currency)
        known = {str(bill.id): self._billcraft_bill(bill) for bill in bills}
        shares = suggestions.distribute(rest, list(known.values()))
        if not shares:
            raise UserError(self.env._("The booking is too small to pay all of these bills."))
        paid = sum((share for _id, share in shares), Decimal(0))
        shown = {
            "booking": str(line.id), "date": text_date(line.date), "vendor": next(iter(known.values()))["vendor_name"],
            "paid": money(paid, currency), "rest": money(rest - paid, currency),
            "invoices": [{"id": id, "number": known[id]["number"], "paid": money(share, currency),
                          "left": money(known[id]["open"] - share, currency)} for id, share in shares],
        }
        return {**shown, "token": suggestions.token(shown)}, shares

    @api.model
    def _billcraft_prepare(self, company, booking_id, bill_ids):
        """What the person confirms."""
        return self._billcraft_plan(company, self._billcraft_find(company, booking_id), bill_ids)[0]

    @api.model
    def _billcraft_check_rights(self, line):
        if not line.has_access("write"):
            raise AccessError(self.env._("You need accounting rights to match bank bookings."))
        if line.review_state in ("reviewed", "supervised"):
            line.move_id._check_review_state_access(line.review_state)

    @api.model
    def _billcraft_lock(self, line, bills):
        """Two people must not book the same money. If a record has changed meanwhile, Odoo repeats the request."""
        try:
            line.lock_for_update()
            (line.move_id | bills).sorted("id").lock_for_update()
        except LockError:
            raise UserError(self.env._("Somebody else is changing the same booking or bill. Try again.")) from None

    @api.model
    def _billcraft_match(self, company, booking_id, bill_ids, token):
        """Book the money of the booking on the payable accounts of the bills, and reconcile both."""
        line = self._billcraft_find(company, booking_id)
        self._billcraft_check_rights(line)
        self._billcraft_lock(line, self.env["account.move"].browse(sorted({int(id) for id in bill_ids})).exists())
        shown, shares = self._billcraft_plan(company, line, bill_ids)
        if shown["token"] != token:
            raise UserError(self.env._("The booking or a bill has changed. Check the amounts again."))
        suspense = line._billcraft_open()
        currency, company_currency = suspense.currency_id, line.company_id.currency_id
        left, left_balance = suspense.amount_currency, suspense.balance
        rate = left_balance / left
        commands, targets = [], []
        for id, share in shares:
            terms = self.env["account.move"].browse(int(id)).line_ids.filtered(lambda term: payable(term) and not term.reconciled)
            if len(terms.account_id) != 1:
                raise UserError(self.env._("The bill has several payable accounts. Match it in Odoo."))
            left = currency.round(left - float(share))
            # The last one takes the rounding difference.
            balance = left_balance if currency.is_zero(left) else company_currency.round(float(share) * rate)
            left_balance = company_currency.round(left_balance - balance)
            commands.append(Command.create({
                "name": terms.move_id.ref or terms.move_id.name, "account_id": terms.account_id.id,
                "partner_id": terms.move_id.partner_id.commercial_partner_id.id, "currency_id": currency.id,
                "amount_currency": float(share), "balance": balance}))
            targets.append(terms)
        if not currency.is_zero(left):
            commands.append(Command.create({
                "name": suspense.name, "account_id": suspense.account_id.id, "partner_id": suspense.partner_id.id,
                "currency_id": currency.id, "amount_currency": left, "balance": left_balance}))
        commands.append(Command.delete(suspense.id))
        before = line.line_ids
        # Odoo changes posted bookings in the same way when it undoes a match. Its lock dates still apply.
        line.with_context(force_delete=True, skip_readonly_check=True).write({
            "line_ids": commands, "billcraft_matched": fields.Datetime.now()})
        added = (line.line_ids - before - line._billcraft_open()).sorted("id")
        for item, terms in zip(added, targets, strict=True):
            (item | terms).reconcile()
            if not item.reconciled:
                raise UserError(self.env._("Odoo could not match the booking with the bill."))
        return {}

    @api.model
    def _billcraft_matches(self, company):
        """The last matches that somebody made on this page and that still exist."""
        lines = self.env[STATEMENT].search([
            ("company_id", "=", company.id), ("billcraft_matched", "!=", False), ("state", "=", "posted")],
            order="billcraft_matched desc, id desc", limit=RECENT)
        found = []
        for line in lines:
            _liquidity, _suspense, others = line._seek_for_lines()
            bills = (others.matched_debit_ids.debit_move_id | others.matched_credit_ids.credit_move_id).move_id.filtered(
                lambda move: move.move_type == "in_invoice")
            if bills:
                paid = sum((_exact(item.amount_currency, item.currency_id) for item in others), Decimal(0))
                found.append({
                    "id": str(line.id), "date": text_date(line.date), "at": overview.moment(line.billcraft_matched.timestamp()),
                    "title": line.partner_name or bills.partner_id.commercial_partner_id[:1].name,
                    "amount": money(paid, others[:1].currency_id), "invoices": [bill.ref or bill.name for bill in bills]})
        return found

    @api.model
    def _billcraft_undo(self, company, booking_id):
        """Odoo's own function. It undoes all matches of the booking."""
        line = self._billcraft_find(company, booking_id)
        self._billcraft_check_rights(line)
        self._billcraft_lock(line, self.env["account.move"])
        if not line.billcraft_matched:
            raise UserError(self.env._("The match is no longer there."))
        line.action_undo_reconciliation()
        return {}
