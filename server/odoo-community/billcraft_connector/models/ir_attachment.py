from odoo import fields, models


class IrAttachment(models.Model):
    _inherit = "ir.attachment"

    # Odoo's own checksum is SHA-1.
    billcraft_sha256 = fields.Char("SHA-256 of the BillCraft original", readonly=True, copy=False)

    _sql_constraints = [
        ("billcraft_original_unique", "UNIQUE(res_model, res_id, billcraft_sha256)",
         "This original is already attached."),
    ]

    def write(self, vals):
        # The digest would be wrong for new contents.
        if "raw" in vals or "datas" in vals:
            vals = {**vals, "billcraft_sha256": False}
        return super().write(vals)
