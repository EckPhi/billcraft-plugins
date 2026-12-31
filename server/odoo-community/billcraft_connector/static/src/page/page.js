import { Component, onMounted, onWillUnmount, signal } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { rpc } from "@web/core/network/rpc";
import { registry } from "@web/core/registry";
import { user, userBus } from "@web/core/user";
import { useBus } from "@web/core/utils/hooks";
import { Layout } from "@web/search/layout";

/** The part of the BillCraft page that belongs to Odoo. The rest is in shared.js. */
export class BillcraftPage extends Component {
    static template = "billcraft_connector.Page";
    static components = { Layout };
    root = signal.ref();

    setup() {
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
