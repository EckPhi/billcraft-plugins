import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from billcraft_connector.routing import ROLE

IDENTIFIED = ("Supplier", "Cost Center", "Purchase Invoice", "Bank Account", "Bank Transaction")
# The module lets an uninstall find the fields.
COMMON = {"module": "BillCraft Connector", "read_only": 1, "no_copy": 1, "print_hide": 1}


def prepare():
    """Add the fields and the role, and give existing records an ID. Repeating this changes nothing."""
    if not frappe.db.exists("Role", ROLE):
        frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert(ignore_permissions=True)
    fields = {
        doctype: [
            {"fieldname": "billcraft_id", "label": "BillCraft ID", "fieldtype": "Data", "unique": 1, "hidden": 1}
        ]
        for doctype in IDENTIFIED
    }
    fields["Purchase Invoice"] += [
        {
            "fieldname": "billcraft_section",
            "label": "BillCraft",
            "fieldtype": "Section Break",
            "collapsible": 1,
            "depends_on": "billcraft_document",
        },
        {
            "fieldname": "billcraft_document",
            "label": "BillCraft Document",
            "fieldtype": "Data",
            "insert_after": "billcraft_section",
            "search_index": 1,
        },
        {
            "fieldname": "billcraft_reviewed",
            "label": "Values Reviewed in BillCraft",
            "fieldtype": "Code",
            "options": "JSON",
            "insert_after": "billcraft_document",
        },
    ]
    create_custom_fields(
        {doctype: [{**COMMON, **field} for field in added] for doctype, added in fields.items()}
    )
    for doctype in IDENTIFIED:
        # One statement also handles large tables, and leaves `modified` alone.
        frappe.db.sql(f"update `tab{doctype}` set billcraft_id = uuid() where ifnull(billcraft_id, '') = ''")

    frappe.db.sql(
        """update `tabBillCraft Bank Retraction`
           set booking_id = json_unquote(coalesce(json_extract(payload, '$.transaction'), json_extract(payload, '$.id')))
           where ifnull(booking_id, '') = ''"""
    )
    frappe.db.add_index("BillCraft Bank Retraction", ["company", "account", "kind", "booking_date", "booking_id"],
                        "billcraft_retraction_window")
    frappe.db.add_index("Bank Transaction", ["company", "bank_account", "docstatus", "date", "billcraft_id"],
                        "billcraft_booking_window")
