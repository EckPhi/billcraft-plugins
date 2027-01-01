import frappe


def execute():
    """Older versions put the page into the Accounts menu of ERPNext 16. It is in the menu of BillCraft now."""
    if not frappe.db.exists("DocType", "Custom Sidebar"):
        return
    # Once and only there, so that a link somebody adds later stays.
    for layer in frappe.get_all("Custom Sidebar", {"module": "Accounts"}, pluck="name"):
        frappe.db.delete("Sidebar Item", {"parenttype": "Custom Sidebar", "parent": layer, "link_to": "billcraft"})
    frappe.clear_cache()
