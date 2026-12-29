frappe.ui.form.on("BillCraft Upload", {
	refresh(frm) {
		if (!["Not Sent", "Failed"].includes(frm.doc.status)) return;
		frm.add_custom_button(__("Try Again"), async () => {
			await frappe.call({
				method: "billcraft_connector.uploads.retry",
				args: { name: frm.doc.name },
				freeze: true,
				freeze_message: __("Sending to BillCraft…"),
			});
			frm.reload_doc();
		});
	},
});
