# Runs in `odoo shell`. Creates synthetic data and prints the settings that start.sh writes.
import json
import os

from odoo import Command

EUR = env.ref("base.EUR")
company = env.company


def load_accounts(company):
    env["account.chart.template"].try_loading("generic_coa", company=company, install_demo=False)


# The first one sets the country, which installs its localisation and reloads Odoo's models.
load_accounts(company)
other = env["res.company"].create({"name": "Other Example", "country_id": company.country_id.id})
load_accounts(other)
# Records keep the models from before the reload, so get them again.
env.cr.commit()
env = env()
company, other = env["res.company"].browse(company.id), env["res.company"].browse(other.id)
for found in (company, other):
    found.currency_id = EUR
    group = env["account.tax.group"].with_company(found).create({
        "name": "VAT", "company_id": found.id, "country_id": found.account_fiscal_country_id.id})
    env["account.tax"].with_company(found).create({
        "name": "20% purchases", "amount": 20, "type_tax_use": "purchase", "company_id": found.id,
        "country_id": found.account_fiscal_country_id.id, "tax_group_id": group.id})

company.name = "Example"
env.ref("base.user_admin").write({
    "password": os.environ["ADMIN_PASSWORD"], "company_ids": [Command.link(other.id)],
    "group_ids": [
        Command.link(env.ref("account.group_account_manager").id),
        Command.link(env.ref("account.group_account_basic").id),
    ]})


def account(login, *groups):
    user = env["res.users"].with_context(no_reset_password=True).create({
        "name": login, "login": login, "company_id": company.id, "company_ids": [Command.set(company.ids)],
        "group_ids": [Command.set([env.ref(group).id for group in groups])]})
    # sudo allows a key without an expiry date.
    key = env["res.users.apikeys"].with_user(user).sudo()._generate("rpc", "BillCraft", False)
    return f"Bearer {key}"


def vendor(name, **values):
    return str(env["res.partner"].create({"name": name, "is_company": True, **values}).id)


plan = env["account.analytic.plan"].create({"name": "Buildings"})
tag, other_tag = env["account.analytic.account"].create([
    {"name": name, "plan_id": plan.id, "company_id": company.id} for name in ("House A", "House B")])
for number in range(30):
    vendor(f"Supplier {number:02}")
result = {
    "authorization": account("billcraft", "billcraft_connector.group_vendor_sync"),
    "readonly_authorization": account("readonly", "base.group_user", "account.group_account_readonly"),
    "company": str(company.id),
    "vendor": vendor("Example Energy", vat="ATU12345675", city="Vienna"),
    "other_vendor": vendor("Example Telecom"),
    "tag": str(tag.id),
    "other_tag": str(other_tag.id),
    "currency": "EUR",
    "other_company": str(other.id),
    "other_company_vendor": vendor("Vendor of the other company", company_id=other.id),
}
env.cr.commit()
print("\n" + json.dumps(result))
