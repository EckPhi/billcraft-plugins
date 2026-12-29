import frappe
from erpnext.accounts.doctype.subscription.subscription import Subscription


class RoutedSubscription(Subscription):
    """Marks the invoices that ERPNext itself creates for a subscription."""

    def create_invoice(self, *args, **kwargs):
        before = getattr(frappe.local, "billcraft_subscription", None)
        # A request can name a subscription in an invoice, but cannot set this.
        frappe.local.billcraft_subscription = self.name
        try:
            return super().create_invoice(*args, **kwargs)
        finally:
            frappe.local.billcraft_subscription = before
