import functools

from odoo import api, fields, models
from odoo.exceptions import RedirectWarning, UserError, ValidationError

from .. import client, routing

# Where Odoo fetches electronic invoices with the rights of a person. Leaving Peppol fetches the last ones without the
# button. A refusal would lose them, and a request cannot call the second method.
FETCH = (("account.journal", "button_fetch_in_einvoices"),
         ("account_edi_proxy_client.user", "_peppol_get_new_documents"))


def _allowed(native):
    @functools.wraps(native)
    def fetch(records, *args, **kwargs):
        return native(routing.allow(records), *args, **kwargs)

    fetch.billcraft_native = native
    return fetch


class BillcraftRouting(models.Model):
    """The optional setting that all vendor bills of a company go through BillCraft."""
    _name = "billcraft.routing"
    _description = "BillCraft Routing"
    _rec_name = "company_id"

    company_id = fields.Many2one(
        "res.company", required=True, ondelete="cascade", default=lambda self: self.env.company)
    enabled = fields.Boolean("Route vendor bills through BillCraft")
    notify = fields.Boolean("Notify BillCraft about changes")
    notify_result = fields.Char(readonly=True, copy=False)
    notified_at = fields.Datetime("Last Notification", readonly=True, copy=False)
    notify_problem = fields.Char("Notification Problem", compute="_compute_notify_problem")
    live_state = fields.Char("Live Connection", compute="_compute_live_state")
    address = fields.Char("BillCraft Address")
    # Only administrators can read this model. The other methods use sudo.
    credential = fields.Char(copy=False, groups="base.group_system")

    _company_unique = models.Constraint("UNIQUE(company_id)", "The company already has settings for BillCraft.")

    def _register_hook(self):
        """Allows fetched electronic invoices, because they are data that BillCraft cannot read.

        The modules that fetch them can load later than this one, so a normal override would not reach them.
        """
        super()._register_hook()
        for name, method in FETCH:
            model = self.env.registry.get(name)
            native = getattr(model, method, None)
            if native and not hasattr(native, "billcraft_native"):
                setattr(model, method, _allowed(native))

    def _unregister_hook(self):
        super()._unregister_hook()
        for name, method in FETCH:
            model = self.env.registry.get(name)
            if model and hasattr(vars(model).get(method), "billcraft_native"):
                delattr(model, method)

    @api.model_create_multi
    def create(self, vals_list):
        self.env.transaction.invalidate_ormcache()
        return super().create([self._billcraft_clean(vals) for vals in vals_list])

    def write(self, vals):
        if {"notify", "company_id"} & vals.keys():
            self.env.transaction.invalidate_ormcache()
        if {"notify", "address", "credential"} & vals.keys():
            # New settings can work at once.
            vals = {**vals, "notify_result": False}
        return super().write(self._billcraft_clean(vals))

    def unlink(self):
        self.env.transaction.invalidate_ormcache()
        return super().unlink()

    @api.depends("notify", "notify_result")
    def _compute_notify_problem(self):
        for routing in self:
            routing.notify_problem = routing.notify and self._billcraft_problem(routing.notify_result)

    @api.depends("company_id")
    def _compute_live_state(self):
        for routing in self:
            routing.live_state = self.env["billcraft.connection"]._billcraft_of(routing.company_id)._billcraft_describe()

    @api.model
    def _billcraft_problem(self, reason):
        """Why BillCraft refuses something, or False. For administrators."""
        _ = self.env._
        return reason and {
            client.UNREACHABLE: _("BillCraft could not be reached."),
            client.UNCONFIRMED: _("BillCraft did not answer in time."),
            client.BUSY: _("BillCraft is not ready. Try again later."),
            client.CREDENTIAL: _("BillCraft rejected the credential. It may have been revoked."),
            client.PERMISSION: _("The credential does not have this scope."),
            client.UNSUPPORTED: _("This version of BillCraft has no change notifications, or the address is wrong."),
        }.get(reason, _("There is no BillCraft server at this address."))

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

    @api.constrains("enabled", "notify", "address", "credential")
    def _check_enabled(self):
        for routing in self:
            # Without both, BillCraft fetches the uploads itself.
            if (routing.notify or routing.address or routing.credential) and not (
                    routing.address and routing.credential):
                raise ValidationError(self.env._("Enter the address of BillCraft and a credential."))

    def action_check(self):
        """Asks BillCraft whether it accepts the credential."""
        self.ensure_one()
        self.check_access("write")
        if not self.address or not self.credential:
            raise UserError(self.env._("Enter the address of BillCraft and a credential."))
        upload = client.check(self.address, self.credential)
        notify = client.notify(self.address, self.credential, str(self.company_id.id))
        works = self.env._("Works")
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "type": "danger" if upload and notify else "warning" if upload or notify else "success",
                "sticky": bool(upload or notify),
                "message": self.env._(
                    "Uploads: %(upload)s Change notifications: %(notify)s",
                    upload=self._billcraft_problem(upload) or f"{works}.",
                    notify=self._billcraft_problem(notify) or f"{works}."),
            },
        }

    @api.model
    def _billcraft_for(self, company):
        """The active settings of the company, with all rights. Branches have their own."""
        return self.sudo().search([("company_id", "=", company.id), ("enabled", "=", True)])

    def _billcraft_inbox(self):
        return f"{self.address}/#/inbox"

    def _billcraft_refuse(self):
        """Refuses a new vendor bill, with a link to BillCraft."""
        if not self.address:
            raise UserError(self.env._(
                "Vendor bills of %s go through BillCraft. Use the Upload button for the PDF, and the draft appears here "
                "after the review.", self.company_id.name))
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
