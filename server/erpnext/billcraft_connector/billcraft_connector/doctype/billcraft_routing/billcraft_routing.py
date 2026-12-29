import frappe
from frappe import _
from frappe.model.document import Document

from billcraft_connector import client, routing


class BillCraftRouting(Document):
    def validate(self):
        if self.address or self.enabled:
            try:
                self.address = client.clean_address(self.address)
            except ValueError:
                frappe.throw(_("Enter the address of BillCraft. It must start with https://."))
        if self.enabled:
            try:
                # The field is empty if somebody removes the saved credential.
                client.clean_credential(self.credential and self.get_password("credential", raise_exception=False))
            except ValueError:
                frappe.throw(_("Enter a BillCraft credential with the scope upload."))
            routing.refuse_email_import()

    @frappe.whitelist()
    def check_connection(self):
        """Ask BillCraft whether it accepts the saved credential."""
        self.check_permission("write")
        saved = frappe.get_doc(self.doctype, self.name)
        try:
            return client.check(saved.address, saved.get_password("credential", raise_exception=False))
        except ValueError:
            return client.CREDENTIAL
