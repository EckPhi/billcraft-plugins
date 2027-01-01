"""The vendor sync on the BillCraft page. BillCraft compares and decides, and people here answer its questions.

A value of BillCraft is saved in Odoo with the rights of the person. Everything else is a request to BillCraft, which
checks it once more against what the person saw.
"""
import json
import time

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from .. import overview, vendors

CHANGES_CONTACTS = "base.group_partner_manager"
OPTIONS = [(vendors.WAITING, "Waiting"), (vendors.DONE, "Done"), (vendors.FAILED, "Failed")]


class BillcraftVendorRequest(models.Model):
    """What somebody asked BillCraft to do with a vendor. Only administrators can read this table."""
    _name = "billcraft.vendor.request"
    _description = "BillCraft Vendor Request"
    _order = "changed_at desc, id desc"
    _rec_name = "title"

    company_id = fields.Many2one("res.company", required=True, readonly=True, index=True, ondelete="cascade")
    kind = fields.Char("Request", required=True, readonly=True)
    title = fields.Char("Supplier", readonly=True)
    input = fields.Text(required=True, readonly=True)
    person_id = fields.Many2one("res.users", "Asked By", readonly=True, ondelete="set null")
    state = fields.Selection(OPTIONS, required=True, default=vendors.WAITING, readonly=True)
    reason = fields.Char(readonly=True)
    # Unix time, because it is compared with the time of BillCraft's list.
    changed_at = fields.Float(readonly=True, digits=(16, 3))

    # For the page

    @api.model
    def _billcraft_asked(self, company):
        return [{"id": str(row.id), "kind": row.kind, "title": row.title, "input": row.input, "state": row.state, "reason": row.reason or None,
                 "person": row.person_id.name or None, "at": row.changed_at}
                for row in self.sudo().search([("company_id", "=", company.id)], limit=500)]

    @api.model
    def _billcraft_may_change(self):
        """Others can only change their own contact."""
        return self.env.user.has_group(CHANGES_CONTACTS)

    @api.model
    def _billcraft_may_change_accounts(self):
        banks = self.env["res.partner.bank"]
        return banks.has_access("write") and banks.has_access("create")

    @api.model
    def _billcraft_state(self, company):
        """What needs a person, and what only one side has."""
        self.env["billcraft.page"]._billcraft_check(company)
        connection = self.env["billcraft.connection"]._billcraft_of(company)
        if not connection._billcraft_accepts(vendors.FIND):
            return {"state": "off" if connection.seen else "hidden"}
        if not self._billcraft_may_change():
            return {"state": "limited"}
        self = self.with_company(company)  # noqa: PLW0642
        asked = self._billcraft_asked(company)
        waiting = self._billcraft_is_waiting(company)
        found = vendors.describe(
            connection.vendors, connection.vendors_problem, connection.vendors_at, waiting, connection._billcraft_active(), asked,
            self._billcraft_suppliers)
        found.update(
            bank=self._billcraft_may_change_accounts(), create=self.env["res.partner"].has_access("create"),
            without=self._billcraft_without_vendor(connection.vendors, asked) if connection.vendors else None,
            requests=[{**{name: row[name] for name in ("id", "kind", "title", "state", "reason", "person")}, "at": overview.moment(row["at"])}
                      for row in vendors.recent(asked)])
        return found

    @api.model
    def _billcraft_is_waiting(self, company):
        """Whether BillCraft still has to send its list."""
        return bool(self.env["billcraft.change"].sudo().search_count([
            ("company_id", "=", company.id), ("kind", "=", vendors.FIND)], limit=1))

    @api.model
    def _billcraft_suppliers(self, ids):
        found = {}
        for id in ids:
            if partner := self.env["res.partner"]._billcraft_vendor(id):
                values = partner._billcraft_vendor_snapshot()["values"]
                found[id] = {"id": id, "record": str(partner.id), "name": values["name"], "values": values}
        return found

    @api.model
    def _billcraft_without_vendor(self, found, asked):
        """The suppliers of Odoo that BillCraft does not have as far as it said, the newest first."""
        partners = self.env["res.partner"]
        ids = [str(id) for id in partners.search(partners._billcraft_vendor_domain(), order="id desc").ids]
        left, similar = vendors.without_vendor(found, asked, ids)
        pending = vendors.pending(asked)
        shown = []
        for partner in partners.browse([int(id) for id in left[:vendors.SHOWN]]):
            snapshot = partner._billcraft_vendor_snapshot()
            shown.append({
                "id": snapshot["id"], "record": snapshot["id"], "name": snapshot["values"]["name"], "version": snapshot["revision"],
                "asked": snapshot["id"] in pending, "matches": similar.get(snapshot["id"], []),
                "details": [[field, vendors.value(field, snapshot["values"])] for field in ("vat_id", "postal_address")]})
        return {"count": len(left), "suppliers": shown}

    # What people do

    @api.model
    def _billcraft_prepare(self, company, kind=vendors.FIND):
        """The locked connection, if the person and BillCraft allow it."""
        self.env["billcraft.page"]._billcraft_check(company)
        _ = self.env._
        if not self._billcraft_may_change():
            raise AccessError(_("You need the right to change all contacts."))
        connection = self.env["billcraft.connection"]._billcraft_of(company)
        if not connection._billcraft_accepts(kind):
            raise UserError(_("The vendor sync is off. An administrator can turn it on in BillCraft, on the page of the Odoo plugin."))
        # BillCraft can be sending a result right now.
        connection._billcraft_lock()
        return connection

    @api.model
    def _billcraft_search(self, company, waiting=0, billcraft=0):
        """Asks BillCraft for its list, after the first entries of both parts."""
        self._billcraft_prepare(company)
        self._billcraft_ask_for_list(company, vendors.reference(waiting, billcraft))
        return {}

    @api.model
    def _billcraft_ask_for_list(self, company, reference):
        """One list at a time. The latest wish counts. BillCraft can already be answering with what was there before."""
        changes = self.env["billcraft.change"].sudo()
        changes.search([("company_id", "=", company.id), ("kind", "=", vendors.FIND), ("position", "=", 0)]).unlink()
        changes._billcraft_request(company, vendors.FIND, reference=reference)

    @api.model
    def _billcraft_ask_again(self, company):
        """What the page shows is no longer up to date."""
        found = self.env["billcraft.connection"]._billcraft_of(company).vendors
        skipped = json.loads(found)["skipped"] if found else {"waiting": 0, "billcraft": 0}
        self._billcraft_ask_for_list(company, vendors.reference(**skipped))

    @api.model
    def _billcraft_ask(self, company, kind, title, **input):
        """Queues an action for BillCraft, unless it is working on the same vendor or supplier."""
        self._billcraft_check_free(company, vendors.subjects(kind, input))
        self._billcraft_forget(company)
        row = self.sudo().create({
            "company_id": company.id, "kind": kind, "title": title, "input": json.dumps(input), "person_id": self.env.uid, "changed_at": time.time()})
        self.env["billcraft.change"]._billcraft_request(company, kind, vendor_request_id=row.id)
        return {"changed": False}

    @api.model
    def _billcraft_check_free(self, company, subjects):
        if subjects & vendors.pending(self._billcraft_asked(company)):
            raise UserError(self.env._("BillCraft is still working on this supplier."))

    @api.model
    def _billcraft_start(self, company, chosen):
        """Starts the sync of vendors whose differences the person has seen."""
        connection = self._billcraft_prepare(company, vendors.START)
        found = [vendors.chosen_entry(connection.vendors, item.get("vendor"), item.get("version")) for item in chosen]
        if not found or any(item is None or item["condition"] != "start" for item in found):
            return {"changed": True}
        title = found[0]["name"] if len(found) == 1 else self.env._("%s suppliers", len(found))
        return self._billcraft_ask(company, vendors.START, title, vendors=[{"vendor": item["vendor"], "version": item["version"]} for item in found])

    @api.model
    def _billcraft_current(self, company, entry, field):
        """The supplier of an entry, and the value in Odoo now."""
        partner = self.env["res.partner"].with_company(company)._billcraft_vendor(entry["record"])
        return partner, vendors.value(field, partner._billcraft_vendor_snapshot()["values"]) if partner else None

    @api.model
    def _billcraft_keep(self, company, vendor, field, billcraft, erp):
        """BillCraft takes the value of Odoo."""
        connection = self._billcraft_prepare(company, vendors.KEEP)
        found = vendors.chosen_detail(connection.vendors, vendor, field, billcraft, erp)
        if not found or self._billcraft_current(company, found[0], field)[1] != erp:
            return {"changed": True}
        return self._billcraft_ask(company, vendors.KEEP, found[0]["name"], vendor=vendor, field=field, billcraft=billcraft, erp=erp)

    @api.model
    def _billcraft_save(self, company, vendor, field, billcraft, erp):
        """Saves the value of BillCraft in Odoo. This is also how a person confirms another bank account."""
        connection = self._billcraft_prepare(company)
        _ = self.env._
        found = vendors.chosen_detail(connection.vendors, vendor, field, billcraft, erp)
        if not found:
            return {"changed": True}
        entry, detail = found
        partner, current = self._billcraft_current(company, entry, field)
        if not partner:
            return {"changed": True}
        values = vendors.update_of(detail)
        if entry["condition"] not in ("decide", "waiting") or detail["step"] not in ("conflict", "to_erp") or values is None:
            raise UserError(_("Enter this value in Odoo."))
        if vendors.changes_accounts(values) and not self._billcraft_may_change_accounts():
            raise AccessError(_("You need the right to change bank accounts."))
        if current != erp:
            return {"changed": True}
        if vendors.changes_accounts(values) and not vendors.is_current(connection.vendors, self._billcraft_is_waiting(company), connection._billcraft_active()):
            raise UserError(_("BillCraft has to compare the supplier again before you can confirm its bank account. Select Check again."))
        partner._billcraft_vendor_save(values)
        self._billcraft_ask_again(company)
        return {"changed": False}

    @api.model
    def _billcraft_link(self, company, vendor, version, record):
        """Links a vendor of BillCraft with a supplier. BillCraft then compares them, and nothing changes before the start."""
        connection = self._billcraft_prepare(company, vendors.LINK)
        found = vendors.chosen_vendor(connection.vendors, vendor, version, self._billcraft_asked(company))
        if not found or not self.env["res.partner"].with_company(company)._billcraft_vendor(record):
            return {"changed": True}
        return self._billcraft_ask(company, vendors.LINK, found["name"], vendor=vendor, version=version, record=record)

    @api.model
    def _billcraft_create_supplier(self, company, vendor, version):
        """Creates a supplier from a vendor of BillCraft with the rights of the person, and links both."""
        connection = self._billcraft_prepare(company, vendors.LINK)
        found = vendors.chosen_vendor(connection.vendors, vendor, version, self._billcraft_asked(company))
        if not found:
            return {"changed": True}
        self._billcraft_check_free(company, {vendor})
        values, left = vendors.new_supplier(found)
        record = str(self.env["res.partner"].with_company(company)._billcraft_vendor_create(values).id)
        return {**self._billcraft_ask(company, vendors.LINK, found["name"], vendor=vendor, version=version, record=record), "record": record, "left": left}

    @api.model
    def _billcraft_create_vendor(self, company, record, version):
        """Creates a vendor in BillCraft from a supplier."""
        self._billcraft_prepare(company, vendors.CREATE)
        partner = self.env["res.partner"].with_company(company)._billcraft_vendor(record)
        if not partner or partner._billcraft_vendor_snapshot()["revision"] != version:
            return {"changed": True}
        return self._billcraft_ask(company, vendors.CREATE, partner.name or partner.display_name, record=record, version=version)

    # For BillCraft

    def _billcraft_describe(self):
        """The input of an action, or None if it is no longer wanted."""
        if self.state != vendors.WAITING:
            return None
        # The request can have waited for long.
        person = self.person_id
        if not person.active or self.company_id not in person.company_ids or not person.has_group(CHANGES_CONTACTS):
            self._billcraft_settle(vendors.FAILED, vendors.NO_RIGHT)
            return None
        return json.loads(self.input)

    def _billcraft_settle(self, state, reason):
        self.write({"state": state, "reason": reason, "changed_at": time.time()})

    @api.model
    def _billcraft_give_up(self, company, reason):
        """Ends the requests that still wait, so that nobody is surprised by them later."""
        if rows := self.sudo().search([("company_id", "=", company.id), ("state", "=", vendors.WAITING)]):
            rows._billcraft_settle(vendors.FAILED, reason)
        self.env["billcraft.change"].sudo().search([("company_id", "=", company.id), ("kind", "in", vendors.ACTIONS)]).unlink()
        self._billcraft_forget(company)

    @api.model
    def _billcraft_forget(self, company):
        self.sudo().search([("company_id", "=", company.id), ("state", "!=", vendors.WAITING),
                            ("changed_at", "<", time.time() - vendors.KEEP_REQUESTS)]).unlink()

    def _billcraft_answered(self, result):
        if self.state != vendors.WAITING:
            return
        self._billcraft_settle(*vendors.outcome(result))
        self._billcraft_ask_again(self.company_id)
