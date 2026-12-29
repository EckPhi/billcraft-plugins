from odoo import api, fields, models
from odoo.exceptions import RedirectWarning, UserError, ValidationError

from .. import client


class BillcraftRouting(models.Model):
    """The optional setting that all vendor bills of a company go through BillCraft."""
    _name = "billcraft.routing"
    _description = "BillCraft Routing"
    _rec_name = "company_id"

    company_id = fields.Many2one(
        "res.company", required=True, ondelete="cascade", default=lambda self: self.env.company)
    enabled = fields.Boolean("Route vendor bills through BillCraft")
    address = fields.Char("BillCraft Address")
    # Only administrators can read this model. The other methods use sudo.
    credential = fields.Char(copy=False, groups="base.group_system")

    _company_unique = models.Constraint("UNIQUE(company_id)", "The company already has settings for BillCraft.")

    @api.model_create_multi
    def create(self, vals_list):
        return super().create([self._billcraft_clean(vals) for vals in vals_list])

    def write(self, vals):
        return super().write(self._billcraft_clean(vals))

    def _billcraft_clean(self, vals):
        vals = dict(vals)
        try:
            if vals.get("address"):
                vals["address"] = client.clean_address(vals["address"])
            if vals.get("credential"):
                vals["credential"] = client.clean_credential(vals["credential"])
        except ValueError:
            raise ValidationError(self.env._(
                "The BillCraft address must start with https://, and the credential must be the one from BillCraft."))
        return vals

    @api.constrains("enabled", "address", "credential")
    def _check_enabled(self):
        for routing in self:
            if routing.enabled and not (routing.address and routing.credential):
                raise ValidationError(self.env._("Enter the address of BillCraft and a credential with the scope upload."))

    def action_check(self):
        """Asks BillCraft whether it accepts the credential."""
        self.ensure_one()
        self.check_access("write")
        if not self.address or not self.credential:
            raise UserError(self.env._("Enter the address of BillCraft and a credential with the scope upload."))
        reason = client.check(self.address, self.credential)
        if reason:
            raise UserError(self.env["billcraft.upload"]._billcraft_text(client.FAILED, reason))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"type": "success", "message": self.env._("BillCraft accepts uploads with this credential.")},
        }

    @api.model
    def _billcraft_for(self, company):
        """The active settings of the company, with all rights. Branches have their own."""
        return self.sudo().search([("company_id", "=", company.id), ("enabled", "=", True)])

    def _billcraft_inbox(self):
        return f"{self.address}/#/inbox"

    def _billcraft_refuse(self):
        """Refuses a new vendor bill, with a link to BillCraft."""
        message = self.env._(
            "Vendor bills of %s go through BillCraft. Upload the PDF there, and the draft appears here after the "
            "review.", self.company_id.name)
        context = self.env.context
        if "import_file" in context or "_import_current_module" in context:
            # An import only shows the text of a UserError.
            raise UserError(f"{message} {self._billcraft_inbox()}")
        raise RedirectWarning(message, self._billcraft_open(), self.env._("Open BillCraft"))

    def _billcraft_open(self):
        return {"type": "ir.actions.act_url", "url": self._billcraft_inbox(), "target": "new"}
