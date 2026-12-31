from odoo import api, models
from odoo.exceptions import AccessError

from .. import overview

RECENT = 10


class BillcraftPage(models.AbstractModel):
    """What the BillCraft page shows. The browser only talks to Odoo, so it never gets a credential."""
    _name = "billcraft.page"
    _description = "BillCraft Page"

    @api.model
    def _billcraft_check(self, company):
        """Only for people who can read the vendor bills of the company.

        Others can have access to some documents, for example to customer invoices. These rights are the ones for the
        uploads, see ir.access.csv.
        """
        self.env["account.move"].check_access("read")
        self.env["billcraft.upload"].check_access("read")
        if company not in self.env.companies:
            raise AccessError(self.env._("You cannot use this company."))

    @api.model
    def _billcraft_state(self, company):
        """Everything on the page, for one of the active companies."""
        self._billcraft_check(company)
        connection = self.env["billcraft.connection"]._billcraft_of(company)
        routing = self.env["billcraft.routing"]._billcraft_for(company)
        notify = self.env["billcraft.routing"].sudo().search([("company_id", "=", company.id), ("notify", "=", True)])
        uploads = self.env["billcraft.upload"].search([("company_id", "=", company.id)], limit=RECENT)
        return {
            "companies": [{"id": str(found.id), "name": found.name} for found in self.env.companies],
            "company": str(company.id),
            "connection": {
                "state": "active" if connection._billcraft_active() else "away" if connection.seen else "never",
                "seen": overview.moment(connection.seen),
                "problem": notify.notify_result or None,
            },
            "overview": overview.describe(connection.overview, connection.overview_at),
            "inbox": routing._billcraft_inbox() if routing.address else None,
            "uploads": {
                "allowed": self.env["account.move"].has_access("create"),
                "possible": bool(routing) or connection._billcraft_takes_uploads(),
                "recent": [upload._billcraft_summary() for upload in uploads],
            },
        }
