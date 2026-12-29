from odoo import api, models


class MailThread(models.AbstractModel):
    _inherit = "mail.thread"

    @api.model
    def _message_route_process(self, message, message_dict, routes):
        # For an answer, Odoo chooses one of the addressed aliases and checks whether it accepts the sender. It does not
        # tell message_update which one.
        for model, thread, _values, _user, alias in routes or ():
            if model == "account.move" and thread and alias:
                self = self.with_context(billcraft_alias=alias.id)
        return super()._message_route_process(message, message_dict, routes)
