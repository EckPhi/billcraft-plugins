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

	function element(tag, attributes, ...children) {
		const node = document.createElement(tag);
		for (const [name, value] of Object.entries(attributes || {})) {
			if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
			else if (value === true) node.setAttribute(name, "");
			else if (value !== false && value !== null && value !== undefined) node.setAttribute(name, value);
		}
		// Text always stays text, because the names come from outside.
		node.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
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
	 * Returns the functions `show(company)`, `refresh()` and `close()`. Nothing is loaded before the first call.
	 */
	function mount(root, { erp, locale, _t: translate, load, upload, retry, uploadLink, bank }) {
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
		const drawn = new Map();

		const live = element("div", { class: "bc-hidden", role: "status" });
		const parts = Object.fromEntries(["top", "notes", "bank", "matched", "work", "upload", "recent"].map((name) => [name, element("div", { class: `bc-${name}` })]));
		const page = element("div", { class: "billcraft-page" }, live, parts.top, parts.notes,
			element("div", { class: "bc-columns" }, element("div", { class: "bc-first" }, parts.work, parts.bank, parts.matched), element("div", { class: "bc-side" }, parts.upload, parts.recent)));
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
			overdue: [_t("Overdue"), "bad"],
			partly_paid: [_t("Partly paid"), "warn"],
			no_due_date: [_t("Unpaid without a due date"), "warn"],
			overpaid: [_t("Overpaid"), "warn"],
			payment_unknown: [_t("Payment unknown"), "warn"],
			type_question: [_t("Invoice or credit note?"), "warn"],
			missing_tag: [_t("Missing tag"), "warn"],
			missing_pdf: [_t("Missing PDF"), "bad"],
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
			if (text) return [element("section", { class: "bc-card", "aria-label": _t("Open in BillCraft") }, element("header", {}, element("h2", {}, _t("Open in BillCraft"))), note(text))];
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
		}

		async function openScreen(booking) {
			const own = choice;
			if (own.busy) return;
			await step(own, () => bank.openScreen(company, booking.id));
			draw();
		}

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
					...(bank && {
						bank: [bookings, bankProblem, bankSaid, allBookings, choice, data.company],
						matched: [bookings?.matched, bookings?.undo, undoing, data.company],
					}),
				}),
			};
			for (const [name, build] of Object.entries({ top, notes, bank: bankPart, matched: matchedPart, work, upload: uploadPart, recent })) {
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
			}
			draw();
			plan();
			// The result of an upload changes no booking.
			if (found && (!quiet || Date.now() - bankAt >= LATER)) await refreshBank();
		}

		function plan() {
			clearTimeout(timer);
			const waits = data?.connection?.state === "active" && data.uploads.recent.some((file) => file.state === "waiting");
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
