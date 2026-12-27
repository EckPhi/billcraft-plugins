# Austrian supplier evidence providers

1. In BillCraft, open **Settings → Provider Plugins** and install the package from the built-in
   **BillCraft Plugins** store. You do not need to add a source.
2. Select the organization and open **Organization settings** on the installed provider.
   BillCraft 2.8.0 calls this **Organization activation**.
3. For Firmenbuch HVD, enter your JustizOnline HVD key under **API key** and select
   **Save API key**. Each organization has its own key. BillCraft 2.8.0 does not have this field, so
   [provide the key through the server](#provide-the-firmenbuch-key-through-the-server) instead.
4. Review the requested endpoint, select **Allow transient supplier evidence in invoice review**,
   and then select **Activate**.
5. In invoice review, open **Supplier evidence** in the vendor picker, choose the provider, enter
   the identifier, and select **Look up supplier**.

| Package | Lookup input | Returned evidence |
| --- | --- | --- |
| [GISA v1](src/gisa-v1/manifest.json) | GISA trade number and registered company name or holder surname | Trade number, holder name, trade location and a Firmenbuch holder reference when supplied |
| [Austrian Firmenbuch HVD](src/firmenbuch-hvd/manifest.json) | Firmenbuch number, including the check letter | Official legal name and registered business address from the current short extract |

Both interfaces are free and require BillCraft 2.8.0 or later. Firmenbuch HVD also requires a [JustizOnline IWG grant](https://justizonline.gv.at/jop/web/iwg) for the intended use.

## Provide the Firmenbuch key through the server

In BillCraft 2.8.0, or to keep the key in deployment secrets, configure the following entry in
BillCraft's host-only `BILLCRAFT_SUPPLIER_HTTPS_GRANTS` environment variable and restart BillCraft.
`GET /api/orgs` returns the organization ID. In versions after 2.8.0, a key saved in the settings
takes precedence over this variable.

```json
[
  {
    "organization": "<BillCraft organization ID>",
    "package": "firmenbuch-hvd",
    "lookup": "https://justizonline.gv.at/jop/api/at.gv.justiz.fbw/ws",
    "reconcile": null,
    "api_key": "<approved JustizOnline HVD key>"
  }
]
```

## Evidence

HVD provides company-register evidence. Check VAT UID separately. GISA results describe an
individual trade and its holder. Missing or inactive records are inconclusive for supplier
identity. Both providers retain evidence only for the current review response.

The sources and synthetic tests are in `src/gisa-v1/` and `src/firmenbuch-hvd/`. See
[Wasm plugins](README.md#wasm-plugins) for how to add, change, and build a provider.

Sources are the [GISA public interface](https://www.bmwet.gv.at/en/Topics/Enterprise/GISA-Austrian-Business-Licence-Information-System/GISA-interface.html)
and the [BMJ HVD dataset and reuse terms](https://justizonline.gv.at/jop/web/iwg/terms).
