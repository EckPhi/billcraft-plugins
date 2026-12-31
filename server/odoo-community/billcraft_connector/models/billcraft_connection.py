"""The live connection. BillCraft asks for changes, and the request waits here until there is one.

BillCraft opens it, so it also works where Odoo cannot reach BillCraft. The changes come from billcraft_change.py,
together with what people in Odoo ask BillCraft to do. A row gets its position only when it is sent, so a transaction
that commits late cannot end up behind a position that BillCraft has already confirmed.
"""
import time
import uuid

from werkzeug.exceptions import BadRequest, Conflict

from odoo import api, fields, models
from odoo.tools import config

from .. import client, overview, unlinked, vendors

# Web servers commonly end a request after 30 seconds or more.
MAX_WAIT = 25
# A reader that asks again within this time keeps the list. Another BillCraft would take its changes away.
RESERVED = 60
# As long as BillCraft asks, Odoo does not also send notifications.
ACTIVE = 300
ROWS = 500
# A file name can be long, and BillCraft limits the size of an answer.
REQUESTS = 100
# Transactions that began before the list store nothing in it. After this time, BillCraft reads everything once more.
OVERLAP = 300
# BillCraft reads everything again if it was away for longer, or if more has changed.
MAX_AGE = 7 * 24 * 3600
MAX_ROWS = 10_000
# After this many failures, a change is no longer sent as a notification.
ATTEMPTS = 5
NO_OVERVIEW = {"overview": False, "overview_at": 0, **unlinked.NOTHING, **vendors.NOTHING}


def batch(position, periods=(), bills=(), requests=(), suppliers=(), reset=False):
    # An earlier BillCraft, which does not sync vendors, does not know them.
    return {"position": position, "reset": reset, "bank_periods": list(periods), "invoices": list(bills),
            **({"vendors": list(suppliers)} if suppliers else {}), "requests": list(requests)}


class BillcraftConnection(models.Model):
    """How far BillCraft has read the changes of a company. Only administrators can read this table."""
    _name = "billcraft.connection"
    _description = "BillCraft Connection"
    _rec_name = "company_id"
    _log_access = False

    company_id = fields.Many2one("res.company", required=True, readonly=True, ondelete="cascade")
    # Without an epoch, nobody reads the list, so nothing is stored for it.
    epoch = fields.Char("List", readonly=True)
    handed = fields.Integer("Last Position Sent", readonly=True)
    confirmed = fields.Integer("Last Position Confirmed", readonly=True)
    reader = fields.Char(readonly=True)
    accepts = fields.Char("Accepted Requests", readonly=True)
    turn = fields.Char("Waiting Request", readonly=True)
    # Unix time, because these are compared with a precision that a person does not need.
    waiting_until = fields.Float(readonly=True, digits=(16, 3))
    seen = fields.Float("Last Contact", readonly=True, digits=(16, 3))
    again_at = fields.Float("Read Everything Again At", readonly=True, digits=(16, 3))

    # What is open in BillCraft, for the page. Loaded only when needed, because waiting requests read the others often.
    overview = fields.Text("Open Work", readonly=True, prefetch=False)
    overview_at = fields.Float("Open Work Received", readonly=True, digits=(16, 3))
    # BillCraft's invoices without a record, see billcraft_link.py.
    unlinked = fields.Text("Bills to Link", readonly=True, prefetch=False)
    unlinked_at = fields.Float("Bills to Link Received", readonly=True, digits=(16, 3))
    unlinked_problem = fields.Char("Problem with the Bills to Link", readonly=True)

    # What needs a person in the vendor sync, see billcraft_vendor_request.py.
    vendors = fields.Text("Suppliers to Check", readonly=True, prefetch=False)
    vendors_at = fields.Float("Suppliers to Check Received", readonly=True, digits=(16, 3))
    vendors_problem = fields.Char("Problem with the Suppliers to Check", readonly=True)

    _company_unique = models.Constraint("UNIQUE(company_id)", "The company already has a connection.")

    @api.model
    def _billcraft_of(self, company):
        return self.sudo().search([("company_id", "=", company.id)])

    def _billcraft_active(self):
        return bool(self.epoch) and time.time() - self.seen < ACTIVE

    def _billcraft_accepts(self, kind):
        return kind in (self.accepts or "").split()

    def _billcraft_takes_uploads(self):
        """Whether a BillCraft fetches uploads. It can be away, because files also wait after its list has ended."""
        return self._billcraft_accepts(client.UPLOAD_REQUEST)

    @api.model
    def _billcraft_store_overview(self, reader, found):
        """Replaces what is open in BillCraft. None deletes it."""
        connection = self._billcraft_of(self.env.company)
        if connection:
            connection._billcraft_lock()
        if not connection or connection.reader != reader:
            raise Conflict("This BillCraft does not read the changes of this company.")
        try:
            content = found is not None and overview.clean(found)
        except ValueError:
            raise BadRequest("overview is invalid.")
        connection.write({"overview": content, "overview_at": time.time()})

    @api.model
    def _billcraft_limit(self):
        """How many requests may wait at the same time, in this database. The others need free workers."""
        limit = self.env["ir.config_parameter"].sudo().get_str("billcraft.waiting_requests")
        if limit and limit.isdigit():
            return int(limit)
        # A worker process or thread serves nobody else meanwhile.
        return (config["workers"] or config.max_http_threads) // 3

    def _billcraft_restart(self):
        """Start a new transaction, to see what others have saved."""
        self.env.cr.commit()
        self.env.invalidate_all()

    @api.model
    def _billcraft_read(self, reader, position, wait, accepts):
        """What is new after the position."""
        self = self.sudo()  # noqa: PLW0642
        turn = uuid.uuid4().hex
        connection, known = self._billcraft_start(reader, position, accepts, turn)
        if not known:
            return batch(f"{connection.epoch}:0", reset=True)
        try:
            end = time.monotonic() + (wait if wait and connection._billcraft_may_wait(turn, wait) else 0)
            while True:
                # Every look is a transaction of its own. In between, nothing is open or locked.
                connection._billcraft_restart()
                if found := connection._billcraft_take(position, turn, accepts):
                    return found
                connection._billcraft_restart()
                left = end - time.monotonic()
                if left <= 0:
                    return batch(position)
                time.sleep(min(1, left))
        finally:
            # A newer request of the same reader has another turn.
            self.env.cr.rollback()
            self.env.invalidate_all()
            connection._billcraft_update(turn, turn=None, waiting_until=0, seen=time.time())

    def _billcraft_update(self, own_turn, **values):
        """Saves values as long as this request has the turn."""
        assignments = ", ".join(f"{name} = %s" for name in values)
        self.env.cr.execute(
            f"UPDATE billcraft_connection SET {assignments} WHERE id = %s AND turn = %s",
            [*values.values(), self.id, own_turn])
        self._billcraft_restart()

    def _billcraft_lock(self):
        """Locks the row. This can start a new transaction, so read the other records afterwards.

        Fails if somebody else changed the row since the transaction began. Odoo then repeats the request.
        """
        for _attempt in range(20):
            if self.try_lock_for_update():
                return
            self._billcraft_restart()
            time.sleep(0.1)
        self.lock_for_update()

    @api.model
    def _billcraft_start(self, reader, position, accepts, turn):
        """Confirms the position and takes the turn. Returns the connection, and whether the position is known."""
        connection = self._billcraft_of(self.env.company) or self.create({"company_id": self.env.company.id})
        connection._billcraft_lock()
        if connection.reader and connection.reader != reader and time.time() - connection.seen < RESERVED:
            raise Conflict("Another BillCraft reads the changes of this company.")
        epoch, _, number = (position or "").rpartition(":")
        number = int(number) if number.isascii() and number.isdigit() and len(number) < 10 else -1
        again = bool(connection.again_at) and connection.again_at <= time.time()
        known = (bool(epoch) and epoch == connection.epoch and not again
                 and connection.confirmed <= number <= connection.handed)
        if unlinked.LINK not in accepts:
            self.env["billcraft.link"]._billcraft_give_up(connection.company_id, "not_allowed")
        if vendors.FIND not in accepts:
            self.env["billcraft.vendor.request"]._billcraft_give_up(connection.company_id, "not_allowed")
        rows = self.env["billcraft.change"].sudo().search([("company_id", "=", connection.company_id.id)])
        values = {"reader": reader, "accepts": " ".join(accepts), "waiting_until": 0, "seen": time.time()}
        if unlinked.FIND not in accepts:
            # An administrator of BillCraft does not allow it, or no longer.
            values.update(unlinked.NOTHING)
        if vendors.FIND not in accepts:
            values.update(vendors.NOTHING)
            # BillCraft reads all suppliers when the sync is turned on again.
            off = rows.filtered("vendor_number")
            rows -= off
            off.unlink()
        if connection._billcraft_accepts(vendors.FIND) != (vendors.FIND in accepts):
            self.env.transaction.invalidate_ormcache()
        if known:
            values.update(turn=turn, confirmed=number)
            done = rows.filtered(lambda row: not row.kind and 0 < row.position <= number)
            # BillCraft has not saved these, so they are sent again.
            lost = rows.filtered(lambda row: row.position > number)
        else:
            # BillCraft reads everything after this answer, so the changes until now are no longer needed.
            values.update(turn=False, epoch=uuid.uuid4().hex[:12], handed=0, confirmed=0)
            if connection.reader != reader:
                # This can be another BillCraft. It sends its own open work, or cannot.
                values.update(NO_OVERVIEW)
            done = rows.filtered(lambda row: not row.kind)
            lost = rows.filtered("position") - done
            if again:
                values["again_at"] = 0
            if not connection.epoch:
                values["again_at"] = time.time() + OVERLAP
                self.env.transaction.invalidate_ormcache()
        done.unlink()
        lost.position = 0
        connection.write(values)
        self._billcraft_restart()
        return connection, known

    def _billcraft_may_wait(self, turn, wait):
        """Reserves one of the waiting places, unless all are taken."""
        self._billcraft_update(turn, waiting_until=time.time() + wait + 5)
        # Counted after the own one is visible. So two at once can both give up, but never both go on.
        if self.search_count([("waiting_until", ">", time.time())]) <= self._billcraft_limit():
            return True
        self._billcraft_update(turn, waiting_until=0)
        return False

    def _billcraft_take(self, position, turn, accepts):
        """The next batch, or None if there is nothing yet."""
        if self.turn != turn:
            # This BillCraft has asked again, so nobody waits for this answer.
            return batch(position)
        domain = [("company_id", "=", self.company_id.id), ("position", "=", 0),
                  ("kind", "in", [False, *accepts])]
        changes = self.env["billcraft.change"].sudo()
        if not changes.search_count(domain, limit=1):
            return None
        self._billcraft_lock()
        if self.turn != turn:
            return batch(position)
        rows = changes.search(domain, limit=ROWS)
        rows -= rows.filtered("kind")[REQUESTS:]
        if not rows:
            return None
        requests = []
        for row in rows.filtered("kind"):
            if (input := row._billcraft_input()) is not None:
                requests.append({"id": row.token, "kind": row.kind, "input": input})
            else:
                rows -= row
                row.unlink()
        self.handed += 1
        rows.position = self.handed
        periods, bills, _covered = rows.filtered(lambda row: not row.kind and not row.vendor_number)._billcraft_combine(ROWS)
        suppliers = dict.fromkeys(str(row.vendor_number) for row in rows if row.vendor_number)
        result = batch(f"{self.epoch}:{self.handed}", periods, bills, requests, suppliers)
        self._billcraft_restart()
        return result

    @api.model
    def _billcraft_finish(self, results):
        """Stores the results of requests. A repeated result, or one of a request that is gone, changes nothing."""
        for result in results:
            row = self.env["billcraft.change"].sudo().search(
                [("company_id", "=", self.env.company.id), ("token", "=", result["request"])])
            if row:
                row._billcraft_answered(result)
                row.exists().unlink()

    @api.model
    def _billcraft_tidy(self):
        """Stops storing changes for a BillCraft that stays away. If it returns, it reads everything again."""
        for connection in self.sudo().search([("epoch", "!=", False)]):
            rows = self.env["billcraft.change"].sudo().search(
                [("company_id", "=", connection.company_id.id), ("kind", "=", False)])
            if time.time() - connection.seen > MAX_AGE or len(rows) > MAX_ROWS:
                if self.env["billcraft.routing"].sudo().search_count(
                        [("notify", "=", True), ("company_id", "=", connection.company_id.id)], limit=1):
                    # The others are still sent as notifications.
                    rows = rows.filtered(lambda row: row.attempts >= ATTEMPTS)
                rows.unlink()
                self.env["billcraft.link"]._billcraft_give_up(connection.company_id, "unavailable")
                self.env["billcraft.vendor.request"]._billcraft_give_up(connection.company_id, "unavailable")
                connection.write({"epoch": False, **NO_OVERVIEW})
                self.env.transaction.invalidate_ormcache()
        self._billcraft_restart()

    def _billcraft_describe(self):
        """The state for the settings, for administrators."""
        _ = self.env._
        if not self.seen:
            return _("BillCraft has not connected yet. Turn on the Odoo plugin in BillCraft.")
        if not self._billcraft_active():
            return _("Not connected. BillCraft last asked for changes at %s.", fields.Datetime.to_string(
                fields.Datetime.context_timestamp(self, fields.Datetime.to_datetime(
                    time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(self.seen))))))
        if not self._billcraft_accepts(client.UPLOAD_REQUEST):
            return _("Connected, but BillCraft does not accept uploads. An administrator can allow them on the page of "
                     "the Odoo plugin in BillCraft.")
        return _("Connected")
