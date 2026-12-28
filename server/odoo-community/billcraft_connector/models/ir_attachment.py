import hashlib

from odoo import fields, models


class IrAttachment(models.Model):
    _inherit = "ir.attachment"

    # Odoo's own checksum is SHA-1.
    billcraft_sha256 = fields.Char("SHA-256 of the BillCraft original", readonly=True, copy=False)

    _billcraft_original_unique = models.Constraint(
        "UNIQUE(res_model, res_id, billcraft_sha256)", "This original is already attached.")

    def write(self, vals):
        result = super().write(vals)
        originals = self.sudo().filtered("billcraft_sha256")
        if originals and "raw" in vals:
            # Odoo writes the same contents again when it moves files to another storage.
            originals.filtered(
                lambda file: file.billcraft_sha256 != hashlib.sha256(file.raw or b"").hexdigest()
            ).billcraft_sha256 = False
        return result
