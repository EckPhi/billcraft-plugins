from odoo import api, models


class AccountJournal(models.Model):
    _inherit = "account.journal"

    def _billcraft_routing(self):
        """The settings that apply to files uploaded here, like Odoo chooses the journal and the type."""
        journal = self or self.browse(self.env.context.get("default_journal_id"))
        move_type = self.env.context.get("default_move_type", "entry")
        if move_type not in ("entry", "in_invoice") or (journal and journal.type != "purchase"):
            return self.env["billcraft.routing"]
        if not journal and move_type != "in_invoice":
            return self.env["billcraft.routing"]
        return self.env["billcraft.routing"]._billcraft_for(journal.company_id or self.env.company)

    @api.model
    def _billcraft_uploads_action(self, uploads):
        action = {
            "name": self.env._("BillCraft Uploads"),
            "type": "ir.actions.act_window",
            "res_model": "billcraft.upload",
            "domain": [("id", "in", uploads.ids)],
            "views": [[False, "list"], [False, "form"]],
        }
        if len(uploads) == 1:
            action.update(views=[[False, "form"]], res_id=uploads.id)
        return action

    def create_document_from_attachment(self, attachment_ids):
        # Every upload button and the drop zones for bills call this.
        if routing := self._billcraft_routing():
            attachments = self.env["ir.attachment"].browse(attachment_ids)
            if attachments:
                uploads = self.env["billcraft.upload"]._billcraft_receive(routing.company_id.sudo(False), attachments)
                return self._billcraft_uploads_action(uploads)
        return super().create_document_from_attachment(attachment_ids)
