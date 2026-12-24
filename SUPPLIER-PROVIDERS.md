# Austrian supplier evidence providers

Add this repository as a Git source under **Settings → Provider Plugins → Manage sources**.
Install the desired package, then activate its revision for the selected organization and
review the requested endpoint. Run lookups from **Supplier evidence** in invoice review.

| Package | Lookup input | Returned evidence |
| --- | --- | --- |
| [GISA v1](src/gisa-v1/manifest.json) | GISA trade number and registered company name or holder surname | Trade number, holder name, trade location and a Firmenbuch holder reference when supplied |
| [Austrian Firmenbuch HVD](src/firmenbuch-hvd/manifest.json) | Firmenbuch number, including the check letter | Official legal name and registered business address from the current short extract |

Both interfaces are free. GISA v1 requires BillCraft with named HTTPS endpoint support.
Firmenbuch HVD also requires SOAP and host API-key support and a [JustizOnline IWG grant](https://justizonline.gv.at/jop/web/iwg) for the intended use.
In BillCraft versions after 2.8.0, open **Organization settings** on the installed provider in
**Settings → Provider Plugins**, enter the approved JustizOnline HVD key under **API key**, and
save it before you activate the provider. Each organization has its own key.

In BillCraft 2.8.0, or to provide the key through deployment secrets, configure the following entry
in BillCraft's host-only `BILLCRAFT_SUPPLIER_HTTPS_GRANTS` environment variable with the actual
organization ID. A key saved in the settings takes precedence.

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

HVD provides company-register evidence. Check VAT UID separately. GISA results describe an
individual trade and its holder. Missing or inactive records are inconclusive for supplier
identity. Both providers retain evidence only for the current review response.

The sources and synthetic tests are in `src/gisa-v1/` and `src/firmenbuch-hvd/`. See
[Wasm plugins](README.md#wasm-plugins) for how to add, change, and build a provider.

Sources are the [GISA public interface](https://www.bmwet.gv.at/en/Topics/Enterprise/GISA-Austrian-Business-Licence-Information-System/GISA-interface.html)
and the [BMJ HVD dataset and reuse terms](https://justizonline.gv.at/jop/web/iwg/terms).
