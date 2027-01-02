# BillCraft plugins

Website invoice collectors for [BillCraft](https://github.com/EckPhi/billcraft).
Definitions live directly in `plugins/` and use the Invoice Radar JSON format,
with documented BillCraft extensions.

[Supplier evidence providers](SUPPLIER-PROVIDERS.md) and [exporters](#exporters)
are distributed as versioned ZIP assets on GitHub Releases.
Each package contains a JSON manifest and the compiled Wasm module.

## Current status

These are experimental definitions based on portal evidence. Netcup and Drei have been
checked against signed-in invoice histories and sample original PDFs. No
definition has yet completed a full authenticated collection through BillCraft.
Synthetic fixture tests establish extraction behavior, not end-to-end portal compatibility.

| Provider | Definition | Collection scope | Status |
| --- | --- | --- | --- |
| Energie AG | [energie-ag.json](plugins/energie-ag.json) | Original invoices across contract accounts in the signed-in E-Portal | 14-row history and sample original PDF inspected; full BillCraft run pending |
| go green energy | [gogreenenergy.json](plugins/gogreenenergy.json) | All linked energy accounts, including invoice revisions | Initial implementation; sign-in/download validation pending |
| oekostrom AG | [oekostrom.json](plugins/oekostrom.json) | Accounts in the signed-in portal session; invoices and credit notes with archived PDFs | Initial implementation; sign-in/download validation pending |
| Lidl Connect Austria | [lidl-connect-at.json](plugins/lidl-connect-at.json) | All linked accounts' top-up invoices and endpoints' voucher receipts | Initial implementation; sign-in/download validation pending |
| netcup | [netcup.json](plugins/netcup.json) | CCP invoices across the collection date range and all pages | Live parser checked on 32 invoices; sample original PDF verified; full BillCraft run pending |
| Hornbach Austria | Deferred | Original invoice PDFs only | Skipped at user request; inspected orders/E-Bons expose no original PDF downloads |
| Bauhaus Austria | Deferred | Original invoice PDFs only | Skipped at user request; inspected invoice-copy action sends an email request |
| Drei Austria | [drei-at.json](plugins/drei-at.json) | Signed-in billing account, all available years and pages | Invoice metadata, 14-page history and sample original PDF inspected; full BillCraft run pending |

## Install locally

In BillCraft, open **Settings → Plugins → Manage sources** (or **Add source** in
the desktop app). Add a **Local folder** source pointing to this checkout's
`plugins` directory, for example:

```text
/Users/eckphi/Projects-local/billcraft-plugins/plugins
```

Install a definition from that source and add its integration. For Docker, mount
the directory into the server and use its container path. After this repository
is published, it can also be added as a Git source using
`https://github.com/EckPhi/billcraft-plugins.git`; unpushed local files will not
appear in that source.

## Sign-in and collection

- **Energie AG:** save the E-Portal email address and password, or sign in
  interactively, including any second factor or social sign-in. Optional Piwik
  cookies are rejected. The plugin recognizes both the dashboard and invoice
  landing page after login, then captures the portal's unfiltered invoice list.
  This includes the full history across contract accounts returned for the
  selected business partner, beyond the five-row UI pages. Only original
  `INVOICE` PDFs are collected; `SPOT` detail attachments are excluded. Invoice
  dates and gross EUR amounts come from that list. Bearer/CSRF headers remain in
  the browser session. Missing metadata, invalid dates, conflicting duplicates,
  expired sessions and non-PDF responses stop collection. Full authentication
  and collection through BillCraft still require a configured integration.

- **netcup:** enter the CCP email/customer number and password, then complete 2FA
  in the browser. The plugin waits for the signed-in account marker before
  collecting. It uses the German portal layout and the portal's own CSRF-aware
  invoice loader. The collection range comes from BillCraft's start date through
  the current date; it overrides Netcup's one-year search default. All pages are
  followed, including paid invoices. Separately shown reminder fees are excluded
  from the original invoice total. More than 100 pages stops with an explicit
  error. A saved session may expire and require another interactive sign-in.

- **Drei Austria:** optional cookies are rejected automatically. Saved phone number
  and password are filled automatically. The plugin
  starts FriendlyCaptcha and waits for verification before submitting. Complete any
  additional CAPTCHA interaction manually. Save the separate **Kundenkennwort** in
  the integration’s Configuration tab to unlock invoice access automatically, or
  leave it empty to enter it manually. Collection uses the signed-in billing account only;
  add separate integrations for other accounts. It searches from the collection
  start month (clamped to the portal's earliest available year) through today,
  follows all pages, and filters by actual invoice date. It collects only
  **Rechnung als PDF**, excluding EVN/call details and CSV/ZIP downloads.
  Hardware invoices without a displayed gross total stop collection for review.
  More than 100 pages stops explicitly; narrow the collection range.

- **go green energy:** the plugin rejects optional cookies, waits for the
  Usercentrics window to close, and fills the saved credentials. It starts
  FriendlyCaptcha if needed and waits for it to finish before clicking
  **Anmelden**. Background autofill is disabled because it submits before the
  CAPTCHA is solved, which the portal ignores. Complete any second factor
  manually; without saved credentials, complete the whole sign-in manually. It uses the installed browser's native user agent for sign-in
  compatibility. The plugin uses the portal's observed authenticated requests to enumerate accounts
  and retrieve original PDF data. Tokens remain in the browser page and are not
  stored in the definition. It needs the current portal's `get-accounts` and
  `get-invoices` responses; missing responses produce an error.
- **oekostrom:** sign in at `mein.oekostrom.at`. The plugin dismisses the cookie
  banner, fills the saved credentials, and waits for **Anmelden** to become
  clickable before submitting the login form. Background autofill is disabled
  to avoid selecting a newsletter submit button while login validation is pending.
  Without saved credentials, complete sign-in manually. The definition reads account IDs
  from the portal's `sharedData` session storage and uses its session cookie with
  the same-origin proxy. `waitForCondition` in the sign-in flow is a BillCraft
  extension. Installments without an archived PDF are skipped.
- **Lidl Connect:** choose **PUK** (the default) or **Password** in the integration's
  **Sign-in method** setting. For PUK, save your phone number as the username and
  your PUK as the password; for password sign-in, save your email/phone number and
  account password. The plugin rejects optional cookies and waits for the banner
  to close before entering and submitting saved credentials. Background autofill
  is disabled so it cannot race cookie handling or submit the wrong sign-in form.
  Without saved credentials, complete sign-in manually in the browser. The portal's
  one-time-code option remains available there. Collection waits for the signed-in
  account marker. Collection reads linked accounts and original invoice/voucher download links;
  it does not collect itemised calls, purchase credit or change account settings.

All definitions stop on unrecognized responses or missing required metadata. A
recognized empty list is accepted. Finish authenticated validation before relying
on scheduled collection.

## Exporters

Install Paperless-ngx, sevdesk, and Lexware Office individually from **Settings → Plugins**. Other exporters are part of BillCraft itself. Use **Settings → Export** to configure
destinations for your organization. Existing Paperless-ngx, sevdesk, and Lexware Office
destinations keep their saved settings while waiting for the matching exporter to be installed.

If a vendor's name comes from a company register, BillCraft 2.14.0 and later tell the exporter the source. Lexware
Office gets it as the remark of the voucher, and sevdesk as the comment of the voucher's position. Paperless-ngx does
not show the source, because an upload has no text field for it except custom fields that you create yourself.

Paperless-ngx and sevdesk get the tags that the invoice has in BillCraft, with BillCraft 2.15.0 and later. An export
never fails because of tags. If some are left out, the export in the invoice details says which and why.

- **Paperless-ngx:** tags with the same name are reused, and missing ones are added. The user of the API token needs
  the permissions to view and to add tags. Without the first one, invoices arrive without tags. Without the second one,
  they only get tags that Paperless already has. The connection test tells you if the user may not view tags. New tags
  belong to that user, and Paperless does not assign them to other documents by itself.
- **sevdesk:** the voucher gets the tags after it is saved. BillCraft only sends their names and does not look up
  existing tags in sevdesk first.
- **Lexware Office** has no tags for vouchers in its API.
- An export sends 32 tags at most.
- These versions of the exporters use additional addresses of the service. After the update, open each Paperless-ngx and
  sevdesk destination under **Settings → Export** and save it. Exports to it fail until then; send those again afterwards.

## Text recognition

Mistral OCR, Azure Document Intelligence, Google Document AI and Docling read payment slips and invoices
for BillCraft's payment review. They need BillCraft 2.12.0 or later. Earlier
versions contained these providers themselves. Install the one that you use from **Settings → Plugins**. BillCraft adds the PDF and the key to the requests, so the plugins see neither.
See BillCraft's [setup guide](https://github.com/EckPhi/billcraft/blob/main/docs/setup.md#payment-slip-recognition-providers)
for the accounts, costs and limits.

## ERP adapters

The ERPNext and Odoo Community adapters create draft supplier invoices from BillCraft and attach the
original PDF. An invoice can be divided among several cost centers or analytic accounts. They never post an invoice or pay it. Optionally, the ERP sends uploaded supplier invoices to
BillCraft's inbox, refuses new ones that did not come from BillCraft, and tells BillCraft what changed. A BillCraft page
in the ERP has the uploads, what is open in BillCraft, the bank bookings to match with supplier invoices, the credit notes
to assign to them, and the invoices that both sides already have, to link them. Each one consists of two parts:

- the package that you install in BillCraft 2.18.0 or later, from `src/erpnext` or `src/odoo-community`
- a module for the ERP, which accepts nothing but drafts from the service account. See the instructions
  for [ERPNext 15 and 16](server/erpnext/README.md) and [Odoo Community 20.0](server/odoo-community/README.md).

Both ERP modules follow the same [server protocol](docs/erp-server-protocol.md), so BillCraft's contract
tests run unchanged against both adapters, and `scripts/test-erp-server.py` runs unchanged against both
modules. The adapters also read bank transactions and confirmed payments, so BillCraft can show whether an
invoice was paid.

To run the contract tests on the built packages, pass a BillCraft source checkout:

```bash
python3 scripts/test-financial-adapters.py /path/to/billcraft dist/plugins-v2
```

## Wasm plugins

Every exporter, supplier provider, OCR provider and ERP adapter has its own folder in `src/`, named after its plugin ID. The
`kind` in the manifest distinguishes them. The JSON collectors stay in `plugins/`.

```text
src/<plugin-id>/
  manifest.json
  Cargo.toml
  Cargo.lock
  src/lib.rs
shared/billcraft-guest/
shared/billcraft-financial-guest/
shared/billcraft-ocr-guest/
```

`shared/billcraft-guest` contains the host calls and memory handling for exporters and supplier
providers, `shared/billcraft-financial-guest` those for ERP adapters, and `shared/billcraft-ocr-guest`
the contract for OCR providers. They are compiled into the
plugins and are not published themselves.

Pull request CI runs the collector, Python, and Rust tests, builds the Wasm packages and the
index for review, and [tests the packages in BillCraft](#test-the-packages-in-billcraft). After a
merge to `main`, CI publishes the versioned packages and a signed index if all checks pass.
See the [catalog and release contract](CATALOG.md).

### Add a plugin

The build finds plugins by their folders. Only the package tests need a new scenario.

1. Create `src/<plugin-id>/manifest.json`. Its `id` must match the folder name. Set `version`,
   `minBillCraftVersion`, `kind`, and the other fields described in BillCraft's
   [exporter contract](https://github.com/EckPhi/billcraft/blob/main/PLUGINS.md#exporter-packages),
   [supplier contract](https://github.com/EckPhi/billcraft/blob/main/PLUGINS.md#supplier-lookup-packages)
   or [OCR contract](https://github.com/EckPhi/billcraft/blob/main/PLUGINS.md#ocr-providers).
   Leave out the `wasm` object, which the build adds.
2. Add a `Cargo.toml` with one `cdylib` target. The build sets the release profile.

   ```toml
   [package]
   name = "example"
   version = "0.1.0"
   edition = "2021"
   publish = false

   [lib]
   crate-type = ["cdylib"]

   [dependencies]
   billcraft-guest = { path = "../../shared/billcraft-guest" }
   serde_json = "1"
   ```

3. Write `src/lib.rs` with one of these entry points and unit tests for your code:

   ```rust
   // Exporter: functions that test the connection and deliver the documents.
   billcraft_guest::exporter!(test_connection, deliver);

   // Supplier provider: a function that maps the lookup input to evidence.
   billcraft_guest::supplier!(include_str!("../manifest.json"), lookup);

   // ERP adapter: the endpoints are in the manifest, and the ERP follows docs/erp-server-protocol.md.
   // It depends on `billcraft-financial-guest` instead of `billcraft-guest`.
   billcraft_financial_guest::financial!();

   // OCR provider: functions that prepare the request and read the answer.
   // It depends on `billcraft-ocr-guest` instead of `billcraft-guest`.
   billcraft_ocr_guest::ocr!(prepare, read);
   ```

4. Run `cargo generate-lockfile` in the folder and commit `Cargo.lock`.
5. Add a scenario for the plugin ID to `SCENARIOS` in `scripts/test-wasm-packages.py`. CI does not
   publish packages without one.
6. Run the tests and the build:

   ```bash
   python3 scripts/build-wasm-packages.py --test
   python3 scripts/build-wasm-packages.py
   ```

The build stops if a file or a required manifest field is missing, or if the folder name does not
match the manifest ID.

### Change a plugin

Raise `version` in the manifest whenever the package changes. CI rejects a changed package that
reuses a published version. A change in `shared/` can affect every plugin, so raise the version
of each one that CI reports.

When you change a text that BillCraft shows, change it in `translations` of the manifest too. The
English text is the key, and `tests/test_translations.py` names what is missing. BillCraft's
[PLUGINS.md](https://github.com/EckPhi/billcraft/blob/main/PLUGINS.md#translations) explains the
format. This also applies to the messages in `src/lib.rs`.

### Test the packages in BillCraft

CI installs the built ZIP files in a disposable BillCraft server and runs them against local test
services with made-up credentials. It uses each package's `minBillCraftVersion` and BillCraft's
`main` branch. A failure with either one blocks publication. Until the minimum version is tagged,
`main` stands in for it, but only while `main` still has that version.

To run the same checks locally, build BillCraft 2.8.0 or later with the `package-test` feature,
which sends requests to the test services instead of the addresses in the manifests:

```bash
(cd /path/to/billcraft && cargo build --release --no-default-features --features package-test)
python3 scripts/build-wasm-packages.py
python3 scripts/test-wasm-packages.py /path/to/billcraft/target/release/billcraft dist/plugins-v2
```

The script refuses other builds, because they would contact the live services. Requests to the test
services use HTTP, so TLS and BillCraft's check for public supplier addresses are not covered.

### Reproduce the packages

Install Rust 1.93.0 with `wasm32-unknown-unknown` and run `python3 scripts/build-wasm-packages.py`.
The output is under `dist/plugins-v2/`. The modules do not depend on the location of the checkout,
but the compiler orders code differently on macOS and Linux, so compare digests with a Linux
x86-64 build.
