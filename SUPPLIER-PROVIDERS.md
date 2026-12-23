# Austrian supplier evidence providers

Add this repository as a Git source under **Settings → Provider Plugins → Manage sources**.
Install the desired package, then activate its revision for the selected organization and
review the requested endpoint. Run lookups from **Supplier evidence** in invoice review.

| Package | Lookup input | Returned evidence |
| --- | --- | --- |
| [GISA v1](providers/gisa-v1/manifest.json) | GISA trade number and registered company name or holder surname | Trade number, holder name, trade location and a Firmenbuch holder reference when supplied |
| [Austrian Firmenbuch HVD](providers/firmenbuch-hvd/manifest.json) | Firmenbuch number, including the check letter | Official legal name and registered business address from the current short extract |

Both interfaces are free. GISA v1 requires BillCraft with named HTTPS endpoint support.
Firmenbuch HVD also requires SOAP and host API-key support and a [JustizOnline IWG grant](https://justizonline.gv.at/jop/web/iwg) for the intended use.
Configure the following entry in BillCraft's host-only `BILLCRAFT_SUPPLIER_HTTPS_GRANTS`
environment variable. Use the actual organization ID and supply the key through deployment
secrets.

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

CI publishes provider ZIP archives from the generated `catalog` branch. To reproduce the archives locally, use Rust 1.93.0 and its `wasm32-unknown-unknown` target and run `python3 scripts/build-wasm-packages.py`. Each archive contains `manifest.json` and `plugin.wasm`. Guest sources and
synthetic tests live in `providers/`. When changing a previously packaged provider, bump
`version` in its source manifest before rebuilding. BillCraft uses that version to detect updates.
The build rejects package changes that reuse the version of the checked-in artifact.

Sources are the [GISA public interface](https://www.bmwet.gv.at/en/Topics/Enterprise/GISA-Austrian-Business-Licence-Information-System/GISA-interface.html)
and the [BMJ HVD dataset and reuse terms](https://justizonline.gv.at/jop/web/iwg/terms).
