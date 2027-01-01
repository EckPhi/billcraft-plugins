{% include "billcraft_connector/billcraft_connector/page/billcraft/shared.js" %}

frappe.pages["billcraft"].on_page_load = (wrapper) => {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("BillCraft", null, "BillCraft"), single_column: true });
	const METHOD = "/api/method/billcraft_connector.";

	async function call(method, { query, form, json } = {}) {
		let response, reply;
		try {
			response = await fetch(METHOD + method + (query ? `?${new URLSearchParams(query)}` : ""), {
				method: form || json ? "POST" : "GET",
				headers: { "X-Frappe-CSRF-Token": frappe.csrf_token, Accept: "application/json", ...(json && { "Content-Type": "application/json" }) },
				// A form would change the line breaks of the values.
				body: json ? JSON.stringify(json) : form,
			});
			reply = await response.json();
		} catch {
			// The page has its own text for an interrupted connection.
			throw new Error();
		}
		if (response.ok) return reply.message;
		const messages = JSON.parse(reply._server_messages || "[]").map((text) => JSON.parse(text).message);
		// ERPNext can format its messages.
		const text = new DOMParser().parseFromString(messages.join(" "), "text/html").body.textContent;
		const error = new Error(text || (response.status === 403 ? __("You cannot see supplier invoices of this company.", null, "BillCraft") : __("ERPNext refused the request.", null, "BillCraft")));
		error.refused = response.status === 403;
		throw error;
	}

	const form = (values) => {
		const data = new FormData();
		for (const [name, value] of Object.entries(values)) data.append(name, ...[value].flat());
		return data;
	};
	const uploaded = ({ name, status, reason }) => ({
		id: name, text: reason,
		state: { "Not Sent": "waiting", Accepted: "accepted", "Already in BillCraft": "duplicate" }[status] || "failed",
	});

	page.main[0].style.setProperty("--bc-accent", "var(--btn-primary, #171717)");
	page.main[0].style.setProperty("--bc-on-accent", "var(--neutral, #fff)");
	wrapper.billcraft = window.billcraftPage.mount(page.main[0], {
		erp: "ERPNext",
		locale: (frappe.boot.lang || "en").replace("_", "-"),
		_t: (text) => __(text, null, "BillCraft"),
		load: (company) => call("page.state", { query: company ? { company } : {} }),
		upload: async (company, file) => uploaded(await call("uploads.upload", { form: form({ company, file: [file, file.name] }) })),
		retry: async (name) => uploaded(await call("uploads.retry", { form: form({ name }) })),
		uploadLink: (name) => frappe.utils.get_form_link("BillCraft Upload", name),
		links: {
			load: (company) => call("links.state", { query: { company } }),
			search: (company, skip) => call("links.search", { form: form({ company, skip }) }),
			link: (company, values) => call("links.link", { form: form({ company, ...values }) }),
			address: ({ name }) => frappe.utils.get_form_link("Purchase Invoice", name),
		},
		suppliers: {
			load: (company) => call("supplier_sync.state", { query: { company } }),
			search: (company, waiting, billcraft) => call("supplier_sync.search", { json: { company, waiting, billcraft } }),
			start: (company, chosen) => call("supplier_sync.start", { json: { company, chosen } }),
			keep: (company, values) => call("supplier_sync.keep", { json: { company, ...values } }),
			save: (company, values) => call("supplier_sync.save", { json: { company, ...values } }),
			link: (company, values) => call("supplier_sync.link", { json: { company, ...values } }),
			createSupplier: (company, values) => call("supplier_sync.create_supplier", { json: { company, ...values } }),
			createVendor: (company, values) => call("supplier_sync.create_vendor", { json: { company, ...values } }),
			address: ({ record }) => frappe.utils.get_form_link("Supplier", record),
		},
		credits: {
			load: (company, limit, recent) => call("credit_notes.state", { query: { company, limit, recent } }),
			prepare: (company, note, shares) => call("credit_notes.prepare", { query: { company, note, shares: JSON.stringify(shares) } }),
			assign: (company, note, shares, token) =>
				call("credit_notes.assign", { form: form({ company, note, shares: JSON.stringify(shares), token }) }),
			undo: (company, assignment) => call("credit_notes.undo", { form: form({ company, assignment }) }),
			address: (id) => frappe.utils.get_form_link("Purchase Invoice", id),
			booking: ({ id }) => frappe.utils.get_form_link("Bank Transaction", id),
			assignNote: __("ERPNext books a journal entry dated today for each invoice, with its Payment Reconciliation. If the exchange rates differ, it also books the difference.", null, "BillCraft"),
			undoNote: __("ERPNext cancels the journal entry. The credit note and the invoice are open again.", null, "BillCraft"),
		},
		bank: {
			load: (company, limit) => call("bank_matching.state", { query: { company, limit } }),
			prepare: (company, booking, invoices) => call("bank_matching.prepare", { query: { company, booking, invoices: JSON.stringify(invoices) } }),
			match: (company, booking, invoices, token) =>
				call("bank_matching.match", { form: form({ company, booking, invoices: JSON.stringify(invoices), token }) }),
			undo: (company, match) => call("bank_matching.undo", { form: form({ company, match }) }),
			link: ({ id }) => frappe.utils.get_form_link("Bank Transaction", id),
			matchNote: __("ERPNext books a payment entry dated %s and matches it with the booking.", null, "BillCraft"),
			undoNote: __("ERPNext cancels the payment entry. The booking and the invoices are open again.", null, "BillCraft"),
		},
	});
};

// ERPNext keeps the page when somebody goes elsewhere, so it asks again after a return.
frappe.pages["billcraft"].on_page_show = (wrapper) => wrapper.billcraft?.refresh();
