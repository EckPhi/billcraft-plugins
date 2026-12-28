app_name = "billcraft_connector"
app_title = "BillCraft Connector"
app_publisher = "EckPhi"
app_description = "Lets BillCraft create draft purchase invoices in ERPNext"
required_apps = ["erpnext"]

after_install = "billcraft_connector.install.prepare"
after_migrate = "billcraft_connector.install.prepare"

doc_events = {
    ("Supplier", "Cost Center", "Purchase Invoice"): {
        "before_validate": "billcraft_connector.mapped_records.keep_id",
    },
}
