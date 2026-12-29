import frappe
from frappe import _
from frappe.model.document import Document

from billcraft_connector import client, routing


class BillCraftRouting(Document):
    def validate(self):
        if self.address or self.enabled or self.notify:
            try:
                self.address = client.clean_address(self.address)
            except ValueError:
                frappe.throw(_("Enter the address of BillCraft. It must start with https://."))
        if self.enabled or self.notify:
            try:
                # The field is empty if somebody removes the saved credential.
                client.clean_credential(self.credential and self.get_password("credential", raise_exception=False))
            except ValueError:
                frappe.throw(_("Enter a BillCraft credential."))
        if self.enabled:
            routing.refuse_email_import()
        # New settings can work at once.
        self.notify_result = ""

    @frappe.whitelist()
    def check_connection(self):
        """Ask BillCraft what it accepts with the saved credential. Returns the reason of each failure."""
        self.check_permission("write")
        saved = frappe.get_doc(self.doctype, self.name)
        credential = saved.get_password("credential", raise_exception=False)
        try:
            return {
                "upload": client.check(saved.address, credential),
                "notify": client.notify(saved.address, credential, saved.company),
            }
        except ValueError:
            return {"upload": client.CREDENTIAL, "notify": client.CREDENTIAL}
