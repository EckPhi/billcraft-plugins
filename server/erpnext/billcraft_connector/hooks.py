app_name = "billcraft_connector"
app_title = "BillCraft Connector"
app_publisher = "EckPhi"
app_description = "Lets BillCraft create draft purchase invoices in ERPNext"
required_apps = ["erpnext"]

after_install = "billcraft_connector.install.prepare"
after_migrate = "billcraft_connector.install.prepare"

doc_events = {
    ("Supplier", "Cost Center", "Bank Account"): {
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

doc_events["Unreconcile Payment"] = {
    "before_submit": "billcraft_connector.bank.before_payment_unreconcile",
    "on_submit": "billcraft_connector.bank.after_payment_change",
}
doc_events["Purchase Invoice"] = {
    "before_insert": "billcraft_connector.routing.before_insert",
    "before_validate": "billcraft_connector.mapped_records.keep_id",
    "validate": "billcraft_connector.routing.validate",
    "before_cancel": "billcraft_connector.bank.before_invoice_cancel",
    "on_cancel": "billcraft_connector.bank.after_payment_change",
}
doc_events["Email Account"] = {"validate": "billcraft_connector.routing.check_email_account"}

override_doctype_class = {"Subscription": "billcraft_connector.subscription.RoutedSubscription"}

doctype_js = {"Purchase Invoice": "public/js/purchase_invoice.js"}
doctype_list_js = {"Purchase Invoice": "public/js/purchase_invoice_list.js"}
