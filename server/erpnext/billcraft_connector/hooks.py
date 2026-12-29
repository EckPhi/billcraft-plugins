app_name = "billcraft_connector"
app_title = "BillCraft Connector"
app_publisher = "EckPhi"
app_description = "Lets BillCraft create draft purchase invoices in ERPNext"
required_apps = ["erpnext"]

after_install = "billcraft_connector.install.prepare"
after_migrate = "billcraft_connector.install.prepare"

doc_events = {
    ("Supplier", "Cost Center", "Purchase Invoice", "Bank Account"): {
        "before_validate": "billcraft_connector.mapped_records.keep_id",
    },
}

doc_events["Bank Transaction"] = {
    # Install the ID hook here too: Frappe permits only one hook dict per DocType.
    "before_validate": "billcraft_connector.mapped_records.keep_id",
    "before_update_after_submit": "billcraft_connector.bank.before_booking_change",
    "on_update_after_submit": "billcraft_connector.bank.after_booking_change",
    "before_cancel": "billcraft_connector.bank.before_booking_change",
    "on_cancel": "billcraft_connector.bank.after_booking_change",
}
doc_events["Payment Entry"] = {
    "before_update_after_submit": "billcraft_connector.bank.before_payment_change",
    "on_update_after_submit": "billcraft_connector.bank.after_payment_change",
    "before_cancel": "billcraft_connector.bank.before_payment_change",
    "on_cancel": "billcraft_connector.bank.after_payment_change",
}
