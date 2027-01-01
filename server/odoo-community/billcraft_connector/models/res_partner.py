"""The suppliers of Odoo for the vendor sync: the commercial partners, with their address and their first bank account."""
import hashlib
import json
import logging

from odoo import api, fields, models
from odoo.exceptions import UserError

from .. import overview, records, vendors

_logger = logging.getLogger(__name__)

WATCHED = {"name", "vat", "email", "website", "street", "street2", "zip", "city", "state_id", "country_id", "active", "parent_id", "is_company", "company_id"}

# Not the accounts that Odoo itself uses for the other side of a bill.
LINE_ACCOUNTS = [("account_type", "not in", ("asset_receivable", "liability_payable", "off_balance"))]


class ResPartner(models.Model):
    _inherit = "res.partner"

    # Each company has its own. A credit note can be income, for example for electricity fed into the grid.
    billcraft_bill_account_id = fields.Many2one(
        "account.account", "Account for Bills", company_dependent=True, check_company=True, ondelete="restrict",
        domain=LINE_ACCOUNTS, help="New draft bills from BillCraft use this account instead of the default one.")
    billcraft_credit_account_id = fields.Many2one(
        "account.account", "Account for Credit Notes", company_dependent=True, check_company=True, ondelete="restrict",
        domain=LINE_ACCOUNTS, help="New draft credit notes from BillCraft use this account instead of the default one.")

    @api.model
    def _commercial_fields(self):
        return [*super()._commercial_fields(), "billcraft_bill_account_id", "billcraft_credit_account_id"]

    # Reading

    @api.model
    def _billcraft_vendor(self, id):
        """The supplier with this ID, or the one into which it was merged. Nothing if the company has none."""
        number = records.number(id)
        partners = self.with_context(active_test=False)
        partner = partners.search([("id", "=", number)])
        if not partner and number:
            alias = self.env["billcraft.partner.alias"].sudo().search([("partner_number", "=", number)])
            partner = partners.search([("id", "=", alias.target_number)]) if alias else partner
        # Somebody can have added the contact to a company. That is the supplier then.
        partner = partner.commercial_partner_id
        return partner.filtered_domain(records.domain(self.env, "vendor"))

    @api.model
    def _billcraft_vendor_domain(self):
        """What a person can link with a vendor. Pure customers, users and the own companies are left out."""
        return [*records.domain(self.env, "vendor"), "|", ("supplier_rank", ">", 0), ("customer_rank", "=", 0),
                ("partner_share", "=", True), ("ref_company_ids", "=", False)]

    def _billcraft_accounts(self):
        """The bank accounts that the company can use, the first one first. BillCraft only knows accounts with an IBAN, so others come last."""
        banks = self.bank_ids.filtered_domain(
            [("active", "=", True), *self.env["res.partner.bank"]._check_company_domain(self.env.company)]).sorted(lambda bank: (bank.sequence, bank.id))
        return banks.sorted(lambda bank: not vendors.is_iban(vendors.letters(bank.account_number)))

    def _billcraft_vendor_snapshot(self):
        self.ensure_one()
        accounts = self._billcraft_accounts()
        account = accounts[:1]
        values = {
            "name": self.name or self.display_name,
            "vat_id": self.vat or "",
            "email": self.email or "",
            "website": self.website or "",
            "address": {
                "street": self.street or "", "street2": self.street2 or "", "postal_code": self.zip or "", "city": self.city or "",
                "region": self.state_id.name or "", "country": self.country_id.code or "",
            },
            "iban": vendors.letters(account.account_number),
            "bic": vendors.letters(account.bank_bic),
            "other_accounts": vendors.other_accounts(account.account_number, [(bank.account_number, bank.bank_bic) for bank in accounts]),
        }
        last = max([self, *accounts], key=lambda record: record.write_date)
        return {
            "id": str(self.id),
            "revision": hashlib.sha256(json.dumps([values, self.active, account.id], sort_keys=True).encode()).hexdigest(),
            "active": self.active,
            "values": values,
            "changed_at": fields.Datetime.to_string(last.write_date).replace(" ", "T") + "Z",
            # BillCraft knows its own changes.
            "changed_by": last.write_uid.sudo().name if last.write_uid != self.env.user else None,
            "url": records.url(self),
        }

    # Changing

    def _billcraft_vendor_save(self, values):
        """Stores values with the rights of the user."""
        self.ensure_one()
        self.write(self._billcraft_vendor_columns(values))
        if "iban" in values:
            self._billcraft_save_account(values["iban"], values["bic"])
        for account in values.get("other_accounts", ()):
            self._billcraft_add_account(account["iban"], account["bic"])

    def _billcraft_vendor_columns(self, values):
        _ = self.env._
        if values.get("name") == "":
            raise UserError(_("A supplier needs a name."))
        columns = {column: values[name] or False for name, column in (("name", "name"), ("vat_id", "vat"), ("email", "email"), ("website", "website"))
                   if name in values}
        if "address" not in values:
            return columns
        address = values["address"]
        columns.update(street=address["street"] or False, street2=address["street2"] or False, zip=address["postal_code"] or False,
                       city=address["city"] or False)
        country = self.country_id
        if address["country"]:
            country = self.env["res.country"].search([("code", "=", address["country"].upper())])
            if not country:
                raise UserError(_("Odoo does not have the country %s.", address["country"]))
            if country != self.country_id:
                columns.update(country_id=country.id, state_id=False)
        if address["region"]:
            state = self.env["res.country.state"].search(
                [("country_id", "=", country.id), "|", ("name", "=ilike", address["region"]), ("code", "=ilike", address["region"])], limit=1)
            if not state:
                raise UserError(_("Odoo does not have the state %s in this country.", address["region"]))
            columns["state_id"] = state.id
        elif not any(address.values()):
            # Without an address, nothing of it stays.
            columns.update(country_id=False, state_id=False)
        return columns

    def _billcraft_save_account(self, iban, bic):
        """Makes this the first bank account. Only a person does this, after the comparison with the previous one."""
        _ = self.env._
        if not iban:
            raise UserError(_("Archive the bank account of the supplier in Odoo to remove it."))
        others = self._billcraft_accounts()
        account = self._billcraft_account(iban)
        first = min(others.mapped("sequence"), default=10)
        if account:
            values = {}
            if account != others[:1]:
                values["sequence"] = first - 1
            if bic and not (account.bank_bic and vendors.same_bic(account.bank_bic, bic)):
                values["bank_bic"] = bic
            if values:
                account.write(values)
        else:
            self._billcraft_new_account(iban, bic, first - 1)

    def _billcraft_add_account(self, iban, bic):
        """Adds a bank account that the supplier also uses. The first one stays. Only a person does this."""
        if not self._billcraft_account(iban):
            self._billcraft_new_account(iban, bic, max(self._billcraft_accounts().mapped("sequence"), default=10) + 1)

    def _billcraft_account(self, iban):
        _ = self.env._
        banks = self.env["res.partner.bank"]
        # Odoo allows a number only once for each contact, also if it is archived or belongs to another company.
        account = banks.sudo().with_context(active_test=False).search([("partner_id", "=", self.id), ("sanitized_account_number", "=", iban)]).sudo(False)
        if account and not account.active:
            # Somebody had a reason for this.
            raise UserError(_("This bank account is archived in Odoo. Unarchive it there first if it is right."))
        if account and not account.filtered_domain(banks._check_company_domain(self.env.company)):
            raise UserError(_("Another company has this bank account of the supplier. Change it in Odoo."))
        return account

    def _billcraft_new_account(self, iban, bic, sequence):
        # Odoo does not trust a new account until somebody with that right says so.
        self.env["res.partner.bank"].create({"partner_id": self.id, "account_number": iban, "bank_bic": bic or False, "sequence": sequence})

    @api.model
    def _billcraft_vendor_create(self, details):
        """A new supplier with the rights of the user."""
        vat = details.get("vat_id")
        if vat and (known := self.search([("vat", "=ilike", vat), *records.domain(self.env, "vendor")], limit=1)):
            raise UserError(self.env._("Odoo already has the contact %s with this VAT ID. Link the vendor with it, here or in BillCraft.", known.display_name))
        partner = self.create({"supplier_rank": 1, **self.browse()._billcraft_vendor_columns(details)})
        if "iban" in details:
            partner._billcraft_save_account(details["iban"], details["bic"])
        return partner

    # Changes for BillCraft

    def _billcraft_vendor_changed(self):
        """This never keeps anybody from saving."""
        try:
            self.env["billcraft.change"]._billcraft_note_vendors(self.commercial_partner_id | self)
        except (AttributeError, KeyError, TypeError, ValueError):
            _logger.warning("Could not note a change for BillCraft", exc_info=True)

    def write(self, vals):
        if "company_id" in vals:
            # The previous company can no longer use the contact.
            self.sudo()._billcraft_vendor_changed()
        done = super().write(vals)
        if WATCHED & set(vals):
            self.sudo()._billcraft_vendor_changed()
        return done

    @api.ondelete(at_uninstall=False)
    def _billcraft_vendor_deleted(self):
        self.sudo()._billcraft_vendor_changed()


class ResPartnerBank(models.Model):
    _inherit = "res.partner.bank"

    @api.model_create_multi
    def create(self, vals_list):
        banks = super().create(vals_list)
        banks.sudo().partner_id._billcraft_vendor_changed()
        return banks

    def write(self, vals):
        before = self.sudo().partner_id
        done = super().write(vals)
        (before | self.sudo().partner_id)._billcraft_vendor_changed()
        return done

    @api.ondelete(at_uninstall=False)
    def _billcraft_vendor_deleted(self):
        self.sudo().partner_id._billcraft_vendor_changed()


class BillcraftPartnerAlias(models.Model):
    """The ID of a contact that was merged into another one. BillCraft still asks for it."""
    _name = "billcraft.partner.alias"
    _description = "BillCraft Merged Contact"
    _log_access = False
    _rec_name = "partner_number"

    # Numbers instead of links, because the first contact is gone and the other one can be deleted.
    partner_number = fields.Integer("Merged Contact ID", required=True, readonly=True)
    target_number = fields.Integer("Contact ID", required=True, readonly=True, index=True)

    _partner_unique = models.Constraint("UNIQUE(partner_number)", "The contact was already merged.")


class BasePartnerMergeAutomaticWizard(models.TransientModel):
    _inherit = "base.partner.merge.automatic.wizard"

    def _log_merge_operation(self, src_partners, dst_partner):
        aliases = self.env["billcraft.partner.alias"].sudo()
        aliases.search([("target_number", "in", src_partners.ids)]).target_number = dst_partner.id
        aliases.create([{"partner_number": partner.id, "target_number": dst_partner.id} for partner in src_partners])
        (src_partners | dst_partner).sudo()._billcraft_vendor_changed()
        return super()._log_merge_operation(src_partners, dst_partner)
