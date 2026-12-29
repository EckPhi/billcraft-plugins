from odoo import models

from .. import routing


class AccountMoveReversal(models.TransientModel):
    _inherit = "account.move.reversal"

    def reverse_moves(self, is_modify=False):
        # The new bill corrects one that Odoo already has.
        return super(AccountMoveReversal, routing.allow(self)).reverse_moves(is_modify=is_modify)
