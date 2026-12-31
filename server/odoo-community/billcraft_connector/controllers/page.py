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

    def matching(self, company_ids, company_id):
        env = env_for(company_ids)
        return env["billcraft.bank.matching"], env["res.company"].browse(int(company_id))

    @http.route("/billcraft/page/bank", type="jsonrpc", auth="user")
    def bank(self, company_ids, company_id, limit):
        matching, company = self.matching(company_ids, company_id)
        return matching._billcraft_state(company, limit)

    @http.route("/billcraft/page/bank/prepare", type="jsonrpc", auth="user")
    def prepare(self, company_ids, company_id, booking, invoices):
        matching, company = self.matching(company_ids, company_id)
        return matching._billcraft_prepare(company, booking, invoices)

    @http.route("/billcraft/page/bank/match", type="jsonrpc", auth="user")
    def match(self, company_ids, company_id, booking, invoices, token):
        matching, company = self.matching(company_ids, company_id)
        return matching._billcraft_match(company, booking, invoices, token)

    @http.route("/billcraft/page/bank/undo", type="jsonrpc", auth="user")
    def undo(self, company_ids, company_id, match):
        matching, company = self.matching(company_ids, company_id)
        return matching._billcraft_undo(company, match)

    @http.route("/billcraft/page/bank/screen", type="jsonrpc", auth="user")
    def screen(self, company_ids, company_id, booking):
        """The action that opens the screen of another module at the booking."""
        matching, company = self.matching(company_ids, company_id)
        return matching._billcraft_find(company, booking).om_action_reconcile()

    def crediting(self, company_ids, company_id):
        env = env_for(company_ids)
        return env["billcraft.credit.note"], env["res.company"].browse(int(company_id))

    @http.route("/billcraft/page/credits", type="jsonrpc", auth="user")
    def credits(self, company_ids, company_id, limit, recent):
        notes, company = self.crediting(company_ids, company_id)
        return notes._billcraft_state(company, limit, recent)

    @http.route("/billcraft/page/credits/prepare", type="jsonrpc", auth="user")
    def credits_prepare(self, company_ids, company_id, note, shares):
        notes, company = self.crediting(company_ids, company_id)
        return notes._billcraft_prepare(company, note, shares)

    @http.route("/billcraft/page/credits/assign", type="jsonrpc", auth="user")
    def credits_assign(self, company_ids, company_id, note, shares, token):
        notes, company = self.crediting(company_ids, company_id)
        return notes._billcraft_assign(company, note, shares, token)

    @http.route("/billcraft/page/credits/undo", type="jsonrpc", auth="user")
    def credits_undo(self, company_ids, company_id, assignment):
        notes, company = self.crediting(company_ids, company_id)
        return notes._billcraft_undo(company, assignment)

    def linking(self, company_ids, company_id):
        env = env_for(company_ids)
        return env["billcraft.link"], env["res.company"].browse(int(company_id))

    @http.route("/billcraft/page/links", type="jsonrpc", auth="user")
    def links(self, company_ids, company_id):
        links, company = self.linking(company_ids, company_id)
        return links._billcraft_state(company)

    @http.route("/billcraft/page/links/search", type="jsonrpc", auth="user")
    def links_search(self, company_ids, company_id, skip):
        links, company = self.linking(company_ids, company_id)
        return links._billcraft_search(company, skip)

    @http.route("/billcraft/page/links/link", type="jsonrpc", auth="user")
    def link(self, company_ids, company_id, document, version, record, revision):
        links, company = self.linking(company_ids, company_id)
        return links._billcraft_link(company, document, version, record, revision)

    def supplying(self, company_ids, company_id):
        env = env_for(company_ids)
        return env["billcraft.vendor.request"], env["res.company"].browse(int(company_id))

    @http.route("/billcraft/page/suppliers", type="jsonrpc", auth="user")
    def suppliers(self, company_ids, company_id):
        suppliers, company = self.supplying(company_ids, company_id)
        return suppliers._billcraft_state(company)

    @http.route("/billcraft/page/suppliers/search", type="jsonrpc", auth="user")
    def suppliers_search(self, company_ids, company_id, waiting, billcraft):
        suppliers, company = self.supplying(company_ids, company_id)
        return suppliers._billcraft_search(company, waiting, billcraft)

    @http.route("/billcraft/page/suppliers/start", type="jsonrpc", auth="user")
    def suppliers_start(self, company_ids, company_id, chosen):
        suppliers, company = self.supplying(company_ids, company_id)
        return suppliers._billcraft_start(company, chosen)

    @http.route("/billcraft/page/suppliers/keep", type="jsonrpc", auth="user")
    def suppliers_keep(self, company_ids, company_id, vendor, field, billcraft, erp):
        suppliers, company = self.supplying(company_ids, company_id)
        return suppliers._billcraft_keep(company, vendor, field, billcraft, erp)

    @http.route("/billcraft/page/suppliers/save", type="jsonrpc", auth="user")
    def suppliers_save(self, company_ids, company_id, vendor, field, billcraft, erp):
        suppliers, company = self.supplying(company_ids, company_id)
        return suppliers._billcraft_save(company, vendor, field, billcraft, erp)

    @http.route("/billcraft/page/suppliers/link", type="jsonrpc", auth="user")
    def suppliers_link(self, company_ids, company_id, vendor, version, record):
        suppliers, company = self.supplying(company_ids, company_id)
        return suppliers._billcraft_link(company, vendor, version, record)

    @http.route("/billcraft/page/suppliers/create_supplier", type="jsonrpc", auth="user")
    def suppliers_create_supplier(self, company_ids, company_id, vendor, version):
        suppliers, company = self.supplying(company_ids, company_id)
        return suppliers._billcraft_create_supplier(company, vendor, version)

    @http.route("/billcraft/page/suppliers/create_vendor", type="jsonrpc", auth="user")
    def suppliers_create_vendor(self, company_ids, company_id, record, version):
        suppliers, company = self.supplying(company_ids, company_id)
        return suppliers._billcraft_create_vendor(company, record, version)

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
