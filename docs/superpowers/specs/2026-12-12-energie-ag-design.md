# Energie AG plugin

Collect original invoice PDFs from the signed-in Energie AG E-Portal, across the
contract accounts returned by its invoice service. Use invoice date, invoice
number and gross EUR total; identify each document by business partner, contract
account and invoice number. Negative totals are credit notes. Do not collect
SPOT detail attachments or change contracts, payments or account settings.

## Approaches

- Recommended: capture the portal's unfiltered `POST /service/invoice` response
  (`{invoices: [...]}`), validate its records, and download originals from
  `/service/invoice/{businessPartnerNumber}/{contractAccountNumber}/{invoiceNumber}?invoiceType=INVOICE`.
  The public client paginates this complete list locally, five rows at a time.
  This avoids depending on rendered pages and translated controls.
- Alternative: parse each rendered table page and click Download. This requires
  pagination and special handling when one invoice has several attachment types.

Use the recommended service flow, following existing BillCraft plugins. Keep
authentication inside the browser, reject optional cookies, support saved email
and password plus interactive sign-in, and stop on malformed responses or
metadata. No credentials, account identifiers or real invoice records enter the
repository. Save a versioned JSON definition and synthetic regression tests,
update provider evidence and README, validate with BillCraft and install locally.
Full BillCraft testing requires a new integration created in the UI.

## Evidence and limits

On 2026-12-12 the signed-in invoice table showed several contract accounts and
three pages. One Download action returned an original file with a `%PDF-`
signature. Public bundle `app-base-DxlsTwVx.js` establishes the list envelope,
metadata fields, unfiltered request body and original PDF endpoint. Private API
response and BillCraft collection remain to be verified. No automatic exports
are part of development verification.
