import base64
import hashlib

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
        result = super().write(vals)
        originals = self.sudo().filtered("billcraft_sha256")
        if originals and ("raw" in vals or "datas" in vals):
            # Odoo writes the same contents again when it moves files to another storage.
            contents = vals["raw"] if "raw" in vals else base64.b64decode(vals["datas"] or b"")
            contents = contents.encode() if isinstance(contents, str) else contents or b""
            digest = hashlib.sha256(contents).hexdigest()
            originals.filtered(lambda file: file.billcraft_sha256 != digest).billcraft_sha256 = False
        return result
