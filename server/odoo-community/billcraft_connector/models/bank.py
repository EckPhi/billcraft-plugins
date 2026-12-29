"""Capture bank evidence removed by native Odoo accounting operations."""

from odoo import fields, models

from .. import bank


class BankRetraction(models.Model):
    _name = "billcraft.bank.retraction"
    _description = "Retracted BillCraft bank evidence"

    company_id = fields.Many2one("res.company", required=True, index=True, ondelete="cascade")
    journal_number = fields.Integer(required=True, index=True)
    kind = fields.Selection([("allocation", "Allocation"), ("bank_transaction", "Booking")], required=True)
    evidence_id = fields.Char(required=True)
    booking_date = fields.Date(required=True, index=True)
    booking_number = fields.Integer(required=True)
    payload = fields.Json(required=True)
    _booking_window = models.Index("(company_id, journal_number, kind, booking_date, booking_number)")
    _evidence_unique = models.Constraint("UNIQUE(kind, evidence_id)", "This bank fact is already recorded.")


class PartialReconcile(models.Model):
    _inherit = "account.partial.reconcile"

    def unlink(self):
        partials = self.sudo()
        before = bank.before_change(bank.affected_statements(partials.debit_move_id | partials.credit_move_id))
        result = super().unlink()
        bank.after_change(before)
        return result


class StatementLine(models.Model):
    _inherit = "account.bank.statement.line"

    def unlink(self):
        before = bank.before_change(self)
        result = super().unlink()
        bank.after_change(before)
        return result


class AccountMove(models.Model):
    _inherit = "account.move"

    def write(self, vals):
        before = []
        if vals.get("state", "posted") != "posted":
            # Odoo changes the state before it removes the partial reconciliations, or keeps them.
            posted = self.sudo().filtered(lambda move: move.state == "posted")
            before = bank.before_change(bank.statements_of(posted))
        result = super().write(vals)
        bank.after_change(before)
        return result
