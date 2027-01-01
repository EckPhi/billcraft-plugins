// Say it before somebody fills in an invoice that ERPNext will refuse.
frappe.ui.form.on("Purchase Invoice", {
	refresh: billcraft_notice,
	company: billcraft_notice,
	is_return: billcraft_notice,
});

async function billcraft_notice(frm) {
	if (!frm.is_new()) return;
	const { message } = await frappe.call("billcraft_connector.routing.routed_companies");
	if (!frm.is_new()) return;
	const { is_return, amended_from, inter_company_invoice_reference } = frm.doc;
	const inbox = message.inboxes[frm.doc.company];
	if (inbox === undefined || message.exempt || is_return || amended_from || inter_company_invoice_reference) {
		if (frm.billcraft_notice) frm.set_intro("");
		frm.billcraft_notice = false;
		return;
	}
	frm.billcraft_notice = true;
	frm.set_intro("");
	frm.set_intro(
		__("Supplier invoices of this company go through BillCraft, so you cannot save a new one here.", null, "BillCraft") +
			(inbox
				? ` <a href="${frappe.utils.escape_html(inbox)}" target="_blank" rel="noopener">${__("Open BillCraft", null, "BillCraft")}</a>`
				: ` <a href="/app/purchase-invoice">${__("Upload the PDF in the list of purchase invoices.", null, "BillCraft")}</a>`),
		"orange"
	);
}
