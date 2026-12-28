from frappe.model.document import Document


class BillCraftRequest(Document):
    """The first reply to an idempotency key. The name is a digest of the company and the key."""
