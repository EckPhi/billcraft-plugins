import logging
import time

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from .. import client

_logger = logging.getLogger(__name__)

# Files that do not fit into one request are sent by the scheduled action. Odoo ends a request after two minutes.
REQUEST_TIME = 45
ATTEMPTS = 10


class BillcraftUpload(models.Model):
    """A vendor bill's PDF on its way to BillCraft's inbox. Stays in Odoo, so that no bill gets lost."""
    _name = "billcraft.upload"
    _description = "BillCraft Upload"
    _inherit = ["mail.thread"]
    _order = "id desc"

    name = fields.Char("File Name", required=True, readonly=True)
    company_id = fields.Many2one("res.company", required=True, readonly=True, ondelete="cascade")
    attachment_id = fields.Many2one("ir.attachment", "File", readonly=True)
    source_email = fields.Char("Sender", readonly=True)
    state = fields.Selection(
        [("waiting", "Not Sent"), ("accepted", "Accepted"), ("duplicate", "Already in BillCraft"), ("failed", "Failed")],
        required=True, default="waiting", readonly=True, tracking=True)
    reason = fields.Char(readonly=True)
    result = fields.Char(compute="_compute_result")
    attempts = fields.Integer(readonly=True)
    sent_at = fields.Datetime("Last Attempt", readonly=True)
    document = fields.Char("BillCraft Document", readonly=True)

    @api.depends("state", "reason")
    def _compute_result(self):
        for upload in self:
            upload.result = self._billcraft_text(upload.state, upload.reason)

    @api.model
    def _billcraft_text(self, state, reason):
        _ = self.env._
        if state == "waiting":
            return _("The file will be sent in a few minutes.")
        if state == client.ACCEPTED:
            return _("The file is in the BillCraft inbox. The draft appears here after the review.")
        if state == client.DUPLICATE:
            return {
                client.IN_INBOX: _("BillCraft already has this file. It is waiting in the inbox for its review. If you "
                                   "cannot find it there, look in Recently Deleted."),
                client.IN_INVOICES: _("BillCraft already has this file, and the invoice was accepted there. If you "
                                      "cannot find it, look in Recently Deleted."),
                client.IGNORED: _("BillCraft already has this file, but the invoice was ignored there. Move it back to "
                                  "the inbox if you need it. If you cannot find it, look in Recently Deleted."),
            }.get(reason) or _("BillCraft already has this file. If you cannot find it, also look at the ignored and "
                               "deleted invoices.")
        return {
            client.UNREACHABLE: _("BillCraft could not be reached. Try again later."),
            client.UNCONFIRMED: _("BillCraft did not confirm the file. You can safely try again."),
            client.BUSY: _("BillCraft could not take the file. Try again later."),
            client.CREDENTIAL: _("BillCraft rejected the credential. Ask an administrator to replace it."),
            client.PERMISSION: _("The BillCraft credential has no upload scope. Ask an administrator to replace it."),
            client.ADDRESS: _("There is no BillCraft server at the configured address. Ask an administrator to "
                              "correct it."),
            client.TOO_LARGE: _("The file is larger than 20 MiB, or too large for BillCraft's web server."),
            client.REJECTED: _("BillCraft did not accept this file. Only PDFs are possible."),
            "no_pdf": _("The email has no PDF. Check it, and add the invoice in BillCraft."),
            "off": _("The company no longer sends its vendor bills to BillCraft."),
            "missing": _("The file is missing."),
        }.get(reason, "")

    @api.model
    def _billcraft_receive(self, company, attachments):
        """Keeps the uploaded files and sends them. Returns the uploads."""
        # The person needs the same rights as for a bill.
        self.env["account.move"].check_access("create")
        if company not in self.env.companies:
            raise AccessError(self.env._("You cannot use this company."))
        attachments.check_access("write")
        unsuitable = attachments.filtered(lambda file: client.refusal(bytes(file.raw or b"")))
        if unsuitable:
            raise UserError(self.env._(
                "BillCraft only accepts PDFs up to 20 MiB. Nothing was sent, because of: %s",
                ", ".join(unsuitable.mapped("name"))))
        uploads = self.sudo().create([
            {"name": file.name, "company_id": company.id, "attachment_id": file.id} for file in attachments])
        for upload in uploads:
            upload.attachment_id.write({"res_model": self._name, "res_id": upload.id})
        # The files must not get lost if this request ends early.
        self.env.cr.commit()
        uploads._billcraft_send_all(REQUEST_TIME)
        return uploads.sudo(False)

    def _billcraft_send_all(self, seconds, domain=(("state", "in", ("waiting", "failed")),)):
        """Sends one file after the other until the time is over. The scheduled action continues.

        Skips the files that no longer match the domain when it is their turn.
        """
        end = time.monotonic() + seconds
        for upload in self:
            if time.monotonic() > end:
                self.env.ref("billcraft_connector.cron_send")._trigger()
                break
            # Start a new transaction, so that the lock shows what others have saved.
            self.env.cr.commit()
            # Somebody else can be sending the same file, or have finished it since this batch began.
            if not upload.try_lock_for_update():
                continue
            upload.invalidate_recordset()
            if upload.filtered_domain(list(domain)):
                upload._billcraft_send()
            self.env.cr.commit()

    def _billcraft_send(self):
        self.ensure_one()
        routing = self.env["billcraft.routing"]._billcraft_for(self.company_id)
        content = self.attachment_id.raw
        if not routing:
            result = client.FAILED, "off", None
        elif not content:
            result = client.FAILED, "no_pdf" if self.reason == "no_pdf" else "missing", None
        else:
            result = client.send(routing.address, routing.credential, bytes(content))
        state, reason, document = result
        if state == client.FAILED:
            _logger.info("BillCraft upload %s failed: %s", self.id, reason)
        self.write({
            "state": state, "reason": reason, "document": document, "attempts": self.attempts + 1,
            "sent_at": fields.Datetime.now()})

    def action_retry(self):
        self.check_access("read")
        self.env["account.move"].check_access("create")
        self.sudo().filtered(lambda upload: upload.state in ("waiting", "failed"))._billcraft_send_all(REQUEST_TIME)

    def action_open_billcraft(self):
        self.ensure_one()
        self.check_access("read")
        routing = self.env["billcraft.routing"]._billcraft_for(self.company_id)
        if not routing:
            raise UserError(self._billcraft_text(client.FAILED, "off"))
        return routing._billcraft_open()

    @api.model
    def _cron_send(self):
        """Sends new files, and repeats what failed for a reason that can pass."""
        domain = [
            ("company_id", "in", self.env["billcraft.routing"].sudo().search([("enabled", "=", True)]).company_id.ids),
            "|", ("state", "=", "waiting"),
            "&", "&", ("state", "=", "failed"), ("reason", "in", client.TEMPORARY), ("attempts", "<", ATTEMPTS),
        ]
        self.sudo().search(domain, order="attempts, id")._billcraft_send_all(REQUEST_TIME, domain)

    # Emails to the address for vendor bills

    @api.model
    def _billcraft_pdfs(self, message):
        return [file for file in message.get("attachments") or []
                if isinstance(file.content, bytes) and file.content.startswith(b"%PDF-")]

    @api.model
    def _billcraft_receive_email(self, company, message):
        """One upload for each PDF of the email. The email itself becomes a message of the first one."""
        values = {"company_id": company.id, "source_email": message.get("email_from") or message.get("from")}
        uploads = self.browse()
        for file in self._billcraft_pdfs(message):
            upload = self.create({**values, "name": file.fname or "invoice.pdf"})
            upload.attachment_id = self.env["ir.attachment"].create({
                "name": upload.name, "raw": file.content, "mimetype": "application/pdf",
                "res_model": self._name, "res_id": upload.id})
            uploads += upload
        if not uploads:
            uploads = self.create({
                **values, "name": message.get("subject") or self.env._("Email without a subject"),
                "state": "failed", "reason": "no_pdf"})
        self.env.ref("billcraft_connector.cron_send").sudo()._trigger()
        return uploads

    def message_update(self, msg_dict, update_vals=None):
        """A supplier's answer in the same conversation can contain another invoice."""
        if self._billcraft_pdfs(msg_dict):
            self.sudo()._billcraft_receive_email(self.company_id, msg_dict)
        return super().message_update(msg_dict, update_vals)
