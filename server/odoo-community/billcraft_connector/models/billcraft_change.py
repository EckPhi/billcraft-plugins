"""Tells BillCraft that something changed in Odoo, so that it does not wait for its next scheduled read."""
import logging
from datetime import timedelta

from odoo import api, fields, models

from .. import client
from ..routing import is_billcraft

_logger = logging.getLogger(__name__)

KEY = "billcraft.change"
# After this many failures, BillCraft's own scheduled read finds the change.
ATTEMPTS = 5
PAUSE = timedelta(minutes=5)
ROWS = 1000


class BillcraftChange(models.Model):
    """What BillCraft should read again.

    A row is stored in the same transaction as what it describes, so a rolled back transaction reports nothing. The
    scheduled action sends it. BillCraft then reads the data itself through the controllers of this module.
    """
    _name = "billcraft.change"
    _description = "BillCraft Change"
    _order = "id"

    company_id = fields.Many2one("res.company", required=True, index=True, ondelete="cascade")
    # Numbers instead of links, because the records can be deleted by now.
    journal_number = fields.Integer()
    booking_date = fields.Date()
    bill_number = fields.Integer()
    attempts = fields.Integer()

    @api.model
    @api.ormcache()
    def _billcraft_companies(self):
        """The companies that report their changes. Cached, because every booking asks."""
        return frozenset(self.env["billcraft.routing"].sudo().search([("notify", "=", True)]).company_id.ids)

    @api.model
    def _billcraft_note(self, *, statements=(), bills=(), periods=()):
        """Notes statement lines, vendor bills, and periods as tuples of company, journal and date."""
        companies = self._billcraft_companies()
        if not companies:
            return
        found = {(company, journal, day, 0) for company, journal, day in periods if company in companies}
        for line in statements:
            if line.company_id.id in companies and line.journal_id.type == "bank":
                found.add((line.company_id.id, line.journal_id.id, line.date, 0))
        # BillCraft's own changes are no news.
        for bill in bills if not is_billcraft(self.env) else ():
            if bill.move_type in ("in_invoice", "in_refund") and bill.company_id.id in companies:
                found.add((bill.company_id.id, 0, None, bill.id))
        if not found:
            return
        # Collected until the end of the transaction, because one action writes a record many times. After a rollback
        # to a savepoint without a flush, BillCraft can therefore read something again that has not changed.
        callbacks = self.env.cr.precommit
        if KEY not in callbacks.data:
            callbacks.data[KEY] = set()
            callbacks.add(self.sudo()._billcraft_store)
        callbacks.data[KEY].update(found)

    @api.model
    def _billcraft_store(self):
        """Stores the changes of a transaction together, just before its end."""
        found = self.env.cr.precommit.data.pop(KEY, ())
        # Always new rows. Updating a shared one would make simultaneous bookings fail.
        self.create([
            {"company_id": company, "journal_number": journal, "booking_date": day, "bill_number": bill}
            for company, journal, day, bill in found])
        self.env.flush_all()
        self.env.ref("billcraft_connector.cron_notify").sudo()._trigger()

    @api.model
    def _cron_notify(self):
        self = self.sudo()  # noqa: PLW0642
        settings = self.env["billcraft.routing"].sudo().search([("notify", "=", True)])
        self.search([("company_id", "not in", settings.company_id.ids)]).unlink()
        for routing in settings:
            while self._billcraft_deliver(routing):
                pass

    @api.model
    def _billcraft_deliver(self, routing):
        """Sends one notification. Returns whether to go on with the next one."""
        # Start a new transaction, to see the latest changes and settings. Hold no locks while waiting for BillCraft.
        self.env.cr.commit()
        self.env.invalidate_all()
        if not routing.exists().notify:
            return False
        rows = self.search([("company_id", "=", routing.company_id.id)], limit=ROWS)
        if not rows:
            return False
        cron = self.env.ref("billcraft_connector.cron_notify").sudo()
        now = fields.Datetime.now()
        if routing.notify_result in client.TEMPORARY and routing.notified_at + PAUSE > now:
            cron._trigger(at=routing.notified_at + PAUSE)
            return False
        periods, bills, covered = client.combine(
            (row.id, str(row.journal_number), row.booking_date, str(row.bill_number) if row.bill_number else None)
            for row in rows)
        company, address, credential = routing.company_id.id, routing.address, routing.credential
        self.env.cr.commit()
        try:
            reason = client.notify(address, credential, str(company), periods, bills)
        except ValueError:
            reason = client.CREDENTIAL
        # A new transaction again, because an administrator can have changed the settings meanwhile.
        self.env.cr.commit()
        self.env.invalidate_all()
        if (routing.exists().address, routing.exists().credential) != (address, credential):
            # This result says nothing about the new settings.
            return True
        rows = self.browse(covered).exists()
        if reason in client.TEMPORARY:
            for attempts, failed in rows.grouped("attempts").items():
                failed.attempts = attempts + 1
            rows.filtered(lambda row: row.attempts >= ATTEMPTS).unlink()
            cron._trigger(at=now + PAUSE)
        else:
            # Another attempt cannot help until an administrator changes the settings.
            rows.unlink()
        if reason:
            _logger.info("BillCraft notification for company %s failed: %s", company, reason)
        routing.write({"notify_result": reason, "notified_at": now})
        self.env.cr.commit()
        return not reason
