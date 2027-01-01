/** @odoo-module ignore */
// The BillCraft page. The ERPNext app and the Odoo module contain the same copy of this file. Each has a small part of
// its own that opens the page and calls the ERP's server.
(() => {
	const MAX_SIZE = 20 * 1024 * 1024;
	const FIRST = 5;
	// While BillCraft fetches a file, its result usually comes within seconds.
	const SOON = 3000;
	const LATER = 60000;
	const SOON_TRIES = 40;
	const BOOKINGS = 50;
	const NOTES = 50;
	const ASSIGNED = 10;

	function element(tag, attributes, ...children) {
		const node = document.createElement(tag);
		for (const [name, value] of Object.entries(attributes || {})) {
			if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
			else if (value === true) node.setAttribute(name, "");
			else if (value !== false && value !== null && value !== undefined) node.setAttribute(name, value);
		}
		// Text always stays text, because the names come from outside.
		node.append(...children.flat(Infinity).filter((child) => child !== null && child !== undefined && child !== false));
		return node;
	}

	/**
	 * Shows the page in `root`. The ERP's part has:
	 *   erp: its name, locale: such as "de-AT", _t: translates a text,
	 *   load(company), upload(company, file), retry(id): call the server, and throw an error with a text for people.
	 *   It has `refused` if the person has no access.
	 *   uploadLink(id): the address of an upload.
	 *   bank: the bank bookings of a company, with load(company, limit), prepare(company, booking, invoices),
	 *   match(company, booking, invoices, token), undo(company, match), link(booking): its address,
	 *   matchNote and undoNote: what the ERP does, and optionally openScreen(company, booking).
	 *   credits: the credit notes of a company, with load(company, limit, recent), prepare(company, note, shares),
	 *   assign(company, note, shares, token), undo(company, assignment), address(id): of an invoice or credit note,
	 *   booking(booking): the address of a bank booking, and assignNote and undoNote: what the ERP does.
	 *   links: links between invoices that both sides have, with load(company), search(company, skip),
	 *   link(company, { document, version, record, revision }), and address(invoice).
	 *   suppliers: the vendor sync, with load(company), search(company, waiting, billcraft): how many entries to skip,
	 *   start(company, [{ vendor, version }]), keep and save(company, { vendor, field, billcraft, erp }),
	 *   link(company, { vendor, version, record }), createSupplier(company, { vendor, version }),
	 *   createVendor(company, { record, version }), and address({ record }).
	 * Returns the functions `show(company)`, `refresh()` and `close()`. Nothing is loaded before the first call.
	 */
	function mount(root, { erp, locale, _t: translate, load, upload, retry, uploadLink, bank, credits: crediting, links: linking, suppliers: syncer }) {
		// `%s` stands for the value.
		const _t = (text, value) => String(translate(text)).replace("%s", () => value);
		let company = null, data = null, problem = null, turn = 0, timer = null, tries = 0, closed = false, busy = false;
		// Files that the ERP does not have yet, or has refused.
		let sending = [];
		// Why an upload could not be sent again. A result that came later counts more.
		const refusals = new Map();
		const open = new Set();
		// The bookings, and what the person is doing with one of them. The money is only booked after `plan` was shown.
		let bookings = null, bankProblem = null, bankTurn = 0, bankAt = 0, limit = BOOKINGS, allBookings = false, bankSaid = null;
		let choice = null, undoing = null;
		// The credit notes, and what the person is doing with one of them. `amounts` has what they entered for each picked invoice.
		let credits = null, creditsProblem = null, creditsTurn = 0, creditsAt = 0, creditLimit = NOTES, assignedLimit = ASSIGNED;
		let allCredits = false, creditsSaid = null, assigning = null, unassigning = null;
		// BillCraft's invoices without a record in the ERP, and the match that the person looks at. `confirm` is its record.
		let links = null, linksProblem = null, linksTurn = 0, linksAt = 0, allLinks = false, allMissing = false, linksSaid = null, comparing = null, searching = false;
		// Suppliers that differ or that only one side has, and the row that the person has opened, with its `kind`, `id` and `version`.
		let suppliers = null, suppliersProblem = null, suppliersTurn = 0, suppliersAt = 0, suppliersSaid = null, deciding = null, searchingSuppliers = false;
		const allSuppliers = new Set();
		const drawn = new Map();

		const live = element("div", { class: "bc-hidden", role: "status" });
		const parts = Object.fromEntries(["top", "notes", "links", "missing", "suppliers", "single", "bank", "matched", "credits", "assigned", "work", "upload", "recent"].map((name) => [name, element("div", { class: `bc-${name}` })]));
		const page = element("div", { class: "billcraft-page" }, live, parts.top, parts.notes,
			element("div", { class: "bc-columns" }, element("div", { class: "bc-first" }, parts.work, parts.links, parts.suppliers, parts.bank, parts.matched, parts.credits, parts.assigned, parts.missing, parts.single), element("div", { class: "bc-side" }, parts.upload, parts.recent)));
		root.replaceChildren(page);

		// ---------- formats ----------

		const formatted = (format, value) => {
			try {
				return format(value);
			} catch {
				return null;
			}
		};
		const date = (text) => text && (formatted((value) => new Intl.DateTimeFormat(locale, { dateStyle: "medium" }).format(value), new Date(`${text}T00:00`)) || text);
		const month = (text) => text && (formatted((value) => new Intl.DateTimeFormat(locale, { month: "long", year: "numeric" }).format(value), new Date(`${text}-01T00:00`)) || text);
		const time = (text) => formatted((value) => new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "short" }).format(value), new Date(text)) || "";
		const money = ({ amount, currency }) =>
			formatted((value) => new Intl.NumberFormat(locale, { style: "currency", currency }).format(value), Number(amount)) || `${amount} ${currency}`;

		// ---------- texts ----------

		const sectionTexts = (id) => ({
			inbox: [_t("Invoices to review"), _t("No invoice is waiting for a review.")],
			erp_records: [_t("ERP records to decide"), _t("No ERP record needs a decision.")],
			issues: [_t("Open issues"), _t("There are no open issues.")],
		})[id] || [_t("Other"), _t("Nothing is open.")];
		// The names and colors that BillCraft uses for them.
		const kindTexts = (kind) => ({
			review: [null],
			erp_sync: [_t("Needs a decision"), "warn"],
			vendor_sync: [_t("Vendor in the ERP"), "warn"],
			overdue: [_t("Overdue"), "bad"],
			partly_paid: [_t("Partly paid"), "warn"],
			no_due_date: [_t("Unpaid without a due date"), "warn"],
			overpaid: [_t("Overpaid"), "warn"],
			payment_unknown: [_t("Payment unknown"), "warn"],
			type_question: [_t("Invoice or credit note?"), "warn"],
			same_invoice: [_t("Same invoice twice?"), "warn"],
			higher_price: [_t("Higher than usual"), "warn"],
			missing_tag: [_t("Missing tag"), "warn"],
			missing_pdf: [_t("Missing PDF"), "bad"],
			missing_invoice: [_t("Missing invoice"), "warn"],
			export_failed: [_t("Export failed"), "bad"],
			monthly_export: [_t("Monthly export"), "warn"],
			bank_data: [_t("Bank data"), "warn"],
			collection: [_t("Collecting"), "bad"],
			plugin_missing: [_t("Plugin not installed"), "bad"],
		})[kind] || [_t("Open"), "warn"];
		const problemText = (reason) => ({
			credential: _t("BillCraft rejected the credential. It may have been revoked."),
			permission: _t("The credential does not have this scope."),
			unreachable: _t("BillCraft could not be reached."),
			unconfirmed: _t("BillCraft did not answer in time."),
			busy: _t("BillCraft is not ready."),
			unsupported: _t("This version of BillCraft has no change notifications, or the address is wrong."),
		})[reason] || _t("There is no BillCraft server at the configured address.");
		const uploadTexts = (state) => ({
			sending: [_t("Sending…"), "warn"],
			waiting: [_t("Waiting for BillCraft"), "warn"],
			accepted: [_t("In BillCraft"), "good"],
			duplicate: [_t("Already in BillCraft"), "good"],
			failed: [_t("Failed"), "bad"],
			refused: [_t("Not sent"), "bad"],
		})[state] || [state, "warn"];

		// ---------- parts ----------

		const chip = ([text, tone]) => text && element("span", { class: `bc-chip bc-${tone}` }, text);
		const note = (text, tone, ...more) => element("p", { class: `bc-note bc-${tone || "plain"}` }, text, ...more);
		const outside = (url, text, attributes) => element("a", { href: url, target: "_blank", rel: "noopener noreferrer", ...attributes }, text);

		function top() {
			const { connection, companies, inbox, overview } = data;
			const [text, tone] = !connection ? [problem ? "" : _t("Loading…"), "plain"] : {
				active: [_t("Connected to BillCraft"), "good"],
				away: [_t("BillCraft is not connected right now"), "warn"],
				never: [_t("BillCraft has not connected yet"), "warn"],
			}[connection.state];
			const choice = companies.length > 1 && element("label", { class: "bc-company" }, element("span", {}, _t("Company")),
				element("select", { "data-key": "company", onchange: (event) => show(event.target.value) },
					companies.map(({ id, name }) => element("option", { value: id, selected: id === data.company }, name))));
			const address = inbox || overview?.sections.find((section) => section.id === "inbox")?.url;
			return [
				problem && note(problem, "bad", " ", element("button", { type: "button", class: "bc-link", "data-key": "again", onclick: () => refresh() }, _t("Try again"))),
				element("div", { class: "bc-bar" },
					text && element("p", { class: `bc-state bc-${tone}` }, text),
					element("div", { class: "bc-actions" }, choice || null,
						address ? outside(address, _t("Open BillCraft"), { class: "bc-button", "data-key": "open" }) : null)),
			];
		}

		function notes() {
			const { connection } = data;
			const found = [];
			if (connection.state === "never") {
				found.push(note(_t("An administrator can turn on the plugin for %s in BillCraft, under Settings, Plugins.", erp)));
			} else {
				found.push(note(_t("Last contact: %s", time(connection.seen))));
			}
			// Over the live connection, BillCraft hears about changes anyway.
			if (connection.problem && connection.state !== "active") {
				found.push(note(_t("BillCraft did not get the last change notification. %s", problemText(connection.problem)), "bad"));
			}
			return found;
		}

		function entry(section, item) {
			const kind = kindTexts(item.kind);
			const details = [item.title && item.invoice_number, date(item.invoice_date), month(item.month)].filter(Boolean);
			const content = [
				element("span", { class: "bc-main" },
					element("span", { class: "bc-title" }, item.title || item.invoice_number || month(item.month) || kind[0] || _t("Without a name")),
					element("span", { class: "bc-detail" }, details.join(" · "))),
				element("span", { class: "bc-end" },
					item.amount && element("span", { class: "bc-amount" }, money(item.amount)),
					item.due && element("span", { class: "bc-detail" }, _t("Due %s", date(item.due)))),
				chip(kind),
			];
			return element("li", {}, item.url
				? outside(item.url, "", { class: "bc-row", "data-key": `${section.id}/${item.id}` }).appendChild(element("span", { class: "bc-cells" }, content)).parentNode
				: element("div", { class: "bc-row" }, element("span", { class: "bc-cells" }, content)));
		}

		function section(found) {
			const [title, empty] = sectionTexts(found.id);
			const all = open.has(found.id);
			const shown = all ? found.entries : found.entries.slice(0, FIRST);
			const more = found.entries.length - FIRST;
			// The count is complete, but BillCraft only sends the first entries.
			const rest = found.count - found.entries.length;
			return element("section", { class: "bc-card", "aria-label": title },
				element("header", {},
					element("h2", {}, title, " ", element("span", { class: "bc-count" }, new Intl.NumberFormat(locale).format(found.count))),
					found.url && found.count ? outside(found.url, _t("Open in BillCraft"), { "data-key": `${found.id}/all`, "aria-label": `${_t("Open in BillCraft")}: ${title}` }) : null),
				found.count ? element("ul", { class: "bc-list" }, shown.map((item) => entry(found, item))) : note(empty),
				more > 0 && element("button", {
					type: "button", class: "bc-link bc-more", "aria-expanded": String(all), "data-key": `${found.id}/more`,
					onclick: () => { if (!open.delete(found.id)) open.add(found.id); draw(); },
				}, all ? _t("Show fewer") : _t("Show %s more", more)),
				(all || more <= 0) && rest > 0 ? note(_t("%s more are only in BillCraft.", rest)) : null);
		}

		function work() {
			const { connection, overview } = data;
			const text = {
				unknown: connection.state === "active"
					? _t("This BillCraft does not send its open work. Update BillCraft and its plugin for %s.", erp)
					: _t("What is open in BillCraft appears here after it has connected."),
				off: _t("BillCraft does not share its open work. An administrator can turn on “Show open work in the ERP” on the page of the plugin for %s in BillCraft.", erp),
				limited: _t("You can only see some supplier invoices, so the open work of BillCraft is not shown to you."),
			}[overview.state];
			if (text) return [element("section", { class: "bc-card", "aria-label": _t("Open work in BillCraft") }, element("header", {}, element("h2", {}, _t("Open work in BillCraft"))), note(text))];
			return [
				connection.state !== "active" && note(_t("This is the open work from %s. It can have changed.", time(overview.received)), "warn"),
				...overview.sections.map(section),
			];
		}

		function uploadPart() {
			const { uploads, connection } = data;
			const header = element("header", {}, element("h2", {}, _t("Upload supplier invoices")));
			const card = (...content) => [element("section", { class: "bc-card", "aria-label": _t("Upload supplier invoices") }, header, ...content)];
			if (!uploads.allowed) return card(note(_t("You need the right to create supplier invoices to upload files.")));
			if (!uploads.possible) return card(note(_t("BillCraft does not accept uploads for this company yet. An administrator can allow them on the page of the plugin for %s in BillCraft.", erp)));
			const input = element("input", {
				type: "file", multiple: true, accept: ".pdf,application/pdf", "data-key": "files",
				onchange: () => { const files = [...input.files]; input.value = ""; send(files); },
			});
			const zone = element("div", {
				class: "bc-drop",
				ondragover: (event) => { event.preventDefault(); zone.classList.add("bc-over"); },
				ondragleave: (event) => { if (!zone.contains(event.relatedTarget)) zone.classList.remove("bc-over"); },
				ondrop: (event) => { event.preventDefault(); zone.classList.remove("bc-over"); send([...event.dataTransfer.files]); },
			}, element("label", { class: "bc-button bc-primary" }, _t("Choose PDFs"), input),
			element("span", { class: "bc-detail" }, _t("or drop them here. Up to 20 MiB each.")));
			return card(zone, connection.state !== "active" && !data.inbox
				? note(_t("Files wait in %s until BillCraft is connected again.", erp)) : null);
		}

		function refusal({ id, at, state }) {
			const [before, reason] = refusals.get(id) || [];
			return state === "failed" && before === at && reason;
		}

		function recent() {
			const rows = [
				...sending.filter((file) => file.company === data.company).map((file) => ({ ...file, local: true })),
				...data.uploads.recent,
			];
			if (!rows.length) return [];
			return [element("section", { class: "bc-card", "aria-label": _t("Recent uploads") },
				element("header", {}, element("h2", {}, _t("Recent uploads"))),
				element("ul", { class: "bc-list" }, rows.map((file) => element("li", { class: "bc-row" },
					element("span", { class: "bc-cells" },
						element("span", { class: "bc-main" },
							file.local ? element("span", { class: "bc-title" }, file.file_name)
								: element("a", { class: "bc-title", href: uploadLink(file.id), "data-key": `upload/${file.id}` }, file.file_name),
							element("span", { class: "bc-detail" }, refusal(file) || file.text || "")),
						element("span", { class: "bc-end" }, file.at && element("span", { class: "bc-detail" }, time(file.at))),
						chip(uploadTexts(file.state))),
					file.state === "refused" && element("button", {
						type: "button", class: "bc-link", "data-key": `dismiss/${file.id}`, "aria-label": `${_t("Dismiss")}: ${file.file_name}`,
						onclick: () => { sending = sending.filter((other) => other.id !== file.id); draw(); },
					}, _t("Dismiss")),
					file.state === "failed" && data.uploads.allowed && element("button", {
						type: "button", class: "bc-link", "data-key": `retry/${file.id}`, "aria-disabled": busy && "true", "aria-label": `${_t("Try again")}: ${file.file_name}`,
						onclick: () => again(file),
					}, _t("Try again"))))))];
		}

		// ---------- bank bookings ----------

		const reasonText = (reason) => ({
			number: _t("Invoice number"),
			reference: _t("Payment reference"),
			iban: _t("IBAN"),
			vendor: _t("Supplier"),
			amount: _t("Same amount"),
		})[reason] || reason;
		const button = (text, key, onclick, attributes) => element("button", { type: "button", class: "bc-button", "data-key": key, onclick, ...attributes }, text);
		const isZero = ({ amount }) => !Number(amount);

		function bankCard(...content) {
			return element("section", { class: "bc-card", "aria-label": _t("Bank bookings to match") },
				element("header", {}, element("h2", {}, _t("Bank bookings to match"),
					bookings?.state === "on" && [" ", element("span", { class: "bc-count" }, new Intl.NumberFormat(locale).format(bookings.bookings.length) + (bookings.more ? "+" : ""))])),
				...content.flat().filter(Boolean));
		}

		function bankPart() {
			const failed = bankProblem && element("div", { class: "bc-inside" }, note(bankProblem, "bad", " ",
				element("button", { type: "button", class: "bc-link", "data-key": "bank/again", onclick: () => refreshBank() }, _t("Try again"))));
			if (!bookings) return [bankCard(failed || note(_t("Loading…")))];
			if (bookings.state !== "on") return [];
			const all = bookings.bookings;
			const shown = allBookings ? all : all.slice(0, FIRST);
			return [bankCard(failed,
				bankSaid && element("div", { class: "bc-inside" }, note(bankSaid, "good")),
				!all.length && !bookings.more && note(_t("No outgoing booking is open.")),
				bookings.incomplete && note(_t("There are very many open invoices. Only the ones due last are suggested.")),
				all.length > 0 && element("ul", { class: "bc-list" }, shown.map(bookingRow)),
				(all.length > FIRST || bookings.more) && element("button", {
					type: "button", class: "bc-link bc-more", "data-key": "bank/more",
					onclick: () => {
						if (!allBookings && all.length > FIRST) allBookings = true;
						else if (bookings.more) { allBookings = true; limit += BOOKINGS; refreshBank(); } else allBookings = false;
						draw();
					},
				}, !allBookings && all.length > FIRST ? _t("Show %s more", all.length - FIRST) : bookings.more ? _t("Show older bookings") : _t("Show fewer")))];
		}

		function bookingRow(booking) {
			const { id, candidates } = booking;
			const chosen = choice?.id === id;
			const payable = candidates.filter((invoice) => invoice.payable).length;
			const partly = Number(booking.open.amount) !== Number(booking.amount.amount) || booking.open.currency !== booking.amount.currency;
			const { payments } = booking;
			const state = payments.length ? [_t("Payment exists"), "warn"] : booking.chosen.length ? [_t("Suggestion"), "good"]
				: payable ? [_t("Please choose"), "warn"] : [_t("No open invoice fits"), "plain"];
			const title = booking.title || booking.text || _t("Without a name");
			return element("li", { class: "bc-row" },
				element("span", { class: "bc-cells" },
					element("span", { class: "bc-main" },
						element("a", { class: "bc-title", href: bank.link(booking), "data-key": `booking/${id}/link` }, title),
						element("span", { class: "bc-detail" }, [date(booking.date), booking.title && booking.text, booking.account].filter(Boolean).join(" · "))),
					element("span", { class: "bc-end" }, element("span", { class: "bc-amount" }, money(booking.amount)),
						partly && element("span", { class: "bc-detail" }, _t("%s open", money(booking.open)))),
					chip(state)),
				payments.length > 0 && note(_t("%s has the same amount and no bank booking yet. If it is this payment, match both in %e.", payments.join(", ")).replace("%e", () => erp)),
				candidates.length > 0 && element("button", {
					type: "button", class: "bc-link", "data-key": `booking/${id}`, "aria-expanded": String(chosen), "aria-label": `${_t("Show invoices")}: ${title}`,
					onclick: () => { if (choice?.busy) return; choice = chosen ? null : { id, picked: [...booking.chosen], plan: null, error: null, busy: false }; bankSaid = null; draw(); },
				}, chosen ? _t("Hide invoices") : _t("Show invoices")),
				chosen && choicePart(booking));
		}

		function choicePart(booking) {
			if (choice.plan) return planPart(booking);
			const selectable = bookings.allowed && !bookings.screen;
			return element("div", { class: "bc-choice", role: "group", "aria-label": _t("Invoices that the booking may pay") },
				booking.candidates.map((invoice) => {
					const content = [
						element("span", { class: "bc-main" }, element("span", { class: "bc-title" }, `${invoice.vendor} · ${invoice.number}`),
							element("span", { class: "bc-detail" }, [date(invoice.date), invoice.due && _t("Due %s", date(invoice.due))].filter(Boolean).join(" · ")),
							element("span", { class: "bc-detail" }, invoice.payable ? _t("Fits: %s", invoice.reasons.map(reasonText).join(", ")) : invoice.held ? _t("On hold in %s", erp) : _t("Another currency. Match it in %s.", erp))),
						element("span", { class: "bc-end" }, element("span", { class: "bc-amount" }, _t("%s open", money(invoice.open)))),
					];
					const key = `invoice/${booking.id}/${invoice.id}`;
					return element(selectable && invoice.payable ? "label" : "div", { class: "bc-cells bc-pick" },
						selectable && invoice.payable && element("input", {
							type: "checkbox", "data-key": key, checked: choice.picked.includes(invoice.id), disabled: choice.busy,
							onchange: (event) => {
								choice.picked = event.target.checked ? [...choice.picked, invoice.id] : choice.picked.filter((other) => other !== invoice.id);
								choice.error = null;
								draw();
							},
						}), content);
				}),
				booking.hidden > 0 && note(_t("%s more invoices may fit. Match this booking in %e if it is one of them.", booking.hidden).replace("%e", () => erp)),
				choice.error && note(choice.error, "bad"),
				!bookings.allowed ? note(_t("You need more accounting rights to match bookings."))
					: element("div", { class: "bc-actions" }, bookings.screen
						? button(_t("Match in %s", erp), `booking/${booking.id}/screen`, () => openScreen(booking), { class: "bc-button bc-primary", "aria-disabled": choice.busy && "true" })
						: button(_t("Check amounts"), `booking/${booking.id}/check`, () => prepare(booking), { class: "bc-button bc-primary", "aria-disabled": (choice.busy || !choice.picked.length) && "true" })));
		}

		function planPart(booking) {
			const { plan, error, busy } = choice;
			return element("div", { class: "bc-choice", role: "group", "aria-label": _t("Confirm the match") },
				element("p", {}, _t("%s goes to:", money(plan.paid)), " ", element("strong", {}, plan.vendor)),
				element("ul", { class: "bc-plan" }, plan.invoices.map((invoice) => element("li", { class: "bc-cells" },
					element("span", { class: "bc-main" }, invoice.number),
					element("span", { class: "bc-end" }, element("span", { class: "bc-amount" }, money(invoice.paid)),
						element("span", { class: "bc-detail" }, isZero(invoice.left) ? _t("Paid in full") : _t("%s stays open", money(invoice.left))))))),
				!isZero(plan.rest) && note(_t("%s of the booking stays open.", money(plan.rest)), "warn"),
				note(bank.matchNote.replace("%s", () => date(plan.date))),
				error && note(error, "bad"),
				element("div", { class: "bc-actions" },
					button(busy ? _t("Matching…") : _t("Match"), `booking/${booking.id}/match`, () => match(booking), { class: "bc-button bc-primary", "aria-disabled": busy && "true" }),
					button(_t("Back"), `booking/${booking.id}/back`, () => { if (busy) return; choice = { ...choice, plan: null, error: null }; draw(); focus(`booking/${booking.id}/check`); }, { "aria-disabled": busy && "true" })));
		}

		function matchedPart() {
			if (bookings?.state !== "on" || !bookings.matched.length) return [];
			return [element("section", { class: "bc-card", "aria-label": _t("Matched on this page") },
				element("header", {}, element("h2", {}, _t("Matched on this page"))),
				element("ul", { class: "bc-list" }, bookings.matched.map((found) => {
					const asked = undoing?.id === found.id;
					return element("li", { class: "bc-row" },
						element("span", { class: "bc-cells" },
							element("span", { class: "bc-main" }, element("span", { class: "bc-title" }, found.title || _t("Without a name")),
								element("span", { class: "bc-detail" }, [date(found.date), found.invoices.join(", ")].filter(Boolean).join(" · "))),
							element("span", { class: "bc-end" }, element("span", { class: "bc-amount" }, money(found.amount)))),
						bookings.undo && !asked && element("button", {
							type: "button", class: "bc-link", "data-key": `undo/${found.id}`, "aria-label": `${_t("Undo")}: ${found.title} ${found.invoices.join(", ")}`,
							onclick: () => { if (undoing?.busy) return; undoing = { id: found.id, busy: false, error: null }; draw(); focus(`undo/${found.id}/no`); },
						}, _t("Undo")),
						asked && element("div", { class: "bc-choice", role: "group", "aria-label": _t("Undo this match?") },
							note(bank.undoNote), undoing.error && note(undoing.error, "bad"),
							element("div", { class: "bc-actions" },
								button(undoing.busy ? _t("Undoing…") : _t("Undo match"), `undo/${found.id}/yes`, () => undo(found), { "aria-disabled": undoing.busy && "true" }),
								button(_t("Keep match"), `undo/${found.id}/no`, () => { if (undoing.busy) return; undoing = null; draw(); focus(`undo/${found.id}`); }, { "aria-disabled": undoing.busy && "true" }))));
				})))];
		}

		const focus = (key) => [...page.querySelectorAll("[data-key]")].find((node) => node.dataset.key === key)?.focus({ preventScroll: true });
		const interrupted = (error) => error.message || _t("The connection to %s was interrupted.", erp);

		function forgetBank() {
			bookings = bankProblem = bankSaid = choice = undoing = null;
			limit = BOOKINGS;
			allBookings = false;
		}

		async function refreshBank() {
			if (!bank || !company) return;
			const own = ++bankTurn, target = company;
			bankAt = Date.now();
			let found = null, failure = null;
			try {
				found = await bank.load(target, limit);
			} catch (error) {
				failure = interrupted(error);
				if (error.refused) forgetBank();
			}
			if (closed || own !== bankTurn || target !== company) return;
			bankProblem = failure;
			if (found) {
				bookings = found;
				if (choice && !choice.busy && !found.bookings?.some(({ id }) => id === choice.id)) choice = null;
				if (choice && !choice.busy && !choice.plan) {
					// Somebody else can have paid one of them.
					const { candidates } = found.bookings.find(({ id }) => id === choice.id);
					choice.picked = choice.picked.filter((picked) => candidates.some(({ id, payable }) => payable && id === picked));
				}
				if (undoing && !undoing.busy && !found.matched?.some(({ id }) => id === undoing.id)) undoing = null;
			}
			draw();
		}

		/** Runs one step for a choice. The person can meanwhile have gone to another company. */
		async function step(own, action) {
			Object.assign(own, { busy: true, error: null });
			draw();
			try {
				return [await action()];
			} catch (error) {
				own.error = interrupted(error);
				live.textContent = own.error;
				return null;
			} finally {
				own.busy = false;
			}
		}

		async function prepare(booking) {
			const own = choice;
			if (own.busy || !own.picked.length) return;
			const found = await step(own, () => bank.prepare(company, booking.id, own.picked));
			if (closed || choice !== own) return;
			if (found) [own.plan] = found;
			draw();
			if (found) focus(`booking/${booking.id}/match`);
			else refreshBank();
		}

		async function match(booking) {
			const own = choice, target = company;
			if (own.busy) return;
			const found = await step(own, () => bank.match(target, booking.id, own.plan.invoices.map(({ id }) => id), own.plan.token));
			if (closed || target !== company) return;
			if (found) {
				bankSaid = _t("%s was matched.", `${own.plan.vendor}, ${money(own.plan.paid)}`);
				live.textContent = bankSaid;
				if (choice === own) choice = null;
			} else {
				// The amounts can have changed, so they have to be checked again.
				own.plan = null;
			}
			draw();
			await refreshBank();
			// The open amounts of the invoices have changed.
			if (found) await refreshCredits();
		}

		async function undo(found) {
			const own = undoing, target = company;
			if (own.busy) return;
			const done = await step(own, () => bank.undo(target, found.id));
			if (closed || target !== company) return;
			if (done) {
				bankSaid = _t("The match with %s was undone.", found.invoices.join(", "));
				live.textContent = bankSaid;
				if (undoing === own) undoing = null;
			}
			draw();
			await refreshBank();
			if (done) await refreshCredits();
		}

		async function openScreen(booking) {
			const own = choice;
			if (own.busy) return;
			await step(own, () => bank.openScreen(company, booking.id));
			draw();
		}

		// ---------- credit notes ----------

		const namedText = ({ named, credited }) => ({
			unknown: _t("The credit note names invoice %s, but this supplier has no posted invoice with this number.", credited),
			several: _t("Several invoices of this supplier have the number %s. Please choose.", credited),
			paid: _t("The credit note names invoice %s, but nothing of it is open.", credited),
			hidden: _t("The credit note names invoice %s, but it is not in this list.", credited),
			blocked: _t("The credit note names invoice %s, but it cannot be assigned here.", credited),
		})[named] || null;
		const obstacleOf = (obstacle) => ({
			held: _t("On hold in %s", erp),
			payment: _t("A payment waits for its bank booking"),
			currency: _t("Another currency. Assign it in %s.", erp),
			account: _t("Another payable account. Assign it in %s.", erp),
		})[obstacle] || obstacle;
		// Exact, because 0.1 + 0.2 is not 0.3 for a browser. The ERP refuses more digits than the currency has.
		const units = (amount) => {
			const found = /^(\d{1,12})(?:\.(\d{1,8}))?$/.exec(String(amount).trim());
			return found && BigInt(found[1] + (found[2] || "").padEnd(8, "0"));
		};
		const smaller = (one, other) => (units(one) < units(other) ? one : other);
		const amountOf = (value) => {
			const text = value.toString().padStart(9, "0");
			return `${text.slice(0, -8)}.${text.slice(-8)}`.replace(/(\.\d\d)?0+$/, "$1").replace(/\.$/, "");
		};
		/** What is left of the credit note without this invoice, but not more than the invoice needs. */
		function proposed(credit, invoice) {
			const used = Object.values(assigning.amounts).reduce((sum, amount) => sum + (units(amount) || 0n), 0n);
			const left = units(credit.open.amount) - used;
			return left > 0n ? smaller(amountOf(left), invoice.open.amount) : "";
		}
		const picked = () => Object.keys(assigning.amounts);

		function creditsPart() {
			const count = credits?.state === "on" && number(credits.notes.length + credits.drafts.length) + (credits.more ? "+" : "");
			const card = (...content) => [element("section", { class: "bc-card", "aria-label": _t("Credit notes to assign") },
				element("header", {}, element("h2", {}, _t("Credit notes to assign"), count && [" ", element("span", { class: "bc-count" }, count)])),
				...content.flat().filter(Boolean))];
			const failed = creditsProblem && element("div", { class: "bc-inside" }, note(creditsProblem, "bad", " ",
				element("button", { type: "button", class: "bc-link", "data-key": "credits/again", onclick: () => refreshCredits() }, _t("Try again"))));
			if (!credits) return card(failed || note(_t("Loading…")));
			if (credits.state !== "on") return [];
			const all = [...credits.notes, ...credits.drafts.map((draft) => ({ ...draft, draft: true }))];
			const shown = allCredits ? all : all.slice(0, FIRST);
			return card(failed,
				creditsSaid && element("div", { class: "bc-inside" }, note(creditsSaid, "good")),
				!all.length && !credits.more && note(_t("No supplier credit note is open.")),
				credits.incomplete && note(_t("There are very many open invoices. Only the ones due first are shown.")),
				all.length > 0 && element("ul", { class: "bc-list" }, shown.map(creditRow)),
				(all.length > FIRST || credits.more) && element("button", {
					type: "button", class: "bc-link bc-more", "data-key": "credits/more",
					onclick: () => {
						if (!allCredits && all.length > FIRST) allCredits = true;
						else if (credits.more) { allCredits = true; creditLimit += NOTES; refreshCredits(); } else allCredits = false;
						draw();
					},
				}, !allCredits && all.length > FIRST ? _t("Show %s more", number(all.length - FIRST)) : credits.more ? _t("Show older credit notes") : _t("Show fewer")));
		}

		function creditRow(credit) {
			const key = `credit/${credit.id}`;
			const opened = assigning?.id === credit.id;
			const partly = !credit.draft && units(credit.open.amount) !== units(credit.total.amount);
			const refunded = credit.refunds?.length > 0 || credit.payments?.length > 0;
			const state = credit.draft ? [_t("Draft"), "plain"] : refunded ? [_t("Refund?"), "warn"] : credit.chosen.length ? [_t("Suggestion"), "good"]
				: credit.candidates.some(({ obstacle }) => !obstacle) ? [_t("Please choose"), "warn"] : [_t("No open invoice"), "plain"];
			const title = credit.vendor || credit.number || _t("Without a name");
			return element("li", { class: "bc-row" },
				element("span", { class: "bc-cells" },
					element("span", { class: "bc-main" },
						element("a", { class: "bc-title", href: crediting.address(credit.id), "data-key": `${key}/link` }, title),
						element("span", { class: "bc-detail" }, [credit.vendor && credit.number, date(credit.date), credit.credited && _t("for invoice %s", credit.credited)].filter(Boolean).join(" · "))),
					element("span", { class: "bc-end" }, element("span", { class: "bc-amount" }, money(credit.total)),
						partly && element("span", { class: "bc-detail" }, _t("%s open", money(credit.open)))),
					chip(state)),
				credit.draft && note(credit.at_once
					? _t("As soon as somebody posts it in %e, it reduces invoice %s.", credit.at_once).replace("%e", () => erp)
					: _t("It can be assigned after somebody has posted it in %s.", erp)),
				credit.refunds?.length > 0 && note(_t("This may be the refund of the supplier:"), "plain", credit.refunds.map((booking) => [" ",
					element("a", { href: crediting.booking(booking), "data-key": `${key}/refund/${booking.id}` }, [date(booking.date), booking.title, money(booking.open)].filter(Boolean).join(" · ")), "."]).flat(),
				" ", _t("If it is, do not assign the credit note. Match both in %s.", erp)),
				credit.payments?.length > 0 && note(_t("%s refunds this credit note and waits for its bank booking. Do not assign it then.", credit.payments.join(", "))),
				!credit.draft && element("button", {
					type: "button", class: "bc-link", "data-key": key, "aria-expanded": String(opened), "aria-label": `${_t("Show invoices")}: ${title} ${credit.number || ""}`,
					onclick: () => {
						if (assigning?.busy) return;
						assigning = opened ? null : { id: credit.id, amounts: {}, plan: null, error: null, busy: false };
						if (assigning) for (const id of credit.chosen) assigning.amounts[id] = proposed(credit, credit.candidates.find((invoice) => invoice.id === id));
						creditsSaid = null;
						draw();
					},
				}, opened ? _t("Hide invoices") : _t("Show invoices")),
				opened && assignPart(credit));
		}

		function assignPart(credit) {
			if (assigning.plan) return assignmentPlan(credit);
			const { amounts, busy, error } = assigning;
			const text = namedText(credit);
			return element("div", { class: "bc-choice", role: "group", "aria-label": _t("Invoices that the credit note may belong to") },
				text && note(text),
				credit.candidates.map((invoice) => {
					const key = `credit/${credit.id}/${invoice.id}`;
					const selectable = credits.allowed && !invoice.obstacle, chosen = selectable && Object.hasOwn(amounts, invoice.id);
					return element("div", { class: "bc-credit" },
						element(selectable ? "label" : "div", { class: "bc-cells bc-pick" },
							selectable && element("input", {
								type: "checkbox", "data-key": key, checked: chosen, disabled: busy,
								onchange: (event) => {
									if (event.target.checked) amounts[invoice.id] = proposed(credit, invoice);
									else delete amounts[invoice.id];
									assigning.error = null;
									draw();
								},
							}),
							element("span", { class: "bc-main" }, element("span", { class: "bc-title" }, invoice.number),
								element("span", { class: "bc-detail" }, [date(invoice.date), invoice.due && _t("Due %s", date(invoice.due))].filter(Boolean).join(" · ")),
								(invoice.obstacle || invoice.named) && element("span", { class: "bc-detail" }, invoice.obstacle ? obstacleOf(invoice.obstacle) : _t("Named on the credit note"))),
							element("span", { class: "bc-end" }, element("span", { class: "bc-amount" }, _t("%s open", money(invoice.open))))),
						chosen && element("label", { class: "bc-share" }, _t("Assign"), " ",
							element("input", {
								type: "number", min: "0", step: "any", inputmode: "decimal", value: amounts[invoice.id], "data-key": `${key}/amount`, disabled: busy,
								"aria-label": `${_t("Amount for invoice %s", invoice.number)}`,
								// Drawing again would move the cursor.
								oninput: (event) => { amounts[invoice.id] = event.target.value; },
								onkeydown: (event) => { if (event.key === "Enter") prepareAssignment(credit); },
							}), " ", credit.open.currency));
				}),
				!credit.candidates.length && note(_t("This supplier has no open invoice in %s.", erp)),
				credit.hidden > 0 && note(_t("%s more invoices are open. Assign the credit note in %e if it belongs to one of them.", number(credit.hidden)).replace("%e", () => erp)),
				note(_t("If the supplier pays the money back to the bank, leave the credit note open and match the bank booking in %s.", erp)),
				error && note(error, "bad"),
				!credits.allowed ? note(_t("You need more accounting rights to assign credit notes."))
					: credit.candidates.some(({ obstacle }) => !obstacle) && element("div", { class: "bc-actions" },
						button(_t("Check amounts"), `credit/${credit.id}/check`, () => prepareAssignment(credit), { class: "bc-button bc-primary", "aria-disabled": (busy || !picked().length) && "true" })));
		}

		function assignmentPlan(credit) {
			const { plan, error, busy } = assigning;
			const key = `credit/${credit.id}`;
			return element("div", { class: "bc-choice", role: "group", "aria-label": _t("Confirm the assignment") },
				element("p", {}, _t("%s of this credit note goes to:", money(plan.assigned))),
				element("ul", { class: "bc-plan" }, plan.invoices.map((invoice) => element("li", { class: "bc-cells" },
					element("span", { class: "bc-main" }, invoice.number),
					element("span", { class: "bc-end" }, element("span", { class: "bc-amount" }, money(invoice.assigned)),
						element("span", { class: "bc-detail" }, isZero(invoice.left) ? _t("Settled in full") : _t("%s stays open", money(invoice.left))))))),
				!isZero(plan.rest) && note(_t("%s of the credit note stays open.", money(plan.rest)), "warn"),
				note(crediting.assignNote),
				error && note(error, "bad"),
				element("div", { class: "bc-actions" },
					button(busy ? _t("Assigning…") : _t("Assign"), `${key}/assign`, () => assign(credit), { class: "bc-button bc-primary", "aria-disabled": busy && "true" }),
					button(_t("Back"), `${key}/back`, () => { if (busy) return; assigning = { ...assigning, plan: null, error: null }; draw(); focus(`${key}/check`); }, { "aria-disabled": busy && "true" })));
		}

		function assignedPart() {
			if (credits?.state !== "on" || !credits.assigned.length) return [];
			return [element("section", { class: "bc-card", "aria-label": _t("Assigned credit notes") },
				element("header", {}, element("h2", {}, _t("Assigned credit notes"))),
				element("ul", { class: "bc-list" }, credits.assigned.map((found) => {
					const key = `assigned/${found.id || found.note.id}`, asked = found.id && unassigning?.id === found.id;
					return element("li", { class: "bc-row" },
						element("span", { class: "bc-cells" },
							element("span", { class: "bc-main" }, element("span", { class: "bc-title" }, found.vendor || _t("Without a name")),
								element("span", { class: "bc-detail" }, date(found.date), " · ", _t("Credit note"), " ",
									element("a", { href: crediting.address(found.note.id), "data-key": `${key}/note` }, found.note.number), " · ", _t("Invoice"), " ",
									element("a", { href: crediting.address(found.invoice.id), "data-key": `${key}/invoice` }, found.invoice.number))),
							element("span", { class: "bc-end" }, element("span", { class: "bc-amount" }, money(found.amount)))),
						!found.id && note(_t("%s assigned it when somebody posted the credit note. To undo this, cancel the credit note there.", erp)),
						found.id && credits.undo && !asked && element("button", {
							type: "button", class: "bc-link", "data-key": key, "aria-label": `${_t("Undo")}: ${found.note.number}, ${found.invoice.number}`,
							onclick: () => { if (unassigning?.busy) return; unassigning = { id: found.id, busy: false, error: null }; draw(); focus(`${key}/no`); },
						}, _t("Undo")),
						asked && element("div", { class: "bc-choice", role: "group", "aria-label": _t("Undo this assignment?") },
							note(crediting.undoNote), unassigning.error && note(unassigning.error, "bad"),
							element("div", { class: "bc-actions" },
								button(unassigning.busy ? _t("Undoing…") : _t("Undo assignment"), `${key}/yes`, () => unassign(found), { "aria-disabled": unassigning.busy && "true" }),
								button(_t("Keep assignment"), `${key}/no`, () => { if (unassigning.busy) return; unassigning = null; draw(); focus(key); }, { "aria-disabled": unassigning.busy && "true" }))));
				})),
				credits.more_assigned && element("button", {
					type: "button", class: "bc-link bc-more", "data-key": "assigned/more", onclick: () => { assignedLimit += NOTES; refreshCredits(); },
				}, _t("Show older assignments")))];
		}

		function forgetCredits() {
			credits = creditsProblem = creditsSaid = assigning = unassigning = null;
			creditLimit = NOTES;
			assignedLimit = ASSIGNED;
			allCredits = false;
			creditsTurn++;
		}

		async function refreshCredits() {
			if (!crediting || !company) return;
			const own = ++creditsTurn, target = company;
			creditsAt = Date.now();
			let found = null, failure = null;
			try {
				found = await crediting.load(target, creditLimit, assignedLimit);
			} catch (error) {
				failure = interrupted(error);
				if (closed || own !== creditsTurn || target !== company) return;
				if (error.refused) forgetCredits();
			}
			if (closed || target !== company || (found && own !== creditsTurn)) return;
			creditsProblem = failure;
			if (found) {
				credits = found;
				if (assigning && !assigning.busy) {
					const credit = found.notes?.find(({ id }) => id === assigning.id);
					if (!credit) assigning = null;
					else if (!assigning.plan) {
						// Somebody else can have paid one of them.
						for (const id of picked()) if (!credit.candidates.some((invoice) => !invoice.obstacle && invoice.id === id)) delete assigning.amounts[id];
					}
				}
				if (unassigning && !unassigning.busy && !found.assigned?.some(({ id }) => id === unassigning.id)) unassigning = null;
			}
			draw();
		}

		const sharesOf = (amounts) => Object.entries(amounts).map(([id, amount]) => ({ id, amount: String(amount).trim() }));

		async function prepareAssignment(credit) {
			const own = assigning, target = company;
			if (own.busy || !Object.keys(own.amounts).length) return;
			if (Object.values(own.amounts).some((amount) => !units(amount))) {
				own.error = _t("Enter an amount for each chosen invoice.");
				live.textContent = own.error;
				draw();
				return;
			}
			const shares = sharesOf(own.amounts);
			const found = await step(own, () => crediting.prepare(target, credit.id, shares));
			if (closed || assigning !== own) return;
			if (found) Object.assign(own, { plan: found[0], shares });
			draw();
			if (found) focus(`credit/${credit.id}/assign`);
			else refreshCredits();
		}

		async function assign(credit) {
			const own = assigning, target = company;
			if (own.busy) return;
			const found = await step(own, () => crediting.assign(target, credit.id, own.shares, own.plan.token));
			if (closed || target !== company) return;
			if (found) {
				creditsSaid = _t("%s was assigned.", `${own.plan.vendor}, ${money(own.plan.assigned)}`);
				live.textContent = creditsSaid;
				if (assigning === own) assigning = null;
			} else {
				// The amounts can have changed, so they have to be checked again.
				own.plan = null;
			}
			draw();
			await refreshCredits();
			// The open amounts of the invoices have changed.
			if (found) await refreshBank();
		}

		async function unassign(found) {
			const own = unassigning, target = company;
			if (own.busy) return;
			const done = await step(own, () => crediting.undo(target, found.id));
			if (closed || target !== company) return;
			if (done) {
				creditsSaid = _t("The assignment of %s was undone.", found.note.number);
				live.textContent = creditsSaid;
				if (unassigning === own) unassigning = null;
			}
			draw();
			await refreshCredits();
			if (done) await refreshBank();
		}

		// ---------- links between existing invoices ----------

		const number = (value) => new Intl.NumberFormat(locale).format(value);
		// While BillCraft works on a link.
		const linked = () => Boolean(links?.entries?.some(({ asked }) => asked?.state === "waiting"));
		const basisText = (basis) => ({
			invoice_number: _t("Same invoice number and supplier"),
			document: _t("Names this BillCraft document"),
		})[basis] || basis;
		const obstacleText = (obstacle) => ({
			vendor: _t("BillCraft does not know which supplier in %s this is. Choose it in BillCraft, on the page of the plugin.", erp),
			blocked: _t("The invoice in BillCraft lacks something, for example a date or a required tag. So BillCraft has not looked for it."),
		})[obstacle] || _t("BillCraft could not search %s for this invoice. Check again later.", erp);
		const refusedText = (reason) => ({
			invoice_changed: _t("The invoice in BillCraft has changed."),
			record_changed: _t("The invoice in %s has changed.", erp),
			invoice_linked: _t("The invoice in BillCraft already belongs to another one in %s.", erp),
			record_linked: _t("The invoice in %s already belongs to another one in BillCraft.", erp),
			record_gone: _t("BillCraft did not find the invoice in %s.", erp),
			cancelled: _t("The invoice in %s was cancelled.", erp),
			other_kind: _t("One is an invoice, and the other is a credit note."),
			not_accepted: _t("The invoice is no longer accepted in BillCraft."),
			transfer_open: _t("BillCraft is transferring this invoice right now."),
			not_allowed: _t("BillCraft no longer allows links from %s.", erp),
			no_right: _t("Whoever asked for it may no longer change this invoice."),
			unsupported: _t("This version of BillCraft cannot link invoices from %s.", erp),
		})[reason] || _t("BillCraft could not link the invoice. Try again later.");
		const problemOfList = (reason) => ({
			not_allowed: _t("BillCraft no longer allows links from %s.", erp),
			unsupported: _t("This version of BillCraft does not fit to this page. Update both."),
		})[reason] || _t("BillCraft could not search %s for its invoices. Check again later.", erp);
		const kindText = (kind) => (kind === "credit_note" ? _t("Credit note") : _t("Invoice"));
		const nameOf = (item) => item.invoice_number || item.vendor || _t("Without a number");

		function linksPart() {
			const card = (...content) => [element("section", { class: "bc-card", "aria-label": _t("Invoices to link") },
				element("header", {}, element("h2", {}, _t("Invoices to link"),
					typeof links?.count === "number" && [" ", element("span", { class: "bc-count" }, number(links.count))]),
				links?.state === "on" && button(links.waiting || searching ? _t("Checking…") : _t("Check again"), "links/check", () => search(0),
					{ class: "bc-link", "aria-disabled": (links.waiting || searching) && "true" })),
				...content.flat().filter(Boolean))];
			const inside = (text, tone, ...more) => element("div", { class: "bc-inside" }, note(text, tone, ...more));
			const failed = linksProblem && inside(linksProblem, "bad", " ",
				element("button", { type: "button", class: "bc-link", "data-key": "links/again", onclick: () => refreshLinks() }, _t("Try again")));
			if (!links) return card(failed || note(_t("Loading…")));
			if (links.state === "hidden") return [];
			if (links.state === "off") return card(note(_t("Here you can link invoices that BillCraft and %s both have. An administrator can turn on “Let people link invoices in the ERP” on the page of the plugin in BillCraft.", erp)));
			if (links.state === "limited") return card(note(_t("You can only see some supplier invoices, so the invoices of BillCraft are not shown to you.")));
			const all = links.entries;
			const shown = allLinks ? all : all.slice(0, FIRST);
			return card(failed,
				links.problem && inside(problemOfList(links.problem), "bad"),
				linksSaid && inside(linksSaid.text, linksSaid.tone),
				!links.active && inside(_t("BillCraft is not connected right now. This list can have changed."), "warn"),
				note([_t("BillCraft has these invoices, but does not know them in %s.", erp), links.checked && _t("Checked %s.", time(links.checked)),
					links.skip > 0 && _t("The first %s are left out.", number(links.skip))].filter(Boolean).join(" ")),
				links.checked && !all.length && note(links.count ? _t("All invoices of this part are linked.") : _t("No invoice is without a link.")),
				all.length > 0 && element("ul", { class: "bc-list" }, shown.map(linkRow)),
				all.length > FIRST && element("button", {
					type: "button", class: "bc-link bc-more", "aria-expanded": String(allLinks), "data-key": "links/more",
					onclick: () => { allLinks = !allLinks; draw(); },
				}, allLinks ? _t("Show fewer") : _t("Show %s more", number(all.length - FIRST))),
				(allLinks || all.length <= FIRST) && (links.next !== null || links.skip > 0) && element("div", { class: "bc-inside bc-actions" },
					links.next !== null && button(_t("Check the next invoices"), "links/next", () => search(links.next), { "aria-disabled": (links.waiting || searching) && "true" }),
					links.skip > 0 && button(_t("Back to the first ones"), "links/first", () => search(0), { "aria-disabled": (links.waiting || searching) && "true" })),
				links.links.length > 0 && element("div", { class: "bc-link-recent" }, element("h3", {}, _t("Linked on this page")),
					element("ul", { class: "bc-list" }, links.links.map(recentLink))));
		}

		function recentLink(found) {
			const state = { waiting: [_t("Waiting for BillCraft"), "warn"], linked: [_t("Linked"), "good"] }[found.state] || [_t("Not linked"), "bad"];
			return element("li", { class: "bc-row" }, element("span", { class: "bc-cells" },
				element("span", { class: "bc-main" },
					element("a", { class: "bc-title", href: linking.address(found), "data-key": `linked/${found.id}` }, [found.title, found.name].filter(Boolean).join(" · ")),
					element("span", { class: "bc-detail" }, [found.state === "failed" && refusedText(found.reason), found.person, time(found.at)].filter(Boolean).join(" · "))),
				chip(state)));
		}

		function linkRow(found) {
			const key = `links/${found.id}`;
			const opened = comparing?.id === found.id;
			const free = found.matches.filter((match) => !match.linked);
			const waits = found.asked?.state === "waiting";
			const state = waits ? [_t("Waiting for BillCraft"), "warn"] : free.length > 1 ? [_t("%s possible matches", number(free.length)), "warn"]
				: free.length ? [_t("Possible match"), "good"] : found.obstacle ? [_t("Not checked"), "warn"] : found.matches.length || found.hidden ? [_t("No free match"), "plain"] : [_t("No match"), "plain"];
			const title = found.vendor || nameOf(found);
			return element("li", { class: "bc-row" },
				element("span", { class: "bc-cells" },
					element("span", { class: "bc-main" },
						found.url ? outside(found.url, title, { class: "bc-title", "data-key": `${key}/open` }) : element("span", { class: "bc-title" }, title),
						element("span", { class: "bc-detail" }, [found.kind === "credit_note" && kindText(found.kind), found.vendor && found.invoice_number, date(found.invoice_date)].filter(Boolean).join(" · "))),
					found.total && element("span", { class: "bc-end" }, element("span", { class: "bc-amount" }, money(found.total))),
					chip(state)),
				found.asked?.state === "failed" && note(`${_t("Not linked")}. ${refusedText(found.asked.reason)}`, "bad"),
				!waits && element("button", {
					type: "button", class: "bc-link", "data-key": key, "aria-expanded": String(opened), "aria-label": `${found.matches.length ? _t("Compare") : _t("Details")}: ${title} ${found.invoice_number || ""}`,
					onclick: () => { if (comparing?.busy) return; comparing = opened ? null : { id: found.id, version: found.version, confirm: null, error: null, busy: false }; linksSaid = null; draw(); },
				}, opened ? _t("Close") : found.matches.length ? _t("Compare") : _t("Details")),
				opened && !waits && comparePart(found));
		}

		function comparePart(found) {
			return element("div", { class: "bc-choice", role: "group", "aria-label": _t("Possible matches") },
				comparing.error && note(comparing.error, "bad"),
				found.matches.map((match) => matchPart(found, match)),
				found.obstacle && note(obstacleText(found.obstacle), "warn"),
				found.hidden > 0 && note(_t("%s more invoices may fit, but you cannot see them. Ask somebody with more rights.", number(found.hidden))),
				!found.matches.length && !found.hidden && !found.obstacle && note(_t("%s has no invoice with this number from this supplier.", erp)),
				!found.matches.length && found.url && element("p", {}, outside(found.url, _t("Open the invoice in BillCraft to create a draft"), { "data-key": `links/${found.id}/create` })));
		}

		function matchPart(found, match) {
			const key = `links/${found.id}/${match.record}`;
			const value = {
				vendor: (one) => one.vendor, invoice_number: (one) => one.invoice_number, invoice_date: (one) => date(one.invoice_date),
				due_date: (one) => date(one.due_date), total: (one) => one.total && money(one.total), kind: (one) => kindText(one.kind),
			};
			const names = {
				vendor: _t("Supplier"), invoice_number: _t("Invoice number"), invoice_date: _t("Invoice date"), due_date: _t("Due date"), total: _t("Total"), kind: _t("Type"),
			};
			const differs = match.differences;
			const confirming = comparing.confirm === match.record;
			const state = { draft: _t("Draft"), posted: _t("Posted") }[match.state] || match.state;
			return element("div", { class: "bc-link-match" },
				element("p", {}, element("a", { href: linking.address(match), "data-key": `${key}/open` }, match.name), ` · ${state} · ${basisText(match.basis)}`),
				element("table", { class: "bc-link-table" },
					element("thead", {}, element("tr", {}, element("td", {}), element("th", { scope: "col" }, "BillCraft"), element("th", { scope: "col" }, erp))),
					element("tbody", {}, Object.entries(names).map(([name, text]) => element("tr", { class: differs.includes(name) && "bc-link-differs bc-warn" },
						element("th", { scope: "row" }, text, differs.includes(name) && element("span", { class: "bc-link-mark" }, _t("Different"))),
						element("td", {}, value[name](found) || "–"), element("td", {}, value[name](match) || "–"))))),
				match.linked ? note(_t("This invoice already belongs to another one in BillCraft."), "warn")
					: !links.allowed ? note(_t("You need the right to change supplier invoices to link them."))
						: match.differences.includes("kind") ? note(_t("An invoice and a credit note cannot be linked."), "warn")
							: confirming ? element("div", { role: "group", "aria-label": _t("Confirm the link"), class: "bc-link-confirm" },
								note(_t("BillCraft then follows this invoice and creates no draft for it. Nothing changes in %s. The link cannot be undone.", erp), differs.length ? "warn" : "plain"),
								element("div", { class: "bc-actions" },
									button(comparing.busy ? _t("Linking…") : _t("Link these invoices"), `${key}/yes`, () => link(found, match), { class: "bc-button bc-primary", "aria-disabled": comparing.busy && "true" }),
									button(_t("Back"), `${key}/no`, () => { if (comparing.busy) return; comparing = { ...comparing, confirm: null }; draw(); focus(`${key}/link`); }, { "aria-disabled": comparing.busy && "true" })))
								: element("div", { class: "bc-actions" }, button(_t("Link"), `${key}/link`, () => {
									if (comparing.busy) return;
									comparing = { ...comparing, confirm: match.record, revision: match.revision, error: null };
									draw();
									focus(`${key}/no`);
								}, { class: "bc-button bc-primary", "aria-label": `${_t("Link")}: ${match.name}` })));
		}

		function missingPart() {
			const found = links?.missing;
			if (!found?.count) return [];
			const shown = allMissing ? found.invoices : found.invoices.slice(0, FIRST);
			const more = found.invoices.length - FIRST, rest = found.count - found.invoices.length;
			return [element("section", { class: "bc-card", "aria-label": _t("Invoices without a PDF in BillCraft") },
				element("header", {}, element("h2", {}, _t("Invoices without a PDF in BillCraft"), " ", element("span", { class: "bc-count" }, number(found.count) + (found.more ? "+" : "")))),
				note(_t("BillCraft has no link to these invoices of %s. If it does not have the PDF yet, upload it here and accept it in BillCraft. The invoice then appears above to link it.", erp)),
				element("ul", { class: "bc-list" }, shown.map((invoice) => {
					const input = data.uploads.allowed && data.uploads.possible && element("input", {
						type: "file", accept: ".pdf,application/pdf", "data-key": `missing/${invoice.record}/file`, "aria-label": `${_t("Upload PDF")}: ${invoice.name}`,
						onchange: () => { const files = [...input.files]; input.value = ""; send(files); },
					});
					return element("li", { class: "bc-row" }, element("span", { class: "bc-cells" },
						element("span", { class: "bc-main" },
							element("a", { class: "bc-title", href: linking.address(invoice), "data-key": `missing/${invoice.record}` }, invoice.vendor || invoice.name),
							element("span", { class: "bc-detail" }, [invoice.invoice_number, invoice.vendor && invoice.name, date(invoice.invoice_date)].filter(Boolean).join(" · "))),
						element("span", { class: "bc-end" }, element("span", { class: "bc-amount" }, money(invoice.total))),
						input && element("label", { class: "bc-button bc-link-file" }, _t("Upload PDF"), input)));
				})),
				more > 0 && element("button", {
					type: "button", class: "bc-link bc-more", "aria-expanded": String(allMissing), "data-key": "missing/more", onclick: () => { allMissing = !allMissing; draw(); },
				}, allMissing ? _t("Show fewer") : _t("Show %s more", number(more))),
				(allMissing || more <= 0) && rest > 0 && note(_t("%s more are not shown.", number(rest) + (found.more ? "+" : ""))))];
		}

		function forgetLinks() {
			links = linksProblem = linksSaid = comparing = null;
			allLinks = allMissing = searching = false;
			linksTurn++;
		}

		async function refreshLinks() {
			if (!linking || !company) return;
			const own = ++linksTurn, target = company;
			linksAt = Date.now();
			let found = null, failure = null;
			try {
				found = await linking.load(target);
			} catch (error) {
				failure = interrupted(error);
				if (error.refused) forgetLinks();
			}
			if (closed || target !== company || (own !== linksTurn && links)) return;
			linksProblem = failure;
			if (found) {
				tell(found);
				links = found;
				const current = found.entries?.find(({ id }) => id === comparing?.id);
				if (comparing && !comparing.busy && current?.version !== comparing.version) {
					// Another version is not the one that the person has compared.
					comparing = current ? { ...comparing, version: current.version, confirm: null, error: _t("The invoice in BillCraft has changed. Compare it again.") } : null;
				}
				if (comparing?.confirm && !comparing.busy) {
					const match = current.matches.find(({ record }) => record === comparing.confirm);
					if (!match || match.linked || match.revision !== comparing.revision) {
						comparing = { ...comparing, confirm: null, error: _t("Something has changed in the meantime. These are the present values. Compare them again.") };
						live.textContent = comparing.error;
					}
				}
			}
			draw();
			plan();
			// Older lists are renewed when somebody opens the page.
			if (found?.due && !searching) await search(found.skip, true);
		}

		/** Says what became of the links that were waiting. */
		function tell(found) {
			for (const { id, state: before } of links?.links || []) {
				const now = found.links?.find((link) => link.id === id);
				if (before !== "waiting" || !now || now.state === "waiting") continue;
				linksSaid = now.state === "linked"
					? { text: _t("%s was linked.", `${now.title || ""} · ${now.name}`), tone: "good" }
					: { text: `${_t("%s was not linked.", now.title || now.name)} ${refusedText(now.reason)}`, tone: "bad" };
				live.textContent = linksSaid.text;
			}
		}

		async function search(skip, quiet = false) {
			if (searching || links?.waiting) return;
			const target = company;
			searching = true;
			if (!quiet) { linksSaid = null; comparing = comparing?.busy ? comparing : null; }
			draw();
			let failure = null;
			try {
				await linking.search(target, skip);
			} catch (error) {
				failure = interrupted(error);
			}
			if (closed || target !== company) return;
			searching = false;
			tries = 0;
			if (failure) {
				linksProblem = failure;
				draw();
			} else {
				await refreshLinks();
			}
		}

		async function link(found, match) {
			const own = comparing, target = company;
			if (own.busy) return;
			const done = await step(own, () => linking.link(target, { document: found.id, version: found.version, record: match.record, revision: match.revision }));
			if (closed || target !== company) return;
			if (done && !done[0].changed) {
				if (comparing === own) comparing = null;
				live.textContent = _t("BillCraft links the invoices now.");
			} else {
				own.confirm = null;
				if (done) {
					own.error = _t("Something has changed in the meantime. These are the present values. Compare them again.");
					live.textContent = own.error;
				}
			}
			tries = 0;
			draw();
			await refreshLinks();
			if (comparing === own) focus(`links/${found.id}/${match.record}/link`);
		}

		// ---------- suppliers ----------

		// While BillCraft works on something that a person asked for here.
		const syncing = () => Boolean(suppliers?.waiting || suppliers?.requests?.some(({ state }) => state === "waiting"));
		const fieldText = (field) => ({
			name: _t("Name"), postal_address: _t("Address"), vat_id: _t("VAT ID"), tax_id: _t("Tax ID"), contact_email: _t("Email"), website: _t("Website"), bank: _t("Bank account"),
			other_banks: _t("Other bank accounts"),
		})[field] || field;
		const isBank = (field) => ["bank", "other_banks"].includes(field);
		const conditionText = ({ condition, problem: failed, details }) => failed ? [_t("Problem"), "bad"] : ({
			start: [_t("Not started"), "warn"],
			decide: details.length && details.every(({ changed }) => changed) ? [_t("Waiting for BillCraft"), "warn"] : [_t("Needs a decision"), "warn"],
			waiting: [_t("Waiting for BillCraft"), "warn"],
			shared: [_t("Linked twice"), "warn"],
			missing: [_t("Not found"), "bad"],
			inactive: [_t("Disabled"), "warn"],
		})[condition] || [_t("Open"), "warn"];
		const conditionNote = ({ condition, details }) => ({
			start: details.length ? _t("Nothing has changed yet. This is what happens after the start. BillCraft and %s then keep the supplier the same.", erp)
				: _t("Both sides are the same. After the start, BillCraft and %s keep them the same.", erp),
			shared: _t("Several vendors in BillCraft are linked to this supplier. Merge them in BillCraft, or link them with other suppliers."),
			missing: _t("BillCraft no longer finds this supplier in %s. Link another one in BillCraft.", erp),
			inactive: _t("The supplier is disabled in %s, so nothing is synced.", erp),
		})[condition];
		const syncProblem = (reason) => reason && (({
			missing: _t("BillCraft did not find the supplier in %s.", erp),
			not_allowed: _t("The BillCraft account may not change suppliers in %s. An administrator can give it the right. You can also save the values here.", erp),
			refused: _t("%s did not accept the values of BillCraft. Correct them on one side.", erp),
		})[reason] || _t("BillCraft could not save the values in %s. It tries again later.", erp));
		const requestProblem = (reason) => ({
			changed: _t("Something has changed in the meantime. Look at the present values."),
			missing: _t("BillCraft did not find the supplier any more."),
			vendor_linked: _t("The vendor in BillCraft is already linked to another supplier."),
			record_linked: _t("The supplier is already linked to another vendor in BillCraft."),
			same_name: _t("BillCraft already has a vendor with this name. Link the two instead."),
			no_right: _t("The person who asked for it no longer has the right."),
			not_allowed: _t("The vendor sync is off in BillCraft."),
			unsupported: _t("This version of BillCraft does not fit to this page. Update both."),
		})[reason] || _t("BillCraft could not do it. Try again later.");
		const searchProblem = (reason) => ({
			not_allowed: _t("The vendor sync is off in BillCraft."),
			unsupported: _t("This version of BillCraft does not fit to this page. Update both."),
		})[reason] || _t("BillCraft could not compare the suppliers. Check again later.");
		const matchText = (reason) => ({ vat_id: _t("Same VAT ID"), iban: _t("Same IBAN"), tried: _t("Chosen here before") })[reason] || reason;
		const inCard = (text, tone, ...more) => element("div", { class: "bc-inside" }, note(text, tone, ...more));
		const linkButton = (text, key, onclick, attributes) => button(text, key, onclick, { class: "bc-link", ...attributes });

		function suppliersPart() {
			const waits = searchingSuppliers || suppliers?.waiting;
			const card = (...content) => [element("section", { class: "bc-card", "aria-label": _t("Suppliers to compare") },
				element("header", {}, element("h2", {}, _t("Suppliers to compare"),
					typeof suppliers?.count === "number" && [" ", element("span", { class: "bc-count" }, number(suppliers.count))]),
				suppliers?.state === "on" && linkButton(waits ? _t("Checking…") : _t("Check again"), "suppliers/check", () => compare(0, 0), { "aria-disabled": waits && "true" })),
				...content.flat().filter(Boolean))];
			const failed = suppliersProblem && inCard(suppliersProblem, "bad", " ", linkButton(_t("Try again"), "suppliers/again", () => refreshSuppliers()));
			if (!suppliers) return card(failed || note(_t("Loading…")));
			if (suppliers.state === "hidden") return [];
			if (suppliers.state === "off") return card(note(_t("BillCraft and %s can keep the details of suppliers the same. An administrator can turn on “Sync vendors with the ERP” on the page of the plugin in BillCraft.", erp)));
			if (suppliers.state === "limited") return card(note(_t("You need the right to change all suppliers to see what is different in BillCraft.")));
			const { entries } = suppliers;
			const same = entries.filter(({ condition, details, asked }) => condition === "start" && !details.length && !asked);
			return card(failed,
				suppliers.problem && inCard(searchProblem(suppliers.problem), "bad"),
				suppliersSaid && inCard(suppliersSaid.text, suppliersSaid.tone),
				!suppliers.active && inCard(_t("BillCraft is not connected right now. This list can have changed."), "warn"),
				suppliers.checked && note([entries.length || suppliers.count ? _t("These suppliers are linked with BillCraft and need a person.") : _t("All linked suppliers are the same in BillCraft."),
					_t("Checked %s.", time(suppliers.checked)), suppliers.skipped.waiting > 0 && _t("The first %s are left out.", number(suppliers.skipped.waiting))].filter(Boolean).join(" ")),
				!suppliers.checked && !suppliers.problem && note(suppliers.active ? _t("BillCraft compares the suppliers now.") : _t("BillCraft has not compared the suppliers yet.")),
				same.length > 1 && element("div", { class: "bc-inside bc-actions" }, element("span", { class: "bc-detail" }, _t("%s suppliers are the same on both sides.", number(same.length))),
					button(_t("Start their sync"), "suppliers/same", () => startSame(same), { "aria-disabled": deciding?.busy && "true" })),
				deciding?.kind === "same" && deciding.error && inCard(deciding.error, "bad"),
				list("waiting", entries, entryRow),
				suppliers.requests.length > 0 && element("div", { class: "bc-link-recent" }, element("h3", {}, _t("Asked for on this page")),
					element("ul", { class: "bc-list" }, suppliers.requests.map(requestRow))));
		}

		/** The first rows, all of them on demand, and the way to the next part of BillCraft's list. */
		function list(name, rows, row) {
			const all = allSuppliers.has(name);
			const more = rows.length - FIRST;
			const next = suppliers.next[name], skipped = suppliers.skipped[name];
			const other = (value) => (name === "waiting" ? [value, suppliers.skipped.billcraft] : [suppliers.skipped.waiting, value]);
			const waits = (searchingSuppliers || suppliers.waiting) && "true";
			return [
				rows.length > 0 && element("ul", { class: "bc-list" }, (all ? rows : rows.slice(0, FIRST)).map(row)),
				more > 0 && element("button", {
					type: "button", class: "bc-link bc-more", "aria-expanded": String(all), "data-key": `suppliers/${name}/more`,
					onclick: () => { if (!allSuppliers.delete(name)) allSuppliers.add(name); draw(); },
				}, all ? _t("Show fewer") : _t("Show %s more", number(more))),
				(all || more <= 0) && (next || skipped > 0) && element("div", { class: "bc-inside bc-actions" },
					next && button(_t("Next suppliers"), `suppliers/${name}/next`, () => compare(...other(next)), { "aria-disabled": waits }),
					skipped > 0 && button(_t("Back to the first ones"), `suppliers/${name}/first`, () => compare(...other(0)), { "aria-disabled": waits })),
			];
		}

		function requestRow({ id, kind, title, state, reason, person, at }) {
			const text = { start_vendors: _t("Start the sync"), keep_erp_value: _t("Keep the value of %s", erp), link_vendor: _t("Link"), create_vendor: _t("Create in BillCraft") }[kind] || kind;
			const shown = { waiting: [_t("Waiting for BillCraft"), "warn"], done: [_t("Done"), "good"] }[state] || [_t("Not done"), "bad"];
			return element("li", { class: "bc-row", "data-request": id }, element("span", { class: "bc-cells" },
				element("span", { class: "bc-main" }, element("span", { class: "bc-title" }, title),
					element("span", { class: "bc-detail" }, [text, state === "failed" && requestProblem(reason), person, time(at)].filter(Boolean).join(" · "))),
				chip(shown)));
		}

		/** One row that opens what a person can do with it. */
		function supplierRow({ kind, id, version, asked, title, name, detail, state, content, open: text }) {
			const key = `suppliers/${kind}/${id}`;
			const opened = deciding?.kind === kind && deciding.id === id;
			return element("li", { class: "bc-row" },
				element("span", { class: "bc-cells" },
					element("span", { class: "bc-main" }, title, element("span", { class: "bc-detail" }, detail)),
					chip(asked ? [_t("Waiting for BillCraft"), "warn"] : state)),
				!asked && element("button", {
					type: "button", class: "bc-link", "data-key": key, "aria-expanded": String(opened), "aria-label": `${text}: ${name}`,
					onclick: () => { if (deciding?.busy) return; deciding = opened ? null : { kind, id, version, confirm: null, error: null, busy: false }; suppliersSaid = null; draw(); },
				}, opened ? _t("Close") : text),
				opened && !asked && element("div", { class: "bc-choice", role: "group", "aria-label": name }, deciding.error && note(deciding.error, "bad"), content(key)));
		}

		const inErp = (supplier, key, attributes) => element("a", { href: syncer.address(supplier), "data-key": key, ...attributes }, supplier.name);
		const inBillcraft = (url, key) => url && element("p", {}, outside(url, _t("Open in BillCraft"), { "data-key": key }));

		function entryRow(entry) {
			const { vendor, supplier, condition, details } = entry;
			const name = entry.title;
			return supplierRow({
				kind: "waiting", id: vendor, version: entry.version, asked: entry.asked, name, state: conditionText(entry), open: details.length ? _t("Compare") : _t("Details"),
				title: supplier ? inErp(supplier, `suppliers/waiting/${vendor}/erp`, { class: "bc-title" }) : element("span", { class: "bc-title" }, entry.label),
				detail: [(supplier?.name || entry.label) !== name && _t("%s in BillCraft", name), details.map(({ field }) => fieldText(field)).join(", "),
					entry.changed_by && _t("Last changed by %s", entry.changed_by)].filter(Boolean).join(" · "),
				content: (key) => [
					conditionNote(entry) && note(conditionNote(entry)),
					entry.problem && note(syncProblem(entry.problem), "bad"),
					details.length > 0 && element("table", { class: "bc-link-table" },
						element("thead", {}, element("tr", {}, element("td", {}), element("th", { scope: "col" }, "BillCraft"), element("th", { scope: "col" }, erp))),
						details.map((detail) => detailRows(entry, detail, `${key}/${detail.field}`))),
					condition === "start" && element("div", { class: "bc-actions" }, button(deciding.busy ? _t("Starting…") : _t("Start the sync"), `${key}/start`,
						() => act(() => syncer.start(company, [{ vendor, version: entry.version }]), _t("BillCraft starts the sync now.")), { class: "bc-button bc-primary", "aria-disabled": deciding.busy && "true" })),
					inBillcraft(entry.url, `${key}/open`),
				],
			});
		}

		/** What happens with one detail, and what the person can do about it. */
		function detailRows(entry, detail, key) {
			const { field, step: way, billcraft, erp: own, changed, savable } = detail;
			const bankAccount = isBank(field), others = field === "other_banks";
			// Saving adds these. The accounts that the supplier already has stay as they are.
			const known = others ? (own || "").split(", ").map((account) => account.split(" ")[0]) : [];
			const added = others ? (billcraft || "").split(", ").filter((account) => account && !known.includes(account.split(" ")[0])).join(", ") : "";
			const decides = ["decide", "waiting"].includes(entry.condition) && !changed;
			const saves = decides && way !== "from_erp", keeps = decides && way !== "from_erp" && !detail.name_taken;
			const values = { vendor: entry.vendor, field, billcraft, erp: own };
			// A bank account is only saved after a second look at exactly these values.
			const confirmed = JSON.stringify(values);
			const may = !bankAccount || suppliers.bank, checking = searchingSuppliers || suppliers.waiting;
			const text = changed ? _t("Changed in %s. BillCraft compares it again.", erp)
				: detail.name_taken ? _t("Another vendor in BillCraft already has this name. Merge the two there, or rename one.")
					: way === "conflict" ? (entry.condition === "start" ? _t("Different on both sides. After the start, a person chooses.") : _t("Different on both sides. Please choose."))
						: way === "from_erp" ? (bankAccount ? _t("Goes to BillCraft after a person confirms it there.") : _t("Goes to BillCraft."))
							: bankAccount ? _t("Goes to %s after a person confirms it here.", erp)
								: detail.by_hand ? _t("A person has to enter it in %s.", erp) : _t("Goes to %s.", erp);
			const save = () => act(() => syncer.save(company, values), _t("%s was saved.", fieldText(field)));
			const disabled = { "aria-disabled": deciding.busy && "true" };
			const actions = deciding.confirm === confirmed && saves && may ? element("div", { class: "bc-link-confirm", role: "group", "aria-label": _t("Confirm the bank account") },
				note(others ? _t("The supplier then also has %s.", added) : _t("Payments then go to %s.", billcraft), "warn", " ", !others && own && _t("Until now it was %s.", own), " ",
					_t("Ask the supplier first, with a phone number that you already know. Changed bank details are a common fraud.")),
				element("div", { class: "bc-actions" }, button(deciding.busy ? _t("Saving…") : checking ? _t("Checking…") : others ? _t("Add to the supplier") : _t("Save this bank account"), `${key}/yes`, () => { if (!checking) save(); },
						{ class: "bc-button bc-primary", "aria-disabled": (deciding.busy || checking) && "true" }),
					button(_t("Back"), `${key}/no`, () => { if (deciding.busy) return; deciding.confirm = null; draw(); focus(`${key}/save`); }, disabled)))
				: (saves || keeps) && element("div", { class: "bc-actions" },
					saves && savable && may && (!bankAccount || suppliers.active) && button(bankAccount ? _t("Check the bank account") : _t("Use the value of BillCraft"), `${key}/save`, () => {
						if (deciding.busy) return;
						if (!bankAccount) return save();
						Object.assign(deciding, { confirm: confirmed, error: null });
						draw();
						focus(`${key}/no`);
						// BillCraft can have another account by now. The button waits for the answer.
						compare(suppliers.skipped.waiting, suppliers.skipped.billcraft, true);
					}, { "aria-label": `${bankAccount ? _t("Check the bank account") : _t("Use the value of BillCraft")}: ${fieldText(field)}`, ...disabled }),
					keeps && button(_t("Keep the value of %s", erp), `${key}/keep`, () => act(() => syncer.keep(company, values), _t("BillCraft takes the value of %s now.", erp)),
						{ "aria-label": `${_t("Keep the value of %s", erp)}: ${fieldText(field)}`, ...disabled }));
			return element("tbody", {},
				element("tr", { class: way === "conflict" && "bc-link-differs bc-warn" }, element("th", { scope: "row" }, fieldText(field)), element("td", {}, billcraft || "–"), element("td", {}, own || "–")),
				element("tr", { class: "bc-supplier-step" }, element("td", { colspan: 3 }, element("span", { class: "bc-detail" }, text,
					saves && !savable && ` ${others ? _t("If an account is no longer valid, disable it on the supplier in %s.", erp) : _t("Enter it on the supplier in %s.", erp)}`, saves && savable && !may && ` ${_t("You need the right to change bank accounts to save it.")}`,
					saves && savable && may && bankAccount && !suppliers.active && ` ${_t("You can check it when BillCraft is connected again.")}`), actions)));
		}

		/** Suppliers that only one side has. */
		function singlePart() {
			if (suppliers?.state !== "on" || !suppliers.checked) return [];
			const { without } = suppliers;
			const card = (title, count, ...content) => element("section", { class: "bc-card", "aria-label": title },
				element("header", {}, element("h2", {}, title, " ", element("span", { class: "bc-count" }, number(count)))), ...content.flat().filter(Boolean));
			return [
				suppliers.vendor_count > 0 && card(_t("Suppliers only in BillCraft"), suppliers.vendor_count,
					note(_t("Link them with a supplier of %s, or create them. BillCraft then compares both.", erp)), list("billcraft", suppliers.vendors, vendorRow)),
				without?.count > 0 && card(_t("Suppliers only in %s", erp), without.count,
					note(_t("Create a vendor in BillCraft only if you get invoices from this supplier.")),
					list("erp", without.suppliers, ownRow),
					(allSuppliers.has("erp") || without.suppliers.length <= FIRST) && without.count > without.suppliers.length && note(_t("%s more are not shown.", number(without.count - without.suppliers.length)))),
			];
		}

		const detailList = (details) => element("table", { class: "bc-link-table" }, element("tbody", {}, details.filter(([, value]) => value).map(([field, value]) =>
			element("tr", {}, element("th", { scope: "row" }, fieldText(field)), element("td", { colspan: 2 }, value)))));
		const matchState = (matches) => (matches.length ? [_t("Possible match"), "good"] : [_t("No match"), "plain"]);
		const summary = (details) => details.filter(([field, value]) => value && ["vat_id", "postal_address"].includes(field)).map(([, value]) => value).join(" · ");
		const linkNow = (vendor, record) => act(() => syncer.link(company, { vendor: vendor.id, version: vendor.version, record }), _t("BillCraft links the supplier now."));

		function vendorRow(vendor) {
			const { id, name, details, matches } = vendor;
			return supplierRow({
				kind: "vendor", id, version: vendor.version, asked: vendor.asked, name, state: matchState(matches), open: _t("Link or create"),
				title: vendor.url ? outside(vendor.url, name, { class: "bc-title", "data-key": `suppliers/vendor/${id}/open` }) : element("span", { class: "bc-title" }, name),
				detail: summary(details),
				content: (key) => {
					const disabled = { "aria-disabled": deciding.busy && "true" };
					const others = suppliers.without?.suppliers.filter((supplier) => !supplier.asked && !matches.some((match) => match.id === supplier.id)) || [];
					const choice = others.length > 0 && element("select", {
						"data-key": `${key}/other`, disabled: deciding.busy, onchange: (event) => { deciding.other = event.target.value; draw(); },
					}, element("option", { value: "" }, _t("Choose…")), others.map((supplier) => element("option", { value: supplier.id, selected: deciding.other === supplier.id }, supplier.name)));
					return [
						detailList(details),
						matches.map((match) => element("div", { class: "bc-actions" }, element("span", {}, inErp(match, `${key}/${match.id}`), ` · ${matchText(match.reason)}`),
							button(_t("Link"), `${key}/${match.id}/link`, () => linkNow(vendor, match.id), { class: "bc-button bc-primary", "aria-label": `${_t("Link")}: ${match.name}`, ...disabled }))),
						choice && suppliers.without.count > suppliers.without.suppliers.length && note(_t("Only %s suppliers are listed here, the newest first. Link older ones in BillCraft.", number(suppliers.without.suppliers.length))),
						choice && element("div", { class: "bc-actions" }, element("label", { class: "bc-company" }, element("span", {}, _t("Supplier in %s", erp)), choice),
							others.some((supplier) => supplier.id === deciding.other) && button(_t("Link"), `${key}/link`, () => linkNow(vendor, deciding.other), disabled)),
						suppliers.create ? element("div", { class: "bc-actions" }, button(_t("Create in %s", erp), `${key}/create`, () => createSupplier(vendor), disabled))
							: note(_t("You need the right to create suppliers to add it to %s.", erp)),
					];
				},
			});
		}

		function ownRow(supplier) {
			const { id, name, details, version } = supplier;
			return supplierRow({
				kind: "erp", id, version, asked: supplier.asked, name, state: matchState(supplier.matches), open: _t("Link or create"),
				title: inErp(supplier, `suppliers/erp/${id}/open`, { class: "bc-title" }), detail: summary(details),
				content: (key) => {
					const disabled = { "aria-disabled": deciding.busy && "true" };
					return [
						supplier.matches.map((match) => {
							const vendor = suppliers.vendors.find((other) => other.id === match.id);
							return element("div", { class: "bc-actions" }, element("span", {}, `${match.name} · ${matchText(match.reason)}`),
								vendor && !vendor.asked && button(_t("Link"), `${key}/${match.id}/link`, () => linkNow(vendor, id), { class: "bc-button bc-primary", "aria-label": `${_t("Link")}: ${match.name}`, ...disabled }));
						}),
						element("div", { class: "bc-actions" }, button(_t("Create in BillCraft"), `${key}/create`,
							() => act(() => syncer.createVendor(company, { record: id, version }), _t("BillCraft creates the vendor now.")), disabled)),
						note(_t("Its bank account then waits for a confirmation in BillCraft.")),
					];
				},
			});
		}

		function forgetSuppliers() {
			suppliers = suppliersProblem = suppliersSaid = deciding = null;
			searchingSuppliers = false;
			allSuppliers.clear();
			suppliersTurn++;
		}

		const rowOf = ({ kind, id }) => ({ waiting: suppliers.entries?.find(({ vendor }) => vendor === id), vendor: suppliers.vendors?.find((vendor) => vendor.id === id),
			erp: suppliers.without?.suppliers.find((supplier) => supplier.id === id) })[kind];

		async function refreshSuppliers() {
			if (!syncer || !company) return;
			const own = ++suppliersTurn, target = company;
			suppliersAt = Date.now();
			let found = null, failure = null;
			try {
				found = await syncer.load(target);
			} catch (error) {
				failure = interrupted(error);
				if (error.refused) forgetSuppliers();
			}
			if (closed || target !== company || (own !== suppliersTurn && suppliers)) return;
			suppliersProblem = failure;
			if (found) {
				for (const { id, title, reason, state } of found.requests || []) {
					if (state === "waiting" || !suppliers?.requests?.some((before) => before.id === id && before.state === "waiting")) continue;
					suppliersSaid = state === "done" ? { text: _t("%s: BillCraft has done it.", title), tone: "good" } : { text: `${title}: ${requestProblem(reason)}`, tone: "bad" };
					live.textContent = suppliersSaid.text;
				}
				suppliers = found;
				const current = deciding && rowOf(deciding);
				if (deciding?.own && !deciding.busy && current && current.version !== deciding.version) {
					// The first new version is the result of what the person has just done.
					deciding = { ...deciding, version: current.version, own: false };
				} else if (deciding && !deciding.busy && current?.version !== deciding.version) {
					// The person decides on what they have seen.
					deciding = current ? { ...deciding, version: current.version, confirm: null, error: _t("Something has changed in the meantime. These are the present values.") } : null;
				}
			}
			draw();
			plan();
			// Older lists are renewed when somebody opens the page.
			if (found?.due && !searchingSuppliers) await compare(found.skipped.waiting, found.skipped.billcraft, true);
		}

		/** Asks BillCraft to compare the suppliers. */
		async function compare(waiting, billcraft, quiet = false) {
			if (searchingSuppliers || suppliers?.waiting) return;
			const target = company;
			searchingSuppliers = true;
			if (!quiet) suppliersSaid = null;
			draw();
			let failure = null;
			try {
				await syncer.search(target, waiting, billcraft);
			} catch (error) {
				failure = interrupted(error);
			}
			if (closed || target !== company) return;
			searchingSuppliers = false;
			tries = 0;
			if (failure) {
				suppliersProblem = failure;
				draw();
			} else {
				await refreshSuppliers();
			}
		}

		/** Does what the person chose for the open row. `said` can depend on the answer. */
		async function act(action, said) {
			const own = deciding, target = company;
			if (own.busy) return;
			const done = await step(own, action);
			if (closed || target !== company) return;
			own.confirm = null;
			if (done?.[0].changed) {
				own.error = _t("Something has changed in the meantime. BillCraft compares the supplier again.");
				live.textContent = own.error;
			} else if (done) {
				suppliersSaid = { text: typeof said === "function" ? said(done[0]) : said, tone: "good" };
				live.textContent = suppliersSaid.text;
				own.own = true;
				if (own.kind !== "waiting" && deciding === own) deciding = null;
			}
			tries = 0;
			draw();
			await refreshSuppliers();
			if (done?.[0].changed) await compare(suppliers?.skipped?.waiting || 0, suppliers?.skipped?.billcraft || 0, true);
		}

		function startSame(same) {
			if (deciding?.busy) return;
			deciding = { kind: "same", id: null, version: undefined, confirm: null, error: null, busy: false };
			act(() => syncer.start(company, same.map(({ vendor, version }) => ({ vendor, version }))), _t("BillCraft starts the sync now."));
		}

		const createSupplier = (vendor) => act(() => syncer.createSupplier(company, { vendor: vendor.id, version: vendor.version }), ({ left }) =>
			[_t("%s was created.", vendor.name), left.includes("bank") && _t("After the start of the sync, its bank account waits here for a confirmation."),
				left.some((field) => !isBank(field)) && _t("Enter these details yourself: %s.", left.filter((field) => !isBank(field)).map(fieldText).join(", "))].filter(Boolean).join(" "));

		// ---------- drawing ----------

		/** Replaces the parts that changed. The focus stays where it was. */
		function draw() {
			if (closed) return;
			if (!data?.company && !data?.companies?.length) {
				drawn.clear();
				for (const part of Object.values(parts)) part.replaceChildren();
				parts.top.append(problem
					? note(problem, "bad", " ", element("button", { type: "button", class: "bc-link", onclick: () => refresh() }, _t("Try again")))
					: note(data ? _t("You cannot use any company.") : _t("Loading…")));
				return;
			}
			const contents = {
				top: [problem, data.connection?.state, data.companies, data.company, data.inbox, data.overview?.sections.map(({ url }) => url)],
				...(data.connection && {
					notes: [data.connection],
					work: [data.overview, data.connection.state, data.company, [...open]],
					upload: [data.uploads.allowed, data.uploads.possible, data.connection.state, data.inbox, data.company],
					recent: [sending, data.uploads, busy, [...refusals]],
					...(linking && {
						links: [links, linksProblem, linksSaid, allLinks, comparing, searching, data.company],
						missing: [links?.missing, allMissing, data.uploads.allowed, data.uploads.possible, data.company],
					}),
					...(syncer && {
						suppliers: [suppliers, suppliersProblem, suppliersSaid, [...allSuppliers], deciding, searchingSuppliers, data.company],
						single: [suppliers, [...allSuppliers], deciding, searchingSuppliers, data.company],
					}),
					...(bank && {
						bank: [bookings, bankProblem, bankSaid, allBookings, choice, data.company],
						matched: [bookings?.matched, bookings?.undo, undoing, data.company],
					}),
					...(crediting && {
						credits: [credits, creditsProblem, creditsSaid, allCredits, assigning, data.company],
						assigned: [credits?.assigned, credits?.more_assigned, credits?.undo, unassigning, data.company],
					}),
				}),
			};
			for (const [name, build] of Object.entries({ top, notes, links: linksPart, missing: missingPart, suppliers: suppliersPart, single: singlePart, bank: bankPart, matched: matchedPart, credits: creditsPart, assigned: assignedPart, work, upload: uploadPart, recent })) {
				// Until the data of another company is there, only the company can be chosen.
				const content = JSON.stringify(contents[name] || null);
				if (drawn.get(name) === content) continue;
				drawn.set(name, content);
				const key = parts[name].contains(document.activeElement) && document.activeElement.dataset.key;
				parts[name].replaceChildren(...(contents[name] ? build().filter(Boolean) : []));
				if (!key) continue;
				const nodes = [...parts[name].querySelectorAll("[data-key]")];
				(nodes.find((node) => node.dataset.key === key) || nodes[0] || page.querySelector("[data-key]"))?.focus({ preventScroll: true });
			}
		}

		async function refresh(quiet = false) {
			const own = ++turn;
			clearTimeout(timer);
			let found = null, failure = null, refused = false;
			try {
				found = await load(company);
			} catch (error) {
				refused = error.refused;
				failure = error.message || _t("The connection to %s was interrupted.", erp);
			}
			if (closed || own !== turn) return;
			problem = failure;
			if (found) {
				data = found;
				company = found.company;
			} else if (refused) {
				// Nothing of this company may stay, and the next try starts with one that the person can use.
				data = company = null;
				forgetBank();
				forgetCredits();
				forgetLinks();
				forgetSuppliers();
			}
			draw();
			plan();
			if (found && (!quiet || links?.waiting || linked() || Date.now() - linksAt >= LATER)) await refreshLinks();
			if (found && (!quiet || syncing() || Date.now() - suppliersAt >= LATER)) await refreshSuppliers();
			// The result of an upload changes no booking.
			if (found && (!quiet || Date.now() - bankAt >= LATER)) await refreshBank();
			if (found && (!quiet || Date.now() - creditsAt >= LATER)) await refreshCredits();
		}

		function plan() {
			clearTimeout(timer);
			const waits = data?.connection?.state === "active" && (data.uploads.recent.some((file) => file.state === "waiting") || links?.waiting || linked() || syncing());
			const soon = waits && tries++ < SOON_TRIES;
			// A page in the background asks again when somebody looks at it.
			timer = setTimeout(visible, soon ? SOON : LATER);
		}
		// Also not while the ERP shows another of its pages.
		const visible = () => { if (!document.hidden && page.checkVisibility()) refresh(true); };
		document.addEventListener("visibilitychange", visible);

		function show(chosen) {
			// Nothing of the old company may stay, because a file could end up there.
			if (data && String(chosen) !== data.company) data = chosen && { companies: data.companies, company: chosen };
			company = chosen;
			problem = null;
			forgetBank();
			forgetCredits();
			forgetLinks();
			forgetSuppliers();
			tries = 0;
			open.clear();
			draw();
			return refresh();
		}

		// ---------- uploads ----------

		let queue = Promise.resolve();
		function send(files) {
			if (!files.length) return;
			const target = data.company;
			const added = files.map((file) => ({ id: `${Date.now()}-${Math.random()}`, company: target, file_name: file.name, state: "sending", text: "" }));
			sending = [...added, ...sending];
			draw();
			// One after the other, so that a slow file does not end the others.
			files.forEach((file, index) => { queue = queue.then(() => transfer(target, file, added[index])); });
		}

		async function transfer(target, file, row) {
			let text;
			try {
				if (file.size > MAX_SIZE) throw new Error(_t("The file is larger than 20 MiB."));
				const result = await upload(target, file);
				sending = sending.filter((other) => other.id !== row.id);
				text = `${file.name}: ${uploadTexts(result.state)[0]}. ${result.text || ""}`;
			} catch (error) {
				const reason = error.message || _t("The connection was interrupted. Look at the recent uploads before you try again.");
				sending = sending.map((other) => (other.id === row.id ? { ...other, state: "refused", text: reason } : other));
				text = `${file.name}: ${reason}`;
			}
			if (closed) return;
			live.textContent = text;
			tries = 0;
			await refresh(true);
		}

		async function again(file) {
			if (busy) return;
			busy = true;
			refusals.delete(file.id);
			draw();
			try {
				const result = await retry(file.id);
				live.textContent = `${file.file_name}: ${uploadTexts(result.state)[0]}. ${result.text || ""}`;
			} catch (error) {
				const reason = error.message || _t("The connection to %s was interrupted.", erp);
				refusals.set(file.id, [file.at, reason]);
				live.textContent = `${file.file_name}: ${reason}`;
			}
			busy = false;
			tries = 0;
			await refresh(true);
		}

		draw();
		return {
			show,
			refresh: () => refresh(),
			close() {
				closed = true;
				clearTimeout(timer);
				document.removeEventListener("visibilitychange", visible);
			},
		};
	}

	window.billcraftPage = { mount };
})();
