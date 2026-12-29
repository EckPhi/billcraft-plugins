frappe.ui.form.on("BillCraft Routing", {
	refresh(frm) {
		if (frm.is_new()) return;
		frm.add_custom_button(__("Check Connection"), async () => {
			if (frm.is_dirty()) {
				frappe.msgprint(__("Save the settings first."));
				return;
			}
			const { message: reason } = await frm.call("check_connection");
			const problems = {
				credential: __("BillCraft rejected the credential. It may have been revoked."),
				permission: __("The credential has no upload scope."),
				unreachable: __("BillCraft could not be reached."),
				unconfirmed: __("BillCraft did not answer in time."),
				busy: __("BillCraft is not ready. Try again later."),
			};
			frappe.msgprint({
				title: __("BillCraft"),
				indicator: reason ? "red" : "green",
				message: reason
					? problems[reason] || __("There is no BillCraft server at this address.")
					: __("BillCraft accepts uploads with this credential."),
			});
		});
	},
});
