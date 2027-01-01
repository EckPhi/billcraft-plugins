(() => {
	const settings = (frappe.listview_settings["Purchase Invoice"] =
		frappe.listview_settings["Purchase Invoice"] || {});
	const onload = settings.onload;
	settings.onload = async function (listview) {
		if (onload) onload.call(this, listview);
		if (!frappe.model.can_create("Purchase Invoice")) return;
		const { message } = await frappe.call("billcraft_connector.routing.routed_companies");
		const companies = Object.keys(message.inboxes);
		if (!companies.length) return;
		listview.page.add_inner_button(__("Upload to BillCraft", null, "BillCraft"), () => open_dialog(companies, message.inboxes));
	};

	function open_dialog(companies, inboxes) {
		const preferred = frappe.defaults.get_user_default("Company");
		const dialog = new frappe.ui.Dialog({
			title: __("Upload Supplier Invoices to BillCraft", null, "BillCraft"),
			fields: [
				{
					fieldname: "company",
					fieldtype: "Select",
					label: __("Company", null, "BillCraft"),
					options: companies,
					default: companies.includes(preferred) ? preferred : companies[0],
					reqd: 1,
				},
				{ fieldname: "files", fieldtype: "HTML" },
				{ fieldname: "results", fieldtype: "HTML" },
			],
			primary_action_label: __("Upload", null, "BillCraft"),
			async primary_action({ company }) {
				const input = dialog.fields_dict.files.$wrapper.find("input")[0];
				const files = [...input.files];
				if (!files.length) return;
				input.value = "";
				dialog.get_primary_btn().prop("disabled", true);
				const results = dialog.fields_dict.results.$wrapper.empty();
				// One request for each file, so that a slow one does not stop the others.
				for (const file of files) {
					const line = $("<p>").text(`${file.name}: ${__("Sending…", null, "BillCraft")}`).appendTo(results);
					const result = await send(company, file);
					show(line, file, result);
					if (result.waiting) follow(dialog, line, file, result.name);
				}
				if (inboxes[company]) {
					$("<a target='_blank' rel='noopener'>")
						.attr("href", inboxes[company])
						.text(__("Open BillCraft", null, "BillCraft"))
						.appendTo(results);
				}
				dialog.get_primary_btn().prop("disabled", false);
			},
		});
		dialog.fields_dict.files.$wrapper.html(
			`<input type="file" multiple accept=".pdf,application/pdf" aria-label="${__("PDF files", null, "BillCraft")}">
			<p class="help-box small text-muted">${__("Only PDFs, up to 20 MiB each.", null, "BillCraft")}</p>`
		);
		dialog.show();
	}

	function show(line, file, { color, status, text, name }) {
		line.empty().append(
			$("<span>").addClass(`indicator ${color}`),
			name
				? $("<a>").attr("href", frappe.utils.get_form_link("BillCraft Upload", name)).text(file.name)
				: $("<b>").text(file.name),
			document.createTextNode(` – ${status}. ${text}`)
		);
	}

	const outcome = ({ name, status, reason }) => ({
		name,
		text: reason,
		status: __(status, null, "BillCraft"),
		waiting: status === "Not Sent",
		color: { Failed: "red", "Not Sent": "orange" }[status] || "green",
	});

	// BillCraft fetches the file itself, so its answer comes later. The list of uploads also shows it.
	async function follow(dialog, line, file, name) {
		for (let tries = 0; tries < 30; tries++) {
			await new Promise((done) => setTimeout(done, 2000));
			if (!dialog.display || !line[0].isConnected) return;
			const { message } = await frappe.call("billcraft_connector.uploads.status", { name });
			const result = outcome(message);
			show(line, file, result);
			if (!result.waiting) return;
		}
	}

	async function send(company, file) {
		const failed = (text) => ({ color: "red", status: __("Not sent", null, "BillCraft"), text });
		if (file.size > 20 * 1024 * 1024) return failed(__("The file is larger than 20 MiB.", null, "BillCraft"));
		const form = new FormData();
		form.append("company", company);
		form.append("file", file, file.name);
		try {
			const response = await fetch("/api/method/billcraft_connector.uploads.upload", {
				method: "POST",
				headers: { "X-Frappe-CSRF-Token": frappe.csrf_token, Accept: "application/json" },
				body: form,
			});
			const reply = await response.json();
			if (!response.ok) {
				const messages = JSON.parse(reply._server_messages || "[]").map((text) => JSON.parse(text).message);
				return failed(messages.join(" ") || __("ERPNext refused the file.", null, "BillCraft"));
			}
			return outcome(reply.message);
		} catch {
			return failed(__("The connection was interrupted. Look at the list of BillCraft Uploads before you try again.", null, "BillCraft"));
		}
	}
})();
