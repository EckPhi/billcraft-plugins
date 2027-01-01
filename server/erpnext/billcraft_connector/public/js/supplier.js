// Offer the same accounts as on the line of a purchase invoice.
frappe.ui.form.on("Supplier", {
	setup(frm) {
		for (const field of ["invoice_account", "credit_note_account"]) {
			frm.set_query(field, "billcraft_accounts", (doc, cdt, cdn) => ({
				query: "erpnext.controllers.queries.get_expense_account",
				filters: { company: locals[cdt][cdn].company },
			}));
		}
	},
});
