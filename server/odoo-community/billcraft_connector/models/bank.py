"""Capture bank evidence removed by native Odoo accounting operations."""

from odoo import api, fields, models

from .. import bank

NOT_CONTENT = {"message_main_attachment_id", "message_follower_ids", "message_ids", "activity_ids", "access_token"}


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

    @api.model_create_multi
    def create(self, vals_list):
        partials = super().create(vals_list)
        if self.env["billcraft.change"]._billcraft_companies():
            found = partials.sudo()
            self.env["billcraft.change"]._billcraft_note(
                statements=bank.affected_statements(found.debit_move_id | found.credit_move_id),
                bills=bank.bills_of(found))
        return partials

    def unlink(self):
        partials = self.sudo()
        self.env["billcraft.change"]._billcraft_note(bills=bank.bills_of(partials))
        before = bank.before_change(bank.affected_statements(partials.debit_move_id | partials.credit_move_id))
        result = super().unlink()
        bank.after_change(before)
        return result


class StatementLine(models.Model):
    _inherit = "account.bank.statement.line"

    def write(self, vals):
        # BillCraft has to read the old and the new date.
        self.env["billcraft.change"]._billcraft_note(statements=self.sudo())
        result = super().write(vals)
        self.env["billcraft.change"]._billcraft_note(statements=self.sudo())
        return result

    def unlink(self):
        before = bank.before_change(self)
        result = super().unlink()
        bank.after_change(before)
        return result


class AccountMove(models.Model):
    _inherit = "account.move"

    def write(self, vals):
        changes = self.env["billcraft.change"]
        # Odoo also writes to a bill when somebody opens a file or plans an activity, and marks it while it
        # calculates the lines.
        content = {name for name in vals if name in self._fields and self._fields[name].store} - NOT_CONTENT
        noted = changes._billcraft_companies() and content and self.sudo()
        dates = [(line.company_id.id, line.journal_id.id, line.date) for line in noted.statement_line_ids
                 if line.journal_id.type == "bank"] if noted and "date" in vals else ()
        if noted and {"move_type", "company_id", "journal_id"} & vals.keys():
            # It can be a bill of this company only until now.
            changes._billcraft_note(bills=noted)
        before = []
        if vals.get("state", "posted") != "posted":
            # Odoo changes the state before it removes the partial reconciliations, or keeps them.
            posted = self.sudo().filtered(lambda move: move.state == "posted")
            before = bank.before_change(bank.statements_of(posted))
        result = super().write(vals)
        bank.after_change(before)
        if noted:
            # Odoo can keep a match while a bill or payment is a draft. It counts again when somebody posts it.
            statements, bills = noted.statement_line_ids, noted
            if "state" in vals:
                statements = bank.statements_of(noted)
                # A draft payment does not count for its bills either.
                bills |= (noted.line_ids.matched_debit_ids.debit_move_id
                          | noted.line_ids.matched_credit_ids.credit_move_id).move_id
            changes._billcraft_note(statements=statements, bills=bills, periods=dates)
        return result

    def unlink(self):
        self.env["billcraft.change"]._billcraft_note(bills=self.sudo())
        return super().unlink()
