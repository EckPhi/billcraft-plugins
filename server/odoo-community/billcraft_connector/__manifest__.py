{
    "name": "BillCraft Connector",
    "summary": "Lets BillCraft create draft vendor bills and read them back",
    "version": "18.0.1.0.0",
    "category": "Accounting/Accounting",
    "author": "BillCraft",
    "website": "https://github.com/EckPhi/billcraft-plugins/tree/main/server/odoo-community",
    "license": "LGPL-3",
    "depends": ["account"],
    "data": [
        "security/groups.xml",
        "security/ir.model.access.csv",
        "views/account_move_views.xml",
    ],
}
