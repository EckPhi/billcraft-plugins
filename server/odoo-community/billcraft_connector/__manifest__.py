{
    "name": "BillCraft",
    "summary": "Lets BillCraft create draft vendor bills and credit notes and read them back",
    "version": "20.0.1.23.0",
    "category": "Accounting/Accounting",
    "author": "BillCraft",
    "website": "https://github.com/EckPhi/billcraft-plugins/tree/main/server/odoo-community",
    "license": "LGPL-3",
    "application": True,
    "depends": ["account"],
    "data": [
        "security/groups.xml",
        "security/ir.access.csv",
        "data/cron.xml",
        "views/account_move_views.xml",
        "views/routing_views.xml",
        "views/page_views.xml",
        "views/res_partner_views.xml",
        "views/menus.xml",
    ],
    "assets": {
        "web.assets_backend": ["billcraft_connector/static/src/**/*"],
    },
}
