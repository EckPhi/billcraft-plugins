# Energie AG Implementation Plan

**Goal:** Add a validated, locally installed Energie AG invoice collector.
**Architecture:** Capture the portal's unfiltered invoice response, validate its
metadata and retrieve original PDFs with the current browser session.
**Tech stack:** BillCraft JSON steps, JavaScript, Node test runner.
**Spec:** ../specs/2026-12-12-energie-ag-design.md (approved by user).

## Constraints and review focus

No private records or credentials in source. Preserve existing uncommitted Drei
changes. No commit, push or collection/export run requested. Reject malformed
envelopes, impossible dates, missing or non-finite amounts and unsafe identifiers;
accept zero and explicit empty lists. Keep identical invoice numbers from
different accounts distinct. Exclude SPOT attachments. Check PDF magic bytes.

## Task 1: Definition and regression tests

- [x] Write `tests/energie-ag.test.cjs` executing embedded list/capture/PDF scripts
  against synthetic responses; test all review-focus cases.
- [x] Run the focused test and observe missing-definition failure.
- [x] Create `plugins/energie-ag.json`, version 0.1.0, with cookie dismissal,
  interactive/saved-credential sign-in, exact unfiltered-response selection,
  validated extraction and original PDF downloads.
- [x] Run focused tests and `npm test`; validate using BillCraft MCP.
- [x] Update README and provider research with observed evidence and limits.
- [x] Check current run status, install the same definition with plugin_save,
  and compare installed/source definitions. Report that a UI-created integration
  is needed for hosted sign-in and collection verification.

Execution is inline in the existing authorized checkout. No unrelated files are
changed and no repository operations are performed.

## Verification result

63 tests passed; BillCraft MCP validation passed. Installed local plugin
`energie-ag` v0.1.0 matches source. No Energie AG integration exists yet, so no
hosted authentication or collection run was started. One portal PDF was inspected
independently and its signature verified. Existing Drei changes were preserved.
