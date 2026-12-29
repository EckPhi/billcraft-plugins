const billcraft_problem = (reason) =>
	({
		credential: __("BillCraft rejected the credential. It may have been revoked."),
		permission: __("The credential does not have this scope."),
		unreachable: __("BillCraft could not be reached."),
		unconfirmed: __("BillCraft did not answer in time."),
		busy: __("BillCraft is not ready. Try again later."),
		unsupported: __("This version of BillCraft has no change notifications, or the address is wrong."),
	})[reason] || __("There is no BillCraft server at this address.");

frappe.ui.form.on("BillCraft Routing", {
	refresh(frm) {
		if (frm.is_new()) return;
		if (frm.doc.notify && frm.doc.notify_result) {
			frm.set_intro(__("The last change notification failed. {0}", [billcraft_problem(frm.doc.notify_result)]), "orange");
		}
		frm.add_custom_button(__("Check Connection"), async () => {
			if (frm.is_dirty()) {
				frappe.msgprint(__("Save the settings first."));
				return;
			}
			const { message: reasons } = await frm.call("check_connection");
			const line = (name, reason) => `<p><b>${name}</b>: ${reason ? billcraft_problem(reason) : __("Works")}</p>`;
			frappe.msgprint({
				title: __("BillCraft"),
				indicator: reasons.upload && reasons.notify ? "red" : reasons.upload || reasons.notify ? "orange" : "green",
				message: line(__("Uploads"), reasons.upload) + line(__("Change notifications"), reasons.notify),
			});
		});
	},
});
