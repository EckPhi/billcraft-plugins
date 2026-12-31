# Provider evidence — 2026-12-06

Only public pages and bundles have been inspected. No private invoice data,
provider credentials, access tokens or account identifiers belong in this repo.
Test records are synthetic examples based on field names in the public clients.

## Implemented definitions awaiting authenticated validation

### Energie AG — 2026-12-12

Official portal: https://e-portal.energieag.at/; current email-based sign-in is
documented at https://www.energieag.at/login-info. The user completed sign-in in
the browser. Optional Piwik consent was rejected on both the login and portal
origins. Login fields observed: `input#username` (email), `input#password`.

The dashboard's **Alle Rechnungen anzeigen** opens
`/app/portal/invoice`. The authenticated invoice screen contains
`article.app-invoices #global-filter` and a PrimeReact table. The inspected
history contained 14 invoices across three pages and several contract accounts;
the last page had four rows. A sample original Download returned a file with a
verified `%PDF-` signature. No private records were copied into the repository.

Public sources:
- https://e-portal.energieag.at/app/assets/index-DZO9qT-1.js
- https://e-portal.energieag.at/app/assets/app-base-DxlsTwVx.js

The invoice page calls `filteredInvoices({})`, which performs an unfiltered
`POST /service/invoice` and uses the response's `invoices` array. The UI formats
`invoiceDate` and `total`, shows `contractAccountNumber` and `invoiceNumber`,
and paginates locally (5, 10, 25 or 50 rows). Each invoice also carries
`businessPartnerNumber`. Original PDFs use
`GET /service/invoice/{businessPartnerNumber}/{contractAccountNumber}/{invoiceNumber}?invoiceType=INVOICE`.
`invoiceTypes` may include `SPOT`, a separate detail-information attachment.
The authenticated Axios interceptor adds a Bearer access token. The definition
captures permitted auth headers from the observed unfiltered request, keeps
them only in page memory, and fetches each PDF in that browser session.

Synthetic tests cover list selection, cross-account identity, gross/zero/negative
amounts, real calendar dates, empty/error responses, duplicates, attachment
exclusion, authentication headers, original PDF bytes and dashboard redirects.
BillCraft's MCP validator accepts the definition. Private API response contents
and a full BillCraft sign-in/collection run remain unverified. Scope is the
currently selected business partner; automatic business-partner switching has
not been inspected. No collection run or exports were triggered.

### go green energy

Source: https://portal.gogreenenergy.at/main-ASJVAAP4.js, linked by the portal's
public entry page at https://portal.gogreenenergy.at/.

- Cookie handling checked against the public portal bundles on 2026-12-11.
  The client loads `https://app.usercentrics.eu/browser-ui/latest/bundle.js`.
  Usercentrics exposes `window.UC_UI.isInitialized()` / `isConsentRequired()`;
  its reject button is `[data-testid="uc-deny-all-button"]` inside the open
  shadow root of `#usercentrics-root`. Poll initialization, click the reject
  control when visible, and wait for consent handling to finish.
- BillCraft defaults to a fixed Chrome 131 user agent. This definition sets
  `userAgentOverride: false` to use the installed browser's actual identity.
  This removes a compatibility mismatch; resolution of the reported Friendly
  Captcha browser warning still requires an authenticated retry.
- Login checked live on 2026-12-31: the form on `login.gogreenenergy.at` uses
  `#emailInput`, `#passwordInput` and `button.cta-button`. The submit button is
  enabled before FriendlyCaptcha finishes, but an early submit is dropped.
  `.frc-captcha-solution` holds a dot-prefixed state (such as `.UNSTARTED`)
  until solved. Version 0.1.4 waits for the solution, then clicks; sign-in from
  a logged-out session completed without interaction.
- Authenticated navigation includes `/rechnungen`.
- Account service posts to `/api/v1/get-accounts` and treats its response as an
  array whose records contain `CustomerNo` and `AccountId`.
- Invoice service posts to `/api/v1/invoices/get-invoices`, passing `Email`,
  `CustomerNo`, `PSAccountID`, `firstLoading: true`, `loadedFromIndex: 0`.
- Public bundle rechecked on 2026-12-12: the tenant interceptor adds
  `Portal-Realm` from `setupService.getTenant().keycloakConfig.realm` to requests.
  Version 0.1.2 preserves this captured header alongside Authorization and XSRF
  for invoice-list and PDF requests. Earlier versions dropped the realm header.
  Live collection on 2026-12-12 with version 0.1.2 completed successfully:
  four invoices found, zero new, with no HTTP 500 or PDF download errors.
- Invoice component groups `groupedInvoices`; it initially shows six groups and
  reveals additional groups from the same in-memory response, rather than issuing
  another invoice-list request. `invoicesSum` is used by this UI.
- Records include `InvoiceID`, `InvoiceDocumentAdoId`, `InvoiceDate`,
  `InvoiceAmount`, and `InvoiceAmountFormatted`.
- Original PDF endpoint: POST `/api/v1/documents/get-document`, body
  `{adoId, customerNo}`, response `FileData` containing base64 PDF bytes.

Pending: validate captured headers, account response shape, list completeness,
date/amount representation, PDF retrieval, and expired-session behavior on a real
account. Check annual invoices, corrections and multiple contracts.

### oekostrom AG

The homepage https://oekostrom.at links to https://mein.oekostrom.at/.
Public bundle:
https://mein.oekostrom.at/wp-content/plugins/oekostrom-kundenportal/assets/build/bundle.js?ver=1796131434

- Portal persists its state as `sessionStorage.sharedData`.
- Session cookie: `oekp_l`; public configuration: `window.proxy_url`, `window.api`.
- Requests use the configured same-origin proxy with query fields `api`,
  `endpoint`, `token`, `get_from_cache`, `save_to_cache`, and a JSON body containing
  `SessionGUID` and `PortalName`.
- `GetInvoices` accepts `CusIDs` and `AccIDs` as comma-separated strings and
  returns an array. Session IDs are read from `user_data._cusIDs`/`_accIDs`.
- The UI displays `PostDate`, `InvoiceNumber`, `InvId`, `AccId`, `InvAmount`.
  `InvSaldo` is the outstanding balance and must not be used as the invoice total.
- Authenticated response checked on 2026-12-11: downloadable rows can have
  `InvId: null` with numeric `AccId` and `AdoId`. Use the account/archive pair
  as the document identity when `InvId` is absent.
- The public client stringifies scalar request values for `ArchiveDownload`
  (`Ase` calls `D3`); send numeric archive IDs as strings. `GetInvoices` is
  explicitly exempt from that normalization.
- `ArchiveDownload` accepts `{AdoId}` and returns `DataBase64`, `Filename`,
  `MimeType`. Rows without `AdoId` have no downloadable archive document.

Pending: confirm private/business landing redirects, session state readiness,
date/amount formats, metadata of installments vs annual invoices, permission
restrictions and PDF downloads on a real account.

### Lidl Connect Austria

Homepage https://www.lidl-connect.at/ links to
https://selfcare.lidl-connect.at/de/customer/login#/puk.
The FAQ confirms top-up invoices in Mein Konto:
https://www.lidl-connect.at/faq-category/mein-konto/

Public assets:
- https://selfcare.lidl-connect.at/build/1.56.0/entrypoints.json
- https://selfcare.lidl-connect.at/build/1.56.0/customer.js
- https://selfcare.lidl-connect.at/build/1.56.0/7572.js
- https://selfcare.lidl-connect.at/build/1.56.0/4518.js

The entrypoint manifest identifies the customer bundle and its dependencies.

- POST `/customer/dashboard/login-check` returns the user with linked `accounts`.
- POST `/customer/invoices/invoice-list`, body `{accountId}`, returns payment
  records with `id`, `postingDate`, `amount`.
- POST `/customer/invoices/consumed-vouchers`, body `{endpointId}`, returns
  voucher records with `id`, `consumedDate`, `balanceAdvice`.
- GET `/customer/invoices/invoice-download?accountId=…&paymentId=…`.
- GET `/customer/invoices/voucher-receipt-download?endpointId=…&voucherId=…`.
- The client uses account `currency`, CSRF meta content and XMLHttpRequest
  headers. Its request interceptor also adds `userId` and the selected
  `endpointId`; this plugin supplies those fields explicitly for each account or
  endpoint being read. Frontend receipt pagination slices the combined payment/voucher list.

Secondary corroboration, not executed or copied:
https://github.com/Kizuren/LidlConnect.py/tree/main/src/lidlconnect

Public login client checked again on 2026-12-11:
- https://selfcare.lidl-connect.at/build/1.56.0/5163.js defines `#/puk`
  (`LoginPuk`) and `#/` (`LoginPassword`). Both use `input#identifier` and
  `input#password`; the PUK/password token is kept as a string.
- The shared button in `customer-login.js` renders `button[type="submit"]`.
- The login page loads OneTrust. Its German banner configuration at
  https://drei.my.onetrust.eu/cdn/cookies/consent/e3360265-0c2c-4771-90e5-40f1e2768807/018e0dcb-0900-7782-9094-e5ea8f47662b/de.json
  enables `BannerShowRejectAllButton` with text `Alle ablehnen`; the banner close
  button is disabled. The plugin uses `#onetrust-reject-all-handler` and waits for
  `OneTrust.IsAlertBoxClosed()` plus hidden banner/overlay before typing. If the
  consent client cannot initialize or dismiss the banner, it does not type secrets.
- `autofill: false` is intentional: BillCraft starts its background filler before
  `startAuth`, so credentials are entered with explicit ordered `type` steps.
  `config.loginMethod` selects the route, defaulting to PUK for existing integrations.

Pending: verify full account response, EUR amount units, both credential sign-in
methods, OTP login and actual PDF responses with a signed-in account. Synthetic
DOM tests exercise sign-in step ordering, saved consent, delayed consent loading,
and blocked dismissal; no authenticated sign-in was performed. Do not confuse
Lidl Connect Austria with Lidl Plus or Lidl Connect Germany.

### netcup — authenticated inspection on 2026-12-10

Public invoice client:
https://www.customercontrolpanel.de/js/rechnungen.js?v=193
Authenticated invoice page: https://www.customercontrolpanel.de/rechnungen.php

- User confirmed and completed two-factor authentication. Password submission or
  reaching `start.php` is not proof of completed authentication. The observed
  signed-in marker is `a[href="/run/logout.php"]`; it is absent on login/2FA pages.
- Public login fields: `ccp_user`, `ccp_password`. Sign-in opens the German portal.
- Search form `#searchForm` has `#search`, `#datefrom`, `#dateto`,
  `#entrysperpage`. The portal defaults to one year and ten entries per page.
- Native `listInvoice(page, orderBy)` obtains CSRF state, posts the serialized
  search form to `rechnungen_ajax.php?action=listInvoice`, then replaces
  `#content2`. The plugin calls this function without copying session tokens.
- `#content2 table` has a `thead` containing five cells: actions, Status,
  Rechnungsnummer, Datum, Betrag. Body cells have the matching order.
- Original PDF links are `pdf.php?id=<numeric resource ID>`; details links are
  `rechnungen_detailed.php?rid=<ID>`. Dates are `DD.MM.YYYY`; gross amounts use
  German decimal formatting and `Euro`.
- Some amount cells append `<span class="red">+ … Euro Mahnkosten</span>`.
  This is a separate reminder fee, not part of the original invoice total.
- Pagination has duplicate top/bottom `ul.pagination` controls. `li.active`
  identifies the page; `a.paging_pages` calls `listInvoice(N)`. Next is `>`;
  the last page omits it. The plugin waits for replacement content and confirms
  the requested page. Page 101 is rejected before the runner's 100-page cap.
- Recognized empty results are `.alert.alert-danger` with the explicit German
  no-invoices-found message. Other error fragments fail collection.

Live verification: changed the date range to 2010 through the current date and
page size to 50, revealing 32 invoice rows. The extraction logic parsed all 32
with unique invoice IDs, valid ISO dates, EUR amounts and same-origin PDF links.
The read-only browser evaluator does not expose `document.baseURI`, so this
check supplied the observed page URL as its base. Pagination was exercised with
10-row pages. One original invoice PDF downloaded successfully and its `%PDF-`
file signature was verified. No private invoice records or session tokens were
added to fixtures or documentation.

Live sign-in verification on 2026-12-11: the second authentication page at
`start.php` uses an input with placeholder `TAN`, which the default OTP selectors
did not recognize. Added an explicit OTP selector in plugin version 0.1.1 and
saved it in the hosted BillCraft instance. Its sign-in test then logged automatic
username/password entry, automatic one-time-code entry, and `Sign-in works`.

Remaining limitation: full document collection through the BillCraft runner and
live credit-note retrieval have not been tested.

Browser access recovered after creating real empty compatibility directories at
this chat's old workspace paths. Both repositories remain in `Projects-local`;
no sandbox protections were disabled.

## Remaining private portal inspection

### Hornbach Austria — deferred at user request

On 2026-12-10, the user chose original invoice PDFs only, excluding printed
web E-Bons. The first signed-in account had no purchases in the available years.
The replacement account showed eight purchases across 2024–2026: in-store
reservations/orders, a cancellation, and E-Bons including a refund. All available
year filters (2017–2026) were checked. No original PDF-download action was exposed
in any inspected order or E-Bon detail page. No invoice emails were requested,
receipts created, purchases changed, or private records saved as fixtures.

The authenticated account uses `/customer/account/purchases/`; the standalone
`/customer-purchases/` route also exists. The listing defaults to 15 months and
has year filters. E-Bon details and purchase summaries must not be substituted
for original invoice PDFs. Some archived detail totals also differ from listing
totals, so those summaries are not safe invoice-metadata substitutes.

Hornbach is deferred at the user's request. No Hornbach definition has been
added to the installable catalog. Resume with a purchase that exposes an original
invoice PDF, then inspect its metadata and download flow.


https://www.hornbach.at/customer-purchases/ serves the public client bundle
https://www.hornbach.at/customer-purchases/resources/main.9068c566d0286790971f.js

The client has `invoiceUrl` and `invoiceUrls` on purchase details, authenticated
API endpoints under `https://api.hornbach.de/customer/organisation-purchases/v1/`
and the older `debitor-purchases` endpoints. `createdAt`/`receiptDate` are purchase
dates; they have not been established as invoice dates. The bundle alone does not
establish the private response envelope and original invoice metadata.

Needed: authenticated purchase/detail responses, invoice date/number/total,
pagination and authentication headers. Do not request invoice emails or create
new invoice requests as part of read-only collection.

### Bauhaus Austria — deferred at user request

On 2026-12-10, authenticated inspection found 28 orders across four pages,
including reservations and an older shipped online order. The shipped order
exposed `data-testid="old-invoices"` with the action **Rechnung anfordern**.
The user confirmed this requests an invoice by email and asked to skip Bauhaus.
No invoice request was triggered, no contact message was sent, and no Bauhaus
plugin was added to the installable catalog.

Public order-page bundle
`https://www.bauhaus.at/_next/static/chunks/1seogp5tsz6a_.js` corroborates that
`OldInvoices` calls the contact-data submission hook with customer details and
an invoice-copy contact type. It is not a direct PDF download. The bundle also
contains a separate newer-invoice flow using `/api/order/invoice`, records with
`issued_at` and `file`, and single/multiple invoice-download controls; that flow
has not been verified with a matching order in this account.

Observed authenticated UI: `/account/orders` shows eight rows per page;
`data-testid="order-history-item"` contains order detail links. Detail pages use
`data-testid="invoice-details"`. Keep email invoice requests out of automatic
collection unless explicitly authorized in a future task. Resume only if the
user asks and an order with a direct original PDF is available.


A real browser can load https://www.bauhaus.at/login. Fields: `input[name=email]`,
`input[name=password]`. Public route constants include `/account/orders`,
`/account/orders/:id`, `/api/customer/orders`, `/api/customer/order`,
`/api/order/invoice`. The orders page redirects to login without authentication.
Public bundle example:
https://www.bauhaus.at/_next/static/chunks/3hqlnwl-06-h2.js

Needed: signed-in order list/details and invoice PDF action, invoice metadata,
pagination and any in-store receipt scope. Do not assume the former Hybris site
or German bauhaus.info has the same current implementation.

### Drei Austria

Official invoice entry: https://www.drei.at/rechnung redirects to
`/de/login/?retUrl=…/selfcare/deeplink.do?dl=EBILL`.
Public login fields include `ssoUsername`; login has a Friendly Captcha widget.
Invoice help:
https://www.drei.at/de/hilfe/rechnung/zustellung-der-rechnung/wie-erhalte-ich-rechnungskopie.html

Authenticated inspection completed 2026-12-10 after the user completed login
and a separate Kundenkennwort challenge. Invoice access is at
`/selfcare/restricted/toEbill.do`; `/restricted/prepareAccountAuth.do` is not a
successful invoice-access marker. `#ebillcontent #loadButton` identifies the
invoice search controls after that challenge. Autofill is disabled so the
ordinary login password is never entered into the Kundenkennwort prompt.

The portal defaults to six months and six invoices per page. Date controls are
`m_from`, `y_from`, `m_to`, `y_to`; years span the current year minus seven through
the current year. `m_invoiceNumber` is cleared for collection. The native
`showInvoiceRange('fp')` loads the first page; `showInvoiceRange('cpN')` loads
subsequent pages while retaining session-local authorization. No token is stored
in the plugin. A MutationObserver waits for replacement of `#invoiceContent`,
checks the active page and times out after 20 seconds. The inspected full history
had 14 pages; last-page buttons have no next sequential `cpN`, although the
always-present next arrow remains enabled. Empty results use the explicit text
`Es sind keine Rechnungen vorhanden.`

Rows are `.accordion-group` elements with `strong` labels `Rechnungsnummer:` and
`Rechnungsdatum:`. Invoice dates differ from the displayed billing period and
are used for document metadata and final day-level date filtering. Gross EUR
totals appear in `.accright`, e.g. synthetic `Gesamtbetrag brutto: 22.65€`.
Only exact `Rechnung als PDF` links to same-origin
`/selfcare/restricted/displayEbill.do?id=…` are collected. EVN/call details,
CSV, EBI and ZIP links are excluded. A sample original invoice PDF was downloaded
and its `%PDF-` signature verified. Private invoice data/tokens are excluded from
fixtures and source. Hardware invoices may lack displayed totals and currently
fail explicitly instead of inventing metadata.

Scope is the signed-in billing account; no cross-account switching was verified.
Date range is limited to the years exposed by the portal. More than 100 pages
fails explicitly. Six synthetic tests cover extraction, empty/error/expired
states, date and download validation, delayed pagination, stale responses,
timeout, overflow and the post-Kundenkennwort authentication marker. All five
definitions import into BillCraft; a full authenticated BillCraft collection
remains unverified.
