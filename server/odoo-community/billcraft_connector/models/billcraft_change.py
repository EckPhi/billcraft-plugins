"""Tells BillCraft that something changed in Odoo, so that it does not wait for its next scheduled read."""
import logging
import uuid
from datetime import timedelta

from odoo import api, fields, models

from .. import client, unlinked, vendors
from ..routing import is_billcraft
from . import billcraft_connection

_logger = logging.getLogger(__name__)

KEY = "billcraft.change"
# After this many failures, BillCraft's own scheduled read finds the change.
ATTEMPTS = billcraft_connection.ATTEMPTS
PAUSE = timedelta(minutes=5)
ROWS = 1000


class BillcraftChange(models.Model):
    """What BillCraft should read again.

    A row is stored in the same transaction as what it describes, so a rolled back transaction reports nothing. The
    scheduled action sends it, or BillCraft fetches it, see billcraft_connection.py. BillCraft then reads the data itself through the controllers of this module.
    """
    _name = "billcraft.change"
    _description = "BillCraft Change"
    _order = "id"

    company_id = fields.Many2one("res.company", required=True, index=True, ondelete="cascade")
    # Numbers instead of links, because the records can be deleted by now.
    journal_number = fields.Integer()
    booking_date = fields.Date()
    bill_number = fields.Integer()
    vendor_number = fields.Integer()
    attempts = fields.Integer()
    # The position in the list that BillCraft reads. 0 until the row was sent.
    position = fields.Integer()
    # Instead of a change, something that a person asks BillCraft to do.
    kind = fields.Char()
    upload_id = fields.Many2one("billcraft.upload", "BillCraft Upload", index="btree_not_null", ondelete="cascade")
    link_id = fields.Many2one("billcraft.link", "BillCraft Link", index="btree_not_null", ondelete="cascade")
    # How many of BillCraft's invoices to leave out of the list.
    skip = fields.Integer()
    # The same for its vendors, and what a person asks it to do with one.
    reference = fields.Char()
    vendor_request_id = fields.Many2one("billcraft.vendor.request", index="btree_not_null", ondelete="cascade")
    # Row IDs can repeat after a database was restored.
    token = fields.Char(index="btree_not_null")

    @api.model
    @api.ormcache()
    def _billcraft_companies(self):
        """The companies that report their changes. Cached, because every booking asks."""
        routings = self.env["billcraft.routing"].sudo().search([("notify", "=", True)])
        connections = self.env["billcraft.connection"].sudo().search([("epoch", "!=", False)])
        return frozenset((routings.company_id | connections.company_id).ids)

    @api.model
    @api.ormcache()
    def _billcraft_vendor_companies(self):
        """The companies whose suppliers BillCraft follows."""
        connections = self.env["billcraft.connection"].sudo().search([("epoch", "!=", False)])
        return frozenset(connections.filtered(lambda found: found._billcraft_accepts(vendors.FIND)).company_id.ids)

    @api.model
    def _billcraft_note_vendors(self, partners):
        """Notes suppliers for every company that can use them."""
        companies = self._billcraft_vendor_companies()
        if is_billcraft(self.env):
            # It knows its own changes. The BillCraft of another company does not.
            companies -= {self.env.company.id}
        # A branch can use the contacts of the companies above it.
        self._billcraft_collect({
            (company.id, 0, None, 0, partner.id) for company in self.env["res.company"].sudo().browse(sorted(companies)) for partner in partners
            if not partner.company_id or partner.company_id in company.parent_ids})

    @api.model
    def _billcraft_note(self, *, statements=(), bills=(), periods=()):
        """Notes statement lines, vendor bills, and periods as tuples of company, journal and date."""
        companies = self._billcraft_companies()
        if not companies:
            return
        found = {(company, journal, day, 0, 0) for company, journal, day in periods if company in companies}
        for line in statements:
            if line.company_id.id in companies and line.journal_id.type == "bank":
                found.add((line.company_id.id, line.journal_id.id, line.date, 0, 0))
        # BillCraft's own changes are no news.
        for bill in bills if not is_billcraft(self.env) else ():
            if bill.move_type in ("in_invoice", "in_refund") and bill.company_id.id in companies:
                found.add((bill.company_id.id, 0, None, bill.id, 0))
        self._billcraft_collect(found)

    @api.model
    def _billcraft_collect(self, found):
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
            {"company_id": company, "journal_number": journal, "booking_date": day, "bill_number": bill,
             "vendor_number": vendor}
            for company, journal, day, bill, vendor in found])
        self.env.flush_all()
        companies = {company for company, *_rest, vendor in found if not vendor}
        if self.env["billcraft.routing"].sudo().search_count(
                [("notify", "=", True), ("company_id", "in", list(companies))], limit=1):
            self.env.ref("billcraft_connector.cron_notify").sudo()._trigger()

    @api.model
    def _billcraft_ask(self, upload):
        """Queues an upload for BillCraft, unless it is already waiting."""
        if not self.sudo().search_count([("upload_id", "=", upload.id)], limit=1):
            self.sudo().create({"company_id": upload.company_id.id, "kind": client.UPLOAD_REQUEST,
                                "upload_id": upload.id, "token": uuid.uuid4().hex})

    @api.model
    def _billcraft_request(self, company, kind, **values):
        """Queues another request for BillCraft."""
        self.sudo().create({"company_id": company.id, "kind": kind, "token": uuid.uuid4().hex, **values})

    def _billcraft_input(self):
        """What BillCraft needs to know about this request, or None if it is obsolete."""
        self.ensure_one()
        if self.kind == client.UPLOAD_REQUEST:
            wanted = self.upload_id.state in ("waiting", "failed")
            return self.upload_id._billcraft_describe() if wanted else None
        if self.kind == unlinked.FIND:
            return self.env["billcraft.link"]._billcraft_describe_search(self)
        if self.kind == unlinked.LINK:
            return self.link_id._billcraft_describe()
        if self.kind == vendors.FIND:
            skipped = vendors.skips(self.reference)
            return {"skip_waiting": skipped["waiting"], "skip_billcraft": skipped["billcraft"]}
        return self.vendor_request_id._billcraft_describe() if self.vendor_request_id else None

    def _billcraft_answered(self, result):
        """Stores the result of this request."""
        self.ensure_one()
        if self.kind == client.UPLOAD_REQUEST:
            self.upload_id._billcraft_fetched(result)
        elif self.kind == unlinked.FIND:
            connection = self.env["billcraft.connection"]._billcraft_of(self.company_id)
            if connection._billcraft_accepts(unlinked.FIND):
                connection.write(unlinked.received(result))
        elif self.kind == unlinked.LINK:
            self.link_id._billcraft_answered(result)
        elif self.kind == vendors.FIND:
            connection = self.env["billcraft.connection"]._billcraft_of(self.company_id)
            if connection._billcraft_accepts(vendors.FIND):
                connection.write(vendors.received(self.reference, result))
        elif self.vendor_request_id:
            self.vendor_request_id._billcraft_answered(result)

    def _billcraft_combine(self, limit):
        return client.combine((
            (row.id, str(row.journal_number), row.booking_date, str(row.bill_number) if row.bill_number else None)
            for row in self), limit)

    @api.model
    def _cron_notify(self):
        self = self.sudo()  # noqa: PLW0642
        self.env["billcraft.connection"]._billcraft_tidy()
        settings = self.env["billcraft.routing"].sudo().search([("notify", "=", True)])
        self.search([("company_id", "not in", list(self._billcraft_companies())), ("kind", "=", False)]).unlink()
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
        rows = self.search([("company_id", "=", routing.company_id.id), ("kind", "=", False),
                            ("vendor_number", "=", 0), ("attempts", "<", ATTEMPTS)], limit=ROWS)
        if not rows:
            return False
        cron = self.env.ref("billcraft_connector.cron_notify").sudo()
        now = fields.Datetime.now()
        connection = self.env["billcraft.connection"]._billcraft_of(routing.company_id)
        if connection._billcraft_active():
            # BillCraft fetches the changes itself. If it stops, they are sent after all.
            cron._trigger(at=now + PAUSE)
            return False
        if routing.notify_result in client.TEMPORARY and routing.notified_at + PAUSE > now:
            cron._trigger(at=routing.notified_at + PAUSE)
            return False
        periods, bills, covered = rows._billcraft_combine(client.MAX_ITEMS)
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
        # BillCraft can still come back for them.
        kept = bool(connection.exists().epoch)
        if reason in client.TEMPORARY:
            for attempts, failed in rows.grouped("attempts").items():
                failed.attempts = attempts + 1
            if not kept:
                rows.filtered(lambda row: row.attempts >= ATTEMPTS).unlink()
            cron._trigger(at=now + PAUSE)
        elif kept:
            # Sent, but maybe to another BillCraft than the one that reads the list.
            rows.attempts = ATTEMPTS
        else:
            # Another attempt cannot help until an administrator changes the settings.
            rows.unlink()
        if reason:
            _logger.info("BillCraft notification for company %s failed: %s", company, reason)
        routing.write({"notify_result": reason, "notified_at": now})
        self.env.cr.commit()
        return not reason
