"""What the browser asks for on the BillCraft page, with the rights of the person."""
from odoo import http
from odoo.exceptions import UserError
from odoo.http import request

from .. import client


def env_for(company_ids):
    """The person's environment with the active companies. Odoo refuses those that the person cannot use."""
    return request.env(context={**request.env.context, "allowed_company_ids": [int(id) for id in company_ids]})


class PageController(http.Controller):
    @http.route("/billcraft/page/state", type="jsonrpc", auth="user")
    def state(self, company_ids, company_id=None):
        env = env_for(company_ids)
        company = env["res.company"].browse(int(company_id)) if company_id else env.company
        return env["billcraft.page"]._billcraft_state(company)

    @http.route("/billcraft/page/retry", type="jsonrpc", auth="user")
    def retry(self, company_ids, upload_id):
        env = env_for(company_ids)
        upload = env["billcraft.upload"].browse(int(upload_id)).exists()
        if not upload:
            raise UserError(env._("The upload is no longer there."))
        upload.action_retry()
        return upload._billcraft_summary()

    @http.route("/billcraft/page/upload", type="http", auth="user", methods=["POST"])
    def upload(self, company_id, file, **_form):
        """One PDF. The reply is JSON, also for a file that Odoo refuses."""
        env = env_for([company_id])
        company = env["res.company"].browse(int(company_id))
        try:
            env["billcraft.page"]._billcraft_check(company)
            content = file.read(client.MAX_SIZE + 1)
            if reason := client.refusal(content):
                raise UserError(env._("The file is larger than 20 MiB.") if reason == client.TOO_LARGE
                                else env._("Only PDF files are possible."))
            env["account.move"].check_access("create")
            attachment = env["ir.attachment"].create({
                "name": file.filename or "invoice.pdf", "raw": content, "mimetype": "application/pdf"})
            upload = env["billcraft.upload"]._billcraft_receive(company, attachment)
        except UserError as error:
            env.cr.rollback()
            return request.make_json_response({"error": str(error)})
        return request.make_json_response(upload._billcraft_summary())
