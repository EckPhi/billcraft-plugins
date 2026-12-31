import { Component, onMounted, onWillUnmount, signal } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { rpc } from "@web/core/network/rpc";
import { registry } from "@web/core/registry";
import { user, userBus } from "@web/core/user";
import { useBus, useService } from "@web/core/utils/hooks";
import { Layout } from "@web/search/layout";

/** The part of the BillCraft page that belongs to Odoo. The rest is in shared.js. */
export class BillcraftPage extends Component {
    static template = "billcraft_connector.Page";
    static components = { Layout };
    root = signal.ref();

    setup() {
        this.action = useService("action");
        onMounted(() => {
            this.page = window.billcraftPage.mount(this.root(), {
                erp: "Odoo",
                locale: user.lang || "en-US",
                _t: (text) => _t(text),
                // The page starts with the first active company, and offers the other active ones.
                load: (company) => this.call("state", { company_id: company && Number(company) }),
                upload: (company, file) => this.upload(company, file),
                retry: (id) => this.call("retry", { upload_id: Number(id) }),
                uploadLink: (id) => `/odoo/billcraft.upload/${id}`,
                links: {
                    load: (company) => this.call("links", { company_id: Number(company) }),
                    search: (company, skip) => this.call("links/search", { company_id: Number(company), skip }),
                    link: (company, values) => this.call("links/link", { company_id: Number(company), ...values }),
                    address: ({ record }) => `/odoo/account.move/${record}`,
                },
                suppliers: {
                    load: (company) => this.call("suppliers", { company_id: Number(company) }),
                    search: (company, waiting, billcraft) =>
                        this.call("suppliers/search", { company_id: Number(company), waiting, billcraft }),
                    start: (company, chosen) => this.call("suppliers/start", { company_id: Number(company), chosen }),
                    keep: (company, values) => this.call("suppliers/keep", { company_id: Number(company), ...values }),
                    save: (company, values) => this.call("suppliers/save", { company_id: Number(company), ...values }),
                    link: (company, values) => this.call("suppliers/link", { company_id: Number(company), ...values }),
                    createSupplier: (company, values) =>
                        this.call("suppliers/create_supplier", { company_id: Number(company), ...values }),
                    createVendor: (company, values) =>
                        this.call("suppliers/create_vendor", { company_id: Number(company), ...values }),
                    address: ({ record }) => `/odoo/res.partner/${record}`,
                },
                credits: {
                    load: (company, limit, recent) => this.call("credits", { company_id: Number(company), limit, recent }),
                    prepare: (company, note, shares) => this.call("credits/prepare", { company_id: Number(company), note, shares }),
                    assign: (company, note, shares, token) =>
                        this.call("credits/assign", { company_id: Number(company), note, shares, token }),
                    undo: (company, assignment) => this.call("credits/undo", { company_id: Number(company), assignment }),
                    address: (id) => `/odoo/account.move/${id}`,
                    booking: ({ entry }) => `/odoo/account.move/${entry}`,
                    assignNote: _t("Odoo reconciles the credit note with these bills."),
                    undoNote: _t("Odoo removes everything that this credit note settles of this bill. Both are open again."),
                },
                bank: {
                    load: (company, limit) => this.call("bank", { company_id: Number(company), limit }),
                    prepare: (company, booking, invoices) =>
                        this.call("bank/prepare", { company_id: Number(company), booking, invoices }),
                    match: (company, booking, invoices, token) =>
                        this.call("bank/match", { company_id: Number(company), booking, invoices, token }),
                    undo: (company, match) => this.call("bank/undo", { company_id: Number(company), match }),
                    openScreen: async (company, booking) =>
                        this.action.doAction(await this.call("bank/screen", { company_id: Number(company), booking })),
                    link: ({ entry }) => `/odoo/account.move/${entry}`,
                    matchNote: _t("Odoo reconciles the booking of %s with these bills."),
                    undoNote: _t("Odoo undoes all matches of this booking. The booking and the bills are open again."),
                },
            });
            this.page.refresh();
        });
        // Another company, or another choice of companies.
        useBus(userBus, "ACTIVE_COMPANIES_CHANGED", () => this.page?.show(null));
        onWillUnmount(() => this.page?.close());
    }

    async call(method, params) {
        try {
            const company_ids = user.activeCompanies.map((company) => company.id);
            return await rpc(`/billcraft/page/${method}`, { company_ids, ...params }, { silent: true });
        } catch (error) {
            // Without a text, the page says that the connection was interrupted.
            const refused = error.data?.name === "odoo.exceptions.AccessError";
            throw Object.assign(new Error(error.data?.message || ""), { refused });
        }
    }

    async upload(company, file) {
        const form = new FormData();
        form.append("csrf_token", odoo.csrf_token);
        form.append("company_id", company);
        form.append("file", file, file.name);
        let response, reply;
        try {
            response = await fetch("/billcraft/page/upload", { method: "POST", body: form });
            reply = await response.json();
        } catch {
            if (response?.status === 413) {
                throw new Error(_t("The file is too large for Odoo or its web server."));
            }
            throw new Error("");
        }
        if (reply.error) {
            throw new Error(reply.error);
        }
        return reply;
    }
}

registry.category("actions").add("billcraft_connector.page", BillcraftPage);
