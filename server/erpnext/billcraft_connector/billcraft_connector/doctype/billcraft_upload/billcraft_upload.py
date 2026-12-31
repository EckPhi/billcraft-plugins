from frappe.model.document import Document

from billcraft_connector import client, live


class BillCraftUpload(Document):
    def on_trash(self):
        live.withdraw(client.UPLOAD_REQUEST, self.name)
