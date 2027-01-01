from importlib.util import find_spec

app_name = "billcraft_connector"
app_title = "BillCraft"
app_publisher = "EckPhi"
app_description = "Lets BillCraft create draft purchase invoices in ERPNext"
required_apps = ["erpnext"]

if find_spec("frappe.desk.doctype.dock"):
    # The tile on the start page. Its menu is in `dock` and `sidebar`, and `desktop_icon` has the tile for the older icon grid.
    # Before Frappe 16.50, an app has no such menu, so the page stays in a workspace there.
    add_to_apps_screen = [{
        "name": app_name, "title": app_title, "logo": "/assets/billcraft_connector/images/billcraft.png",
        "route": "/desk/billcraft", "has_permission": "billcraft_connector.page.is_offered",
    }]

after_install = "billcraft_connector.install.prepare"
after_migrate = "billcraft_connector.install.prepare"
before_uninstall = "billcraft_connector.install.remove_from_menu"

# The links of a user or company that is gone are only history.
ignore_links_on_delete = ["BillCraft Link", "BillCraft Vendor Request"]

doc_events = {
    "Cost Center": {"before_validate": "billcraft_connector.mapped_records.keep_id"},
    "Supplier": {
        "before_validate": "billcraft_connector.mapped_records.keep_id",
        "validate": "billcraft_connector.supplier_accounts.validate",
        "on_update": "billcraft_connector.suppliers.supplier_changed",
        "before_rename": "billcraft_connector.suppliers.before_rename",
        "after_rename": "billcraft_connector.suppliers.renamed",
        "on_trash": "billcraft_connector.suppliers.supplier_changed",
    },
    "Bank Account": {
        "before_validate": "billcraft_connector.mapped_records.keep_id",
        "on_update": "billcraft_connector.suppliers.account_changed",
        "on_trash": "billcraft_connector.suppliers.account_changed",
    },
    ("Address", "Contact"): {
        "on_update": "billcraft_connector.suppliers.party_changed",
        "on_trash": "billcraft_connector.suppliers.party_changed",
    },
}

doc_events["Bank Transaction"] = {
    # Install the ID hook here too: Frappe permits only one hook dict per DocType.
    "before_validate": "billcraft_connector.mapped_records.keep_id",
    "before_update_after_submit": "billcraft_connector.bank.before_booking_change",
    "on_submit": "billcraft_connector.changes.booking_changed",
    "on_update_after_submit": [
        "billcraft_connector.bank.after_booking_change", "billcraft_connector.changes.booking_changed",
    ],
    "before_cancel": "billcraft_connector.bank.before_booking_change",
    "on_cancel": ["billcraft_connector.bank.after_booking_change", "billcraft_connector.changes.booking_changed"],
}
doc_events["Payment Entry"] = {
    "before_update_after_submit": "billcraft_connector.bank.before_payment_change",
    "on_update_after_submit": [
        "billcraft_connector.bank.after_payment_change", "billcraft_connector.changes.payment_changed",
    ],
    "before_cancel": "billcraft_connector.bank.before_payment_change",
    "on_cancel": ["billcraft_connector.bank.after_payment_change", "billcraft_connector.changes.payment_changed"],
}

doc_events["Unreconcile Payment"] = {
    "before_submit": "billcraft_connector.bank.before_payment_unreconcile",
    "on_submit": [
        "billcraft_connector.bank.after_payment_change", "billcraft_connector.changes.payment_unreconciled",
    ],
}
doc_events["Payment Ledger Entry"] = {"on_submit": "billcraft_connector.changes.ledger_changed"}
doc_events["Purchase Invoice"] = {
    "before_insert": "billcraft_connector.routing.before_insert",
    "before_validate": "billcraft_connector.mapped_records.keep_id",
    "validate": "billcraft_connector.routing.validate",
    "before_cancel": "billcraft_connector.bank.before_invoice_cancel",
    "on_update": "billcraft_connector.changes.invoice_changed",
    "on_update_after_submit": "billcraft_connector.changes.invoice_changed",
    "on_cancel": ["billcraft_connector.bank.after_payment_change", "billcraft_connector.changes.invoice_changed"],
    "on_trash": "billcraft_connector.changes.invoice_changed",
}
doc_events["Company"] = {"on_trash": "billcraft_connector.supplier_accounts.company_deleted"}
doc_events["Email Account"] = {"validate": "billcraft_connector.routing.check_email_account"}

scheduler_events = {"cron": {"*/5 * * * *": ["billcraft_connector.changes.deliver_waiting"]}}

override_doctype_class = {"Subscription": "billcraft_connector.subscription.RoutedSubscription"}

doctype_js = {"Purchase Invoice": "public/js/purchase_invoice.js", "Supplier": "public/js/supplier.js"}
doctype_list_js = {"Purchase Invoice": "public/js/purchase_invoice_list.js"}
