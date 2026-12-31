"""Vendor credit notes on the BillCraft page. A person assigns them to bills, and Odoo reconciles them with this person's rights."""
from collections import defaultdict
from decimal import Decimal

from odoo import api, models
from odoo.exceptions import AccessError, LockError, UserError

from .. import assignments, bank, overview
from ..bank import CREDIT_NOTE, STATEMENT, payable, side_amount
from .account_move import _exact
from .billcraft_bank_matching import money, text_date

PARTIAL = "account.partial.reconcile"
# How many credit notes the page gets at first, and at most.
NOTES, MAX_NOTES = 50, 500
MAX_BILLS, MAX_BOOKINGS = 2000, 500
RECENT = 10


class AccountMoveLine(models.Model):
    _inherit = "account.move.line"

    @api.model
    def _prepare_reconciliation_single_partial(self, debit_values, credit_values, shadowed_aml_values=None):
        """Odoo always reconciles as much as possible. Here a person has entered how much of these two items to use.

        Everything else stays Odoo's, for example exchange differences and taxes on a cash basis.
        """
        ids, share = self.env.context.get("billcraft_share") or ((), 0)
        if {debit_values["aml"].id, credit_values["aml"].id} == set(ids):
            for values in (debit_values, credit_values):
                item, left = values["aml"], values["amount_residual_currency"]
                if item.currency_id.compare_amounts(abs(left), share) > 0:
                    part = share / abs(left)
                    values["amount_residual_currency"] = item.currency_id.round(left * part)
                    values["amount_residual"] = item.company_currency_id.round(values["amount_residual"] * part)
        return super()._prepare_reconciliation_single_partial(debit_values, credit_values, shadowed_aml_values)


class BillcraftCreditNote(models.AbstractModel):
    _name = "billcraft.credit.note"
    _description = "Vendor Credit Notes on the BillCraft Page"

    @api.model
    def _billcraft_allowed(self):
        # The same as for the outstanding debits on a bill.
        return self.env[PARTIAL].has_access("create") and self.env["account.move"].has_access("write")

    @api.model
    def _billcraft_state(self, company, limit=NOTES, recent=RECENT):
        """The open credit notes of a company with the bills they may belong to, the drafts of BillCraft, and the last assignments."""
        self.env["billcraft.page"]._billcraft_check(company)
        limit, recent = (max(1, min(int(value), MAX_NOTES)) for value in (limit, recent))
        Move = self.env["account.move"]
        ours = [("company_id", "=", company.id), ("move_type", "=", CREDIT_NOTE)]
        posted = Move.search([*ours, ("state", "=", "posted"), ("amount_residual", ">", 0)],
                             order="invoice_date desc, id desc", limit=limit + 1)
        drafts = Move.search([*ours, ("state", "=", "draft"), ("billcraft_document", "!=", False)], order="id desc", limit=limit + 1)
        notes = posted[:limit]
        vendors = notes.partner_id.commercial_partner_id
        bills = Move.search([
            ("company_id", "=", company.id), ("move_type", "=", "in_invoice"), ("state", "=", "posted"), ("amount_residual", ">", 0),
            ("commercial_partner_id", "in", vendors.ids)], order="invoice_date_due, id", limit=MAX_BILLS + 1) if notes else Move
        by_vendor = bills[:MAX_BILLS].grouped("commercial_partner_id")
        rows = [self._billcraft_note(note) for note in notes]
        refunds, named = self._billcraft_refunds(company, rows), self._billcraft_named(company, notes)
        for row, note in zip(rows, notes):
            row.update(refunds=refunds.get(row["id"], []), payments=self._billcraft_waiting(note))
            found = assignments.suggest(row, named(note), [
                self._billcraft_bill(bill, note) for bill in by_vendor.get(note.commercial_partner_id, ())])
            for candidate in found["candidates"]:
                candidate["open"] = {"amount": str(candidate["open"]), "currency": candidate.pop("currency")}
            row.update(found)
        done, more_done = self._billcraft_assigned(company, recent)
        allowed = self._billcraft_allowed()
        return {
            "state": "on", "allowed": allowed, "undo": allowed and self.env[PARTIAL].has_access("unlink"),
            "notes": [self._billcraft_shown(row) for row in rows],
            "drafts": [self._billcraft_shown(self._billcraft_note(note)) for note in drafts[:limit]],
            "more": max(len(posted), len(drafts)) > limit and limit < MAX_NOTES, "incomplete": len(bills) > MAX_BILLS,
            "assigned": done, "more_assigned": more_done and recent < MAX_NOTES,
        }

    @api.model
    def _billcraft_shown(self, row):
        """Without what only this module needs."""
        hidden = ("currency", "vendor_name", "numbers", "references", "ibans", "held", "due")
        return {**{name: value for name, value in row.items() if name not in hidden}, "vendor": row["vendor_name"],
                "open": {"amount": str(row["open"]), "currency": row["currency"]}}

    @api.model
    def _billcraft_note(self, note):
        """What a suggestion needs, and what the page shows of it."""
        vendor, currency = note.commercial_partner_id, note.currency_id
        draft = note.state == "draft"
        total = _exact(note.amount_total, currency)
        # Odoo reconciles a linked bill as soon as somebody posts the credit note.
        linked = note.sudo().reversed_entry_id if draft else note.browse()
        return {
            "id": str(note.id), "vendor": vendor.id, "vendor_name": vendor.name or "", "number": note.ref or note.name or "",
            "date": text_date(note.invoice_date or note.date), "credited": note._billcraft_kind()["credited_invoice"],
            "currency": currency.name, "total": money(total, currency),
            "open": total if draft else _exact(note.amount_residual, currency),
            "at_once": linked.ref or linked.name or None,
            "numbers": [note.ref, note.name], "references": [note.payment_reference, (note.billcraft_payment or {}).get("reference")],
            "ibans": vendor.bank_ids.mapped("account_number"), "held": False, "due": None,
        }

    @api.model
    def _billcraft_waiting(self, move):
        """Payments that somebody already entered, but that Odoo only books with their bank booking."""
        return [payment.name or payment.display_name for payment in move.sudo().matched_payment_ids
                if not payment.move_id and payment.state == "paid"]

    @api.model
    def _billcraft_terms(self, move):
        """The open payable items, the first due first."""
        return move.line_ids.filtered(lambda line: payable(line) and not line.reconciled).sorted(
            lambda line: (line.date_maturity or line.date, line.id))

    @api.model
    def _billcraft_obstacle(self, bill, note):
        """Why the page cannot assign the credit note to this bill."""
        if bill.currency_id != note.currency_id:
            return "currency"
        if len((self._billcraft_terms(bill) | self._billcraft_terms(note)).account_id) != 1:
            return "account"
        # Odoo does not offer it either, because the payment settles the bill.
        return "payment" if self._billcraft_waiting(bill) else None

    @api.model
    def _billcraft_bill(self, bill, note):
        return {
            "id": str(bill.id), "number": bill.ref or bill.name, "date": text_date(bill.invoice_date or bill.date),
            "due": text_date(bill.invoice_date_due), "open": _exact(bill.amount_residual, bill.currency_id),
            "currency": bill.currency_id.name, "obstacle": self._billcraft_obstacle(bill, note),
        }

    @api.model
    def _billcraft_named(self, company, notes):
        """Finds the posted bills that a credit note names.

        sudo includes those that the person cannot see, so that no other one looks like the only one with this number.
        """
        found = defaultdict(list)
        if any(not note.sudo().reversed_entry_id and note.billcraft_credited_invoice for note in notes):
            for bill in self.env["account.move"].sudo().search_fetch([
                ("company_id", "=", company.id), ("move_type", "=", "in_invoice"), ("state", "=", "posted"), ("ref", "!=", False),
                ("commercial_partner_id", "in", notes.commercial_partner_id.ids)],
                    ["ref", "commercial_partner_id", "amount_residual", "currency_id"]):
                found[bill.commercial_partner_id.id, assignments.plain(bill.ref)].append(bill)

        def named(note):
            linked = note.sudo().reversed_entry_id
            if linked.state == "posted" and linked.move_type == "in_invoice":
                bills = [linked]
            else:
                number = assignments.plain(note.billcraft_credited_invoice)
                bills = found[note.commercial_partner_id.id, number] if number else []
            return [(str(bill.id), _exact(bill.amount_residual, bill.currency_id)) for bill in bills]

        return named

    @api.model
    def _billcraft_refunds(self, company, rows):
        """The open incoming bookings that may be the refund of a credit note."""
        Statement = self.env[STATEMENT]
        if not rows or not Statement.has_access("read"):
            return {}
        bookings = []
        for line in Statement.search([
                ("company_id", "=", company.id), ("journal_id.type", "=", "bank"), ("state", "=", "posted"),
                ("is_reconciled", "=", False), ("amount", ">", 0)], order="date desc, id desc", limit=MAX_BOOKINGS):
            _liquidity, suspense, _others = line._seek_for_lines()
            if len(suspense) != 1 or suspense.amount_currency >= 0:
                continue
            currency = suspense.currency_id
            bookings.append({
                "id": str(line.id), "entry": line.move_id.id, "date": text_date(line.date), "text": line.payment_ref or "",
                "vendor": line.partner_id.commercial_partner_id.id or None, "counterparty": line.partner_name, "iban": line.account_number,
                "title": line.partner_name or line.partner_id.name or line.payment_ref or None,
                "currency": currency.name, "open": _exact(-suspense.amount_currency, currency)})
        return {id: [{**{name: booking[name] for name in ("id", "entry", "date", "title")},
                      "open": {"amount": str(booking["open"]), "currency": booking["currency"]}} for booking in found[:3]]
                for id, found in assignments.refunds(rows, bookings).items()}

    @api.model
    def _billcraft_find(self, company, id, move_type):
        """The record, if the person can see it. It can have changed since the page showed it."""
        self.env["billcraft.page"]._billcraft_check(company)
        move = self.env["account.move"].search([
            ("id", "=", int(id)), ("company_id", "=", company.id), ("move_type", "=", move_type)])
        if not move:
            raise UserError(self.env._("The credit note is no longer there.") if move_type == CREDIT_NOTE
                            else self.env._("The bill is no longer there."))
        return move

    @api.model
    def _billcraft_plan(self, company, note_id, shares):
        """What an assignment would book. Raises an error with a text for people if it is not possible."""
        note = self._billcraft_find(company, note_id, CREDIT_NOTE)
        row = self._billcraft_note(note)
        if note.state != "posted" or row["open"] <= 0:
            raise UserError(self.env._("The credit note is no longer open."))
        try:
            amounts = assignments.shares(shares, note.currency_id.decimal_places)
            bills = {id: self._billcraft_find(company, id, "in_invoice") for id in amounts}
        except ValueError:
            raise UserError(self.env._("Choose bills, and enter an amount for each of them.")) from None
        known = {}
        for id, bill in bills.items():
            number = bill.ref or bill.name
            if bill.commercial_partner_id != note.commercial_partner_id:
                raise UserError(self.env._("Bill %s belongs to another vendor.", number))
            if bill.state != "posted" or bill.amount_residual <= 0:
                raise UserError(self.env._("Bill %s is no longer open.", number))
            obstacle = self._billcraft_obstacle(bill, note)
            if obstacle == "payment":
                raise UserError(self.env._("A payment of bill %s waits for its bank booking.", number))
            if obstacle:
                raise UserError(self.env._("Bill %s has another currency or payable account. Assign the credit note in Odoo.", number))
            known[id] = self._billcraft_bill(bill, note)
            if amounts[id] > known[id]["open"]:
                raise UserError(self.env._("Bill %s has a smaller open amount.", number))
        if sum(amounts.values()) > row["open"]:
            raise UserError(self.env._("The amounts are larger than the open amount of the credit note."))
        return assignments.plan(row, known, amounts), note, [(bills[id], share) for id, share in amounts.items()]

    @api.model
    def _billcraft_prepare(self, company, note_id, shares):
        """What the person confirms."""
        return self._billcraft_plan(company, note_id, shares)[0]

    @api.model
    def _billcraft_lock(self, moves):
        """Two people must not use the same money. If a record has changed meanwhile, Odoo repeats the request."""
        try:
            moves.sorted("id").lock_for_update()
        except LockError:
            raise UserError(self.env._("Somebody else is changing the same credit note or bill. Try again.")) from None

    @api.model
    def _billcraft_assign(self, company, note_id, shares, token):
        """Reconcile the payable items of the credit note and the bills, up to these amounts."""
        if not self._billcraft_allowed():
            raise AccessError(self.env._("You need accounting rights to assign credit notes."))
        _shown, note, targets = self._billcraft_plan(company, note_id, shares)
        self._billcraft_lock(note.union(*(bill for bill, _share in targets)))
        shown, note, targets = self._billcraft_plan(company, note_id, shares)
        if shown["token"] != token:
            raise UserError(self.env._("The credit note or a bill has changed. Check the amounts again."))
        currency = note.currency_id
        rest = _exact(note.amount_residual, currency)
        for bill, share in targets:
            left = _exact(bill.amount_residual, currency) - share
            rest -= share
            self._billcraft_reconcile(note, bill, share)
            if (_exact(bill.amount_residual, currency), _exact(note.amount_residual, currency)) != (left, rest):
                raise UserError(self.env._("Odoo could not assign the credit note."))
        return {}

    @api.model
    def _billcraft_reconcile(self, note, bill, share):
        """Both can have several installments."""
        currency = note.currency_id
        while share > 0:
            one, other = self._billcraft_terms(note)[:1], self._billcraft_terms(bill)[:1]
            part = min(share, *(abs(_exact(item.amount_residual_currency, currency)) for item in (one, other)))
            if not one or not other or part <= 0:
                raise UserError(self.env._("Odoo could not assign the credit note."))
            items = one | other
            items.with_context(billcraft_share=(items.ids, float(part))).reconcile()
            share -= part

    @api.model
    def _billcraft_assigned(self, company, limit):
        """The last assignments, and whether there are more. Also those that somebody made in Odoo itself."""
        partials = self.env[PARTIAL].search([
            ("company_id", "=", company.id), ("debit_move_id.move_id.move_type", "=", CREDIT_NOTE),
            ("credit_move_id.move_id.move_type", "=", "in_invoice")], order="id desc", limit=MAX_NOTES * 2)
        pairs = {}
        for partial in partials:
            note, bill = partial.debit_move_id.move_id, partial.credit_move_id.move_id
            if note.state == bill.state == "posted" and note.company_id == bill.company_id == company:
                pairs.setdefault((note, bill), partial)
        found = []
        for (note, bill), partial in list(pairs.items())[:limit]:
            found.append({
                "id": f"{note.id}-{bill.id}", "date": text_date(partial.create_date.date()),
                "at": overview.moment(partial.create_date.timestamp()), "vendor": note.commercial_partner_id.name or "",
                "amount": money(self._billcraft_share(note, bill), note.currency_id),
                "note": {"id": str(note.id), "number": note.ref or note.name},
                "invoice": {"id": str(bill.id), "number": bill.ref or bill.name}})
        return found, len(pairs) > limit

    @api.model
    def _billcraft_share(self, note, bill):
        """How much of the credit note this bill has. Installments have an item each."""
        return sum((side_amount(partial, line, note.currency_id) or Decimal(0)
                    for line in note.line_ids.filtered(payable) for partial, other in bank.matches(line)
                    if other.move_id == bill), Decimal(0))

    @api.model
    def _billcraft_undo(self, company, assignment):
        """Odoo's own function. It removes everything that the credit note settles of this bill."""
        note_id, _separator, bill_id = str(assignment).partition("-")
        note = self._billcraft_find(company, note_id, CREDIT_NOTE)
        bill = self._billcraft_find(company, bill_id, "in_invoice")
        if not self._billcraft_allowed():
            raise AccessError(self.env._("You need accounting rights to undo an assignment."))
        self._billcraft_lock(note | bill)
        partials = [partial for line in note.line_ids.filtered(payable) for partial, other in bank.matches(line) if other.move_id == bill]
        if not partials:
            raise UserError(self.env._("The assignment is no longer there."))
        bill.js_remove_outstanding_partial(partials[0].id)
        return {}
