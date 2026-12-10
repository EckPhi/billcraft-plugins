# Seven Provider Plugins Implementation Plan

> Execute inline in the current session using executing-plans.

**Goal:** Add seven installable invoice collection definitions.
**Architecture:** Standalone Invoice Radar compatible JSON files in plugins/.
**Tech Stack:** JSON browser steps, JavaScript extraction, Node test runner.
**Spec:** ../specs/2026-12-06-provider-plugins-design.md (approved).

## Global Constraints
- Austrian retailer portals; independent Lidl Connect and Drei definitions.
- Original PDFs, stable identifiers and actual invoice dates.
- No invented authenticated APIs or selectors; document evidence and limitations.
- Preserve application changes; no publication or push.

## Review Focus
- Authentication must not accept public navigation as proof of sign-in.
- Empty lists must be distinguished from unexpected portal layouts.
- Non-invoice downloads must not be collected.
- Pagination and multiple accounts must not silently omit invoices.
- IDs must stay stable across collection runs.

## Tasks
- [ ] Inspect each provider's public HTML/JavaScript and existing public integrations;
      record source URLs and the actual login/list/download contracts.
- [ ] Add failing extraction tests for evidence-backed response/DOM fixtures,
      including empty, unexpected, duplicate and non-invoice records.
- [ ] Implement plugins/netcup.json, hornbach-at.json, bauhaus-at.json,
      gogreenenergy.json, oekostrom.json, lidl-connect-at.json, drei-at.json.
      Use authenticated browser requests or document links established by evidence.
- [ ] Run extraction tests and schema validation; review all seven step lists.
- [ ] Document installation, sign-in requirements and precise verification status.
      Authenticated flows that require private evidence remain explicitly pending.

## Execution ledger
- Approved design; native execution. Existing repositories remain in place so the
  user can review new files alongside the approved design. No commits requested.

- Initial implementations: go green energy, oekostrom and Lidl Connect Austria.
- Evidence: public scripts recorded in docs/provider-research.md. Remaining four
  need private invoice-list/detail pages; no speculative definitions published.
- Verification: 14 synthetic extraction tests pass; three definitions accepted by
  disposable local BillCraft server. Current upstream schema passes with the
  documented BillCraft version and waitForCondition extensions.
- Review: independent reviewer found impossible calendar dates could fall back to
  today's date in BillCraft. Added failing regressions, then calendar checks;
  all 14 tests pass. Public Lidl interceptor also confirmed userId/endpointId
  request context; requests now carry matching context.
- Pending: authenticated collection for all providers, including the first three;
  finish the other four definitions after inspecting real invoice pages.

- 2026-12-10: user completed Netcup sign-in and confirmed 2FA. Saved the
  user-selected invoice menu selector in provider-research.md. Browser control is
  blocked by a helper startup failure, reproduced after resetting the CUA kernel.
  Invoice history remains uninspected; do not infer no invoices from the empty
  outstanding-invoices panel. Checkout relocated to Projects-local/billcraft-plugins.

- 2026-12-10 Netcup implementation complete in plugins/netcup.json. Uses native
  CSRF-aware invoice loading, collection date range, AJAX pagination, positive
  post-2FA auth marker, original PDFs, strict dates and EUR totals. Live reminder
  fee markup found and regression-tested; fees remain outside invoice totals.
- Verification: 25 tests pass; all four definitions accepted by the disposable
  BillCraft importer. Netcup parser checked against 32 real rows, pagination and
  a sample PDF verified. Private data excluded from fixtures. Full authenticated
  BillCraft collection remains unverified. Hornbach, Bauhaus, Drei still pending.

- 2026-12-10: Hornbach deferred at user request after authenticated inspection of
  purchase years and details. User explicitly chose original invoice PDFs only;
  web E-Bon printing is excluded. No Hornbach definition added. Bauhaus and Drei
  remain in scope.

- 2026-12-10: Bauhaus deferred at user request. Authenticated order history and
  older shipped order inspected; Rechnung anfordern submits an email invoice
  request rather than downloading a PDF. No request sent and no plugin added.
  Drei remains in scope.

- 2026-12-10: Drei implemented in plugins/drei-at.json after authenticated invoice
  access, 14-page history and original PDF inspection. Manual login/CAPTCHA and
  Kundenkennwort; signed-in billing account only. Native date controls and AJAX
  pagination, strict invoice metadata, explicit empty/error handling and limits.
  31 tests pass; all five definitions accepted by the disposable BillCraft
  importer. Full authenticated BillCraft collection remains unverified.
  Hornbach and Bauhaus remain deferred at user request. No email requests sent.
