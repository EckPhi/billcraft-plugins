import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from billcraft_connector.routing import ROLE

IDENTIFIED = ("Supplier", "Cost Center", "Purchase Invoice", "Bank Account", "Bank Transaction")
# The module lets an uninstall find the fields.
COMMON = {"module": "BillCraft Connector", "read_only": 1, "no_copy": 1, "print_hide": 1}


PAGE = "billcraft"


def add_to_menu():
    """Offer the BillCraft page beside the purchase invoices. Repeating this changes nothing."""
    try:
        from frappe.desk.doctype.custom_sidebar.custom_sidebar import get_site_sidebar_layer, save_site_sidebar
    except ImportError:
        add_to_workspace()
        return
    # ERPNext 16. The item belongs to the site, so an update of ERPNext keeps it. Only the difference is stored.
    items = get_site_sidebar_layer(module="Accounts")
    if any(item.get("link_to") == PAGE for item in items):
        return
    place = next((number for number, item in enumerate(items, 1) if item.get("link_to") == "Purchase Invoice"), len(items))
    beside = items[place - 1] if items else {}
    items.insert(place, {
        "type": "Link", "link_type": "Page", "link_to": PAGE, "label": "BillCraft", "icon": "receipt-text", "collapsible": 1,
        "child": beside.get("child", 0), "indent": beside.get("indent", 0), "hidden": 0, "added": 1,
    })  # fmt: skip
    save_site_sidebar(module="Accounts", items=items)


def add_to_workspace():
    """ERPNext 15 has the links of the accounting pages in workspaces. An update of ERPNext can replace them."""
    parent = {"parenttype": "Workspace", "parentfield": "links", "parent": "Payables"}
    if frappe.db.exists("Workspace Link", {**parent, "link_type": "Page", "link_to": PAGE}):
        return
    invoices = frappe.db.get_value("Workspace Link", {**parent, "type": "Link", "link_to": "Purchase Invoice"}, "idx")
    if not invoices:
        return
    # Only this row. Saving the workspace would stop ERPNext from updating it.
    frappe.db.sql(
        "update `tabWorkspace Link` set idx = idx + 1 where parenttype = 'Workspace' and parentfield = 'links' "
        "and parent = 'Payables' and idx > %s", invoices)  # fmt: skip
    # A card that knows the number of its links stands above them.
    card = frappe.get_all(
        "Workspace Link", {**parent, "type": "Card Break", "idx": ["<", invoices]}, ["name", "link_count"],
        order_by="idx desc", limit_page_length=1,
    )  # fmt: skip
    if card and card[0].link_count:
        frappe.db.set_value("Workspace Link", card[0].name, "link_count", card[0].link_count + 1, update_modified=False)
    frappe.get_doc({
        "doctype": "Workspace Link", **parent, "idx": invoices + 1, "type": "Link", "label": "BillCraft",
        "link_type": "Page", "link_to": PAGE,
    }).db_insert()  # fmt: skip
    frappe.clear_cache()


def remove_from_menu():
    # The card above knows the number of its links.
    for link in frappe.get_all("Workspace Link", {"link_to": PAGE}, ["parent", "idx"]):
        card = frappe.get_all(
            "Workspace Link", {"parent": link.parent, "parenttype": "Workspace", "type": "Card Break", "idx": ["<", link.idx]},
            ["name", "link_count"], order_by="idx desc", limit_page_length=1,
        )  # fmt: skip
        if card and card[0].link_count:
            frappe.db.set_value("Workspace Link", card[0].name, "link_count", card[0].link_count - 1, update_modified=False)
    for doctype in ("Workspace Link", "Sidebar Item"):
        if frappe.db.exists("DocType", doctype):
            frappe.db.delete(doctype, {"link_to": PAGE})
    frappe.clear_cache()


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
            "fieldname": "billcraft_service_from",
            "label": "Service From",
            "fieldtype": "Date",
            "insert_after": "billcraft_document",
        },
        {
            "fieldname": "billcraft_service_through",
            "label": "Service Through",
            "fieldtype": "Date",
            "insert_after": "billcraft_service_from",
        },
        {
            "fieldname": "billcraft_reviewed",
            "label": "Values Reviewed in BillCraft",
            "fieldtype": "Code",
            "options": "JSON",
            "insert_after": "billcraft_service_through",
        },
    ]
    fields["Payment Entry"] = [
        {
            # Not a link, because ERPNext would then refuse to cancel the booking.
            "fieldname": "billcraft_booking",
            "label": "Bank Transaction Matched on the BillCraft Page",
            "fieldtype": "Data",
            "insert_after": "reference_date",
            "depends_on": "billcraft_booking",
            "search_index": 1,
        },
    ]
    fields["Supplier"].append(
        {
            "fieldname": "billcraft_accounts",
            "label": "Accounts for Drafts from BillCraft",
            "fieldtype": "Table",
            "options": "BillCraft Supplier Account",
            "description": "New drafts use these accounts instead of the default expense account of the company.",
            "insert_after": "accounts",
            "read_only": 0,
        }
    )
    add_to_menu()
    create_custom_fields(
        {doctype: [{**COMMON, **field} for field in added] for doctype, added in fields.items()}
    )
    for doctype in IDENTIFIED:
        # One statement also handles large tables, and leaves `modified` alone.
        frappe.db.sql(f"update `tab{doctype}` set billcraft_id = uuid() where ifnull(billcraft_id, '') = ''")

    # Older versions kept the service period only in the reviewed values.
    frappe.db.sql(
        """update `tabPurchase Invoice`
           set billcraft_service_from = json_unquote(json_extract(billcraft_reviewed, '$.service_period.from')),
               billcraft_service_through = json_unquote(json_extract(billcraft_reviewed, '$.service_period.through'))
           where billcraft_service_from is null and json_valid(billcraft_reviewed)
             and billcraft_reviewed like '%"service_period": {%'"""
    )

    frappe.db.sql(
        """update `tabBillCraft Bank Retraction`
           set booking_id = json_unquote(coalesce(json_extract(payload, '$.transaction'), json_extract(payload, '$.id')))
           where ifnull(booking_id, '') = ''"""
    )
    frappe.db.add_index("BillCraft Bank Retraction", ["company", "account", "kind", "booking_date", "booking_id"],
                        "billcraft_retraction_window")
    frappe.db.add_index("Bank Transaction", ["company", "bank_account", "docstatus", "date", "billcraft_id"],
                        "billcraft_booking_window")
