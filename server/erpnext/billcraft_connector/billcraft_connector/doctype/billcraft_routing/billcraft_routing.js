const billcraft_problem = (reason) =>
	({
		credential: __("BillCraft rejected the credential. It may have been revoked.", null, "BillCraft"),
		permission: __("The credential does not have this scope.", null, "BillCraft"),
		unreachable: __("BillCraft could not be reached.", null, "BillCraft"),
		unconfirmed: __("BillCraft did not answer in time.", null, "BillCraft"),
		busy: __("BillCraft is not ready. Try again later.", null, "BillCraft"),
		unsupported: __("This version of BillCraft has no change notifications, or the address is wrong.", null, "BillCraft"),
	})[reason] || __("There is no BillCraft server at this address.", null, "BillCraft");

const billcraft_live = ({ active, seen, uploads }) => {
	if (!seen) return __("BillCraft has not connected yet. Turn on the ERPNext plugin in BillCraft.", null, "BillCraft");
	if (!active) return __("Not connected. BillCraft last asked for changes {0}.", [frappe.datetime.str_to_user(seen)], "BillCraft");
	return uploads ? __("Connected", null, "BillCraft") : __("Connected, but BillCraft does not accept uploads. An administrator can allow them on the page of the ERPNext plugin in BillCraft.", null, "BillCraft");
};

frappe.ui.form.on("BillCraft Routing", {
	refresh(frm) {
		if (frm.is_new()) return;
		if (frm.doc.notify && frm.doc.notify_result) {
			frm.set_intro(__("The last change notification failed. {0}", [billcraft_problem(frm.doc.notify_result)], "BillCraft"), "orange");
		}
		frm.add_custom_button(__("Check Connection", null, "BillCraft"), async () => {
			if (frm.is_dirty()) {
				frappe.msgprint(__("Save the settings first.", null, "BillCraft"));
				return;
			}
			const { message: reasons } = await frm.call("check_connection");
			const live = `<p><b>${__("Live connection", null, "BillCraft")}</b>: ${billcraft_live(reasons.live)}</p>`;
			if (!frm.doc.address) {
				frappe.msgprint({ title: __("BillCraft", null, "BillCraft"), indicator: reasons.live.active ? "green" : "orange", message: live });
				return;
			}
			const line = (name, reason) => `<p><b>${name}</b>: ${reason ? billcraft_problem(reason) : __("Works", null, "BillCraft")}</p>`;
			frappe.msgprint({
				title: __("BillCraft", null, "BillCraft"),
				indicator: reasons.upload && reasons.notify ? "red" : reasons.upload || reasons.notify ? "orange" : "green",
				message: line(__("Uploads", null, "BillCraft"), reasons.upload) + line(__("Change notifications", null, "BillCraft"), reasons.notify) + live,
			});
		});
	},
});
