"""Links between bills that BillCraft and Odoo both have already, on the BillCraft page.

BillCraft lists its invoices without a record, and searches Odoo for each of them. A person compares both sides and
confirms one link. BillCraft checks it once more and saves it. Nothing changes in the bill in Odoo.
"""
import json
import time

from odoo import api, fields, models
from odoo.exceptions import UserError

from .. import overview, unlinked
from .account_move import _money

RECENT = 5


class BillcraftLink(models.Model):
    """An existing bill that a person links with a BillCraft document. Only administrators can read this table."""
    _name = "billcraft.link"
    _description = "BillCraft Link"
    _order = "changed_at desc, id desc"
    _rec_name = "title"

    company_id = fields.Many2one("res.company", required=True, readonly=True, index=True, ondelete="cascade")
    document = fields.Char("BillCraft Document", required=True, readonly=True, index=True)
    version = fields.Char("BillCraft Version", readonly=True)
    title = fields.Char("BillCraft Invoice", readonly=True)
    # A number instead of a link, because the bill can be deleted later.
    bill_number = fields.Integer("Bill ID", required=True, readonly=True, index=True)
    revision = fields.Char("Bill Revision", readonly=True)
    person_id = fields.Many2one("res.users", "Linked By", readonly=True, ondelete="set null")
    state = fields.Selection(
        [("waiting", "Waiting"), ("linked", "Linked"), ("failed", "Failed")], required=True, default="waiting", readonly=True)
    reason = fields.Char(readonly=True)
    # Unix time, because it is compared with the time of BillCraft's list.
    changed_at = fields.Float(readonly=True, digits=(16, 3))

    # For the page

    @api.model
    def _billcraft_state(self, company):
        """BillCraft's invoices without a record with their possible matches, and Odoo's bills without a document."""
        self.env["billcraft.page"]._billcraft_check(company)
        connection = self.env["billcraft.connection"]._billcraft_of(company)
        if not connection._billcraft_accepts(unlinked.FIND):
            return {"state": "off" if connection.seen else "hidden"}
        rows = self.sudo().search([("company_id", "=", company.id)], limit=unlinked.MAX_RECORDS)
        links = [{"document": row.document, "record": str(row.bill_number), "state": row.state, "reason": row.reason or None,
                  "at": row.changed_at} for row in rows]
        waiting = bool(self.env["billcraft.change"].sudo().search_count([
            ("company_id", "=", company.id), ("kind", "=", unlinked.FIND)], limit=1))
        found = unlinked.describe(
            connection.unlinked, connection.unlinked_problem, connection.unlinked_at, waiting,
            connection._billcraft_active(), links, lambda ids: self._billcraft_bills(company, ids))
        found.update(
            allowed=connection._billcraft_accepts(unlinked.LINK) and self.env["account.move"].has_access("write"),
            links=self._billcraft_recent(company, rows),
            missing=self._billcraft_missing(company, connection.unlinked, links) if connection.unlinked else None)
        return found

    @api.model
    def _billcraft_domain(self, company):
        return [("company_id", "=", company.id), ("move_type", "in", ("in_invoice", "in_refund")), ("state", "!=", "cancel")]

    @api.model
    def _billcraft_bills(self, company, ids):
        """The values of the bills with these IDs that the person can see, and the IDs of the others."""
        numbers = [int(id) for id in ids if id.isascii() and id.isdigit() and len(id) < 10]
        bills = self.env["account.move"].sudo().search([("id", "in", numbers), *self._billcraft_domain(company)]).sudo(False)
        readable = bills._filtered_access("read")
        return {str(bill.id): self._billcraft_values(bill) for bill in readable}, {str(id) for id in (bills - readable).ids}

    @api.model
    def _billcraft_values(self, bill):
        vendor = bill.commercial_partner_id.name or bill.partner_id.display_name or None
        return unlinked.record_of(bill._billcraft_content(), self._billcraft_name(bill), vendor)

    @api.model
    def _billcraft_name(self, bill):
        # A draft has no number of its own yet.
        return bill.name if bill.name and bill.name != "/" else self.env._("Draft %s", bill.id)

    @api.model
    def _billcraft_recent(self, company, rows):
        """The last links that somebody made on this page, if the person can see the bills."""
        shown = []
        for row in rows:
            bill = self.env["account.move"].search([("id", "=", row.bill_number), ("company_id", "=", company.id)])
            if bill:
                shown.append({
                    "id": str(row.id), "title": row.title, "record": str(bill.id), "name": self._billcraft_name(bill), "state": row.state,
                    "reason": row.reason or None, "person": row.person_id.name or None, "at": overview.moment(row.changed_at)})
            if len(shown) == RECENT:
                break
        return shown

    @api.model
    def _billcraft_without_document(self, company):
        """The newest bills that did not come from BillCraft."""
        return self.env["account.move"].search(
            [*self._billcraft_domain(company), ("billcraft_document", "=", False)], order="date desc, id desc", limit=unlinked.MAX_RECORDS)

    @api.model
    def _billcraft_missing(self, company, found, links):
        """The bills of Odoo that BillCraft does not have as far as it said."""
        bills = self._billcraft_without_document(company)
        left = bills.browse([int(id) for id in unlinked.unlinked_records(found, links, [str(id) for id in bills.ids])])
        return {
            "count": len(left), "more": len(bills) == unlinked.MAX_RECORDS,
            "invoices": [
                {"record": str(bill.id), "name": self._billcraft_name(bill), "invoice_number": bill.ref or None,
                 "vendor": bill.commercial_partner_id.name or None,
                 "invoice_date": str(bill.invoice_date or bill.date) if bill.invoice_date or bill.date else None,
                 "total": {name: value for name, value in _money(bill.amount_total, bill.currency_id).items() if name != "scale"}}
                for bill in left[:unlinked.SHOWN]
            ],
        }

    @api.model
    def _billcraft_prepare(self, company, kind):
        """The locked connection, if this BillCraft allows the request."""
        self.env["billcraft.page"]._billcraft_check(company)
        connection = self.env["billcraft.connection"]._billcraft_of(company)
        if not connection._billcraft_accepts(kind):
            raise UserError(self.env._("BillCraft does not allow links from Odoo. An administrator can allow them on the page of the "
                                       "Odoo plugin in BillCraft."))
        # BillCraft can be sending a result right now.
        connection._billcraft_lock()
        return connection

    @api.model
    def _billcraft_search(self, company, skip=0):
        """Asks BillCraft for its invoices without a record, after the first ones."""
        self._billcraft_prepare(company, unlinked.FIND)
        self._billcraft_ask(company, max(0, int(skip)))
        return {}

    @api.model
    def _billcraft_ask(self, company, skip):
        """One search at a time. The latest wish counts."""
        changes = self.env["billcraft.change"].sudo()
        waiting = changes.search([("company_id", "=", company.id), ("kind", "=", unlinked.FIND)])
        waiting.filtered(lambda row: not row.position).unlink()
        if not waiting.exists().filtered(lambda row: row.skip == skip):
            changes._billcraft_request(company, unlinked.FIND, skip=skip)

    @api.model
    def _billcraft_link(self, company, document, version, record, revision):
        """Asks BillCraft to link what the person has compared. Returns whether anything has changed since."""
        connection = self._billcraft_prepare(company, unlinked.LINK)
        bill = self.env["account.move"].sudo().search([("id", "=", int(record)), *self._billcraft_domain(company)]).sudo(False)
        if not bill:
            return {"changed": True}
        # Both rights, because the link makes BillCraft follow this bill.
        bill.check_access("read")
        bill.check_access("write")
        entry = unlinked.chosen(connection.unlinked, document, version, record)
        if not entry or bill._billcraft_content()["revision"] != revision:
            return {"changed": True}
        links = self.sudo()
        if links.search_count([("company_id", "=", company.id), ("state", "=", "waiting"),
                               "|", ("document", "=", document), ("bill_number", "=", bill.id)], limit=1):
            raise UserError(self.env._("Somebody else is already linking this bill."))
        row = links.create({
            "company_id": company.id, "document": document, "version": version, "bill_number": bill.id, "revision": revision,
            "title": entry["invoice_number"] or entry["vendor"], "person_id": self.env.uid, "changed_at": time.time()})
        self.env["billcraft.change"]._billcraft_request(company, unlinked.LINK, link_id=row.id)
        return {"changed": False}

    # For BillCraft

    @api.model
    def _billcraft_describe_search(self, request):
        return {"skip": request.skip, "records": [str(id) for id in self.sudo()._billcraft_without_document(request.company_id).ids]}

    def _billcraft_describe(self):
        """What BillCraft needs to know about a link, or None if it is no longer wanted."""
        if self.state != "waiting":
            return None
        # The request can have waited for long.
        if not self._billcraft_person_may():
            self._billcraft_fail(unlinked.NO_RIGHT)
            return None
        return {"document": self.document, "version": self.version, "record": str(self.bill_number), "revision": self.revision,
                "person": self.person_id.name or None}

    def _billcraft_person_may(self):
        person, company = self.person_id, self.company_id
        if not person.active or company not in person.company_ids:
            return False
        bill = self.env["account.move"].browse(self.bill_number).exists().with_user(person).with_context(allowed_company_ids=company.ids)
        return not bill or bill.has_access("read") and bill.has_access("write")

    def _billcraft_fail(self, reason):
        self.write({"state": "failed", "reason": reason, "changed_at": time.time()})

    @api.model
    def _billcraft_give_up(self, company, reason):
        """Ends the links that still wait, so that nobody is surprised by them later."""
        if rows := self.sudo().search([("company_id", "=", company.id), ("state", "=", "waiting")]):
            rows._billcraft_fail(reason)
        self.env["billcraft.change"].sudo().search([("company_id", "=", company.id), ("kind", "=", unlinked.LINK)]).unlink()

    def _billcraft_answered(self, result):
        """BillCraft's result for a link."""
        if self.state != "waiting":
            return
        state, reason = unlinked.outcome(result)
        self.write({"state": state, "reason": reason, "changed_at": time.time()})
        connection = self.env["billcraft.connection"]._billcraft_of(self.company_id)
        if state == unlinked.LINKED:
            connection.unlinked = unlinked.without(connection.unlinked, self.document)
        elif connection.unlinked:
            # Something differs from what the person saw, so BillCraft lists it again.
            self._billcraft_ask(self.company_id, json.loads(connection.unlinked)["skip"])
