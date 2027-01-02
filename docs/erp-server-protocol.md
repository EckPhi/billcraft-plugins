# ERP server protocol 1

BillCraft's [financial contract](https://github.com/EckPhi/billcraft/blob/main/docs/financial-integrations.md)
needs endpoints that only create drafts, apply each key once and stay within one company. No ERP
offers these itself, so each one needs a small server module from [`server/`](../server). All modules
speak this protocol. The Wasm adapters share one translation of it to the contract, in
[`billcraft-financial-guest`](../shared/billcraft-financial-guest/src/lib.rs), and differ only in their manifests.

## Rules for every endpoint

- The service account signs in with the `Authorization` header. The module applies the ERP's own access
  rules of that account and never raises its rights. The account needs no right to post or pay.
- Every request names the `company`, by the ERP's own ID. Reject a company that is unknown or that
  the account cannot use with 403. Only `list_companies` names none. Never return or change a record of another company. Treat such a
  record like one that does not exist.
- An invoice of this company that the account may not read is a 403, for lookups by ID as well as for
  matches. BillCraft takes null, or a missing match, as proof that there is no such invoice.
- Replies are JSON objects without an envelope. Dates are `YYYY-MM-DD`. Amounts are
  `{"amount": "120.10", "currency": "EUR", "scale": 2}` with an exact decimal string. Never convert
  them to floating point. `scale` in a request is the number of digits that BillCraft has, which can be
  less than the currency has, such as `119.5` with scale 1. Replies use the digits of the currency.
- IDs are strings that stay the same when a person renames the record.
- Failures use the HTTP status: 400 for an invalid request, 401 or 403 for a rejected account, 409 for a
  conflict, 429 for a limit and 5xx otherwise. BillCraft takes a 4xx as proof that nothing was stored, so
  use 5xx for an error after the commit. Any other failure leaves nothing behind. Do not send 404 for a
  record that does not exist, because it means that the module is missing. The body can hold a short
  `error` for the ERP's administrator, without credentials or record contents. BillCraft does not show it.
- Add `"code": "company"` next to `error` in the 403 for a company that is unknown or that the account cannot
  use, so that BillCraft can tell it from a missing right. Send no other codes.
- If credentials expire in the ERP, `credential_expires_at` in the reply to `health` is the time (UTC, RFC 3339) when
  the one in this request does. Leave it out, or send null, if it never does. BillCraft then warns three weeks before.
- Never post an invoice, register a payment or change bank data.

## Endpoints

The manifests assign a path to each operation.

| Operation | Method | Request | Reply |
| --- | --- | --- | --- |
| `health` | GET | query `company` | `state` (`ready`, `degraded`, `unavailable`), `provider_version`, `observed_at` (UTC, RFC 3339), optional `credential_expires_at` |
| `list_companies` | GET | nothing | `{"companies": [{"id", "name"}]}`, up to 500 that the account can use |
| `upsert_invoice` | POST | `Idempotency-Key` header and a [draft](#drafts) | `{"invoice": {"id", "revision"}}` |
| `upsert_credit_note` | POST | `Idempotency-Key` header and a [credit note](#credit-notes) | `{"invoice": {"id", "revision"}}` |
| `upsert_divided_invoice` | POST | `Idempotency-Key` header and a [divided invoice](#divided-invoices) | `{"invoice": {"id", "revision"}}` |
| `lookup_invoice_write` | GET | `Idempotency-Key` header, query `company`, `document` | `{"invoice": {"id", "revision"}}` or `{"invoice": null}` |
| `attach_original` | POST | `Idempotency-Key` and `Content-Digest` headers, query `company`, `document`, `invoice`, `file_name`, and the PDF as the body | `{"attachment": {"id", "sha256"}}` |
| `read_invoice` | GET | query `company`, `id` | `{"invoice": <snapshot>}` or `{"invoice": null}` |
| `find_invoices` | GET | query `company`, `document`, `invoice_number`, optional `vendor`, `credit_notes` | `{"matches": [{"basis", "invoice": <snapshot>}]}` |
| `search_records` | GET | query `company`, `kind` (`vendor`, `tag_target`), `text`, optional `cursor` | `{"items": [<record>], "next_cursor"}` |
| `resolve_vendor`, `resolve_tags` | POST | `{"company", "kind", "ids"}` | `{"records": [<record>]}`, without IDs that do not exist |

A record is `{"id", "label", "detail", "url"}`. `detail` tells records with the same label apart and can
be null. `url` is null or an HTTPS link on the ERP's own address.

### Drafts

```json
{
  "company": "1", "document": "billcraft-document-id", "document_sha256": "<64 hex digits>",
  "expected": null, "vendor": "17", "tags": ["3"],
  "invoice_number": "R-2026/1", "invoice_date": "2026-12-01", "posting_date": null,
  "due_date": "2026-12-15", "service_period": {"from": "2026-11-01", "through": "2026-11-30"},
  "total": {"amount": "120.10", "currency": "EUR", "scale": 2},
  "subtotal": {"amount": "100.08", "currency": "EUR", "scale": 2},
  "taxes": [{"rate": "20", "taxable": {"amount": "100.08", "currency": "EUR", "scale": 2},
             "amount": {"amount": "20.02", "currency": "EUR", "scale": 2}}],
  "payment": {"payee": "Example & Co", "iban": null, "bic": null, "reference": "R-2026/1", "remittance": null}
}
```

- Every key is present. `expected`, `posting_date`, `due_date`, `service_period`, `subtotal` and `payment`
  can be null, and so can each value of a tax line and of `payment`.
- Store the document ID on the invoice. Without `expected`, create an invoice. If the company already has
  one for this document, reply 409.
- With `expected`, update that invoice only if it is still a draft, belongs to this document and has
  this revision. Compare and update under one lock. Otherwise reply 409.
- The total of the draft must equal `total`. If the ERP would store another total, reply 400 and keep
  nothing. Keep reviewed values that the ERP has no field for in a field of the module, or
  leave them out of the snapshot. Never replace them with a guess. Once the invoice is posted or a
  person has changed its vendor, total or taxes, the snapshot has only the values that the ERP holds.
- Keep what a person has entered in the ERP, such as accounts, split lines or installments, while the
  values it depends on stay the same. If the update would destroy it, reply 409.
- The draft names no account. Both modules let people choose one for invoices and one for credit notes on the supplier in the ERP,
  and otherwise use the ERP's default. Refuse a draft whose chosen account cannot be used.
- Payment details are evidence. Do not create a bank account or a payment from them.

### Credit notes

A supplier credit note has its own operation, so an adapter without it keeps working with invoices. The request is
a draft with one more key, `credited_invoice`. It is the number of the credited invoice as the document prints it, or
null. All rules for drafts, keys and originals apply, and also:

- `total` is the credited amount and never negative. `subtotal` and `taxes` have the same sign. Convert them if
  the ERP stores credit notes with negative amounts, and convert them back in every reply.
- Create the ERP's own kind of credit note, as a draft. An update of an invoice through this operation, or of a credit
  note through `upsert_invoice`, is a 409. So is a second record for the same document, whatever its kind.
- Link the credited invoice in the ERP only if exactly one posted invoice of the vendor has this number, and only if
  posting the credit note does not also assign it to that invoice. Otherwise keep the number, and show it
  to the accountant. Never assign a credit note to an invoice.
- `lookup_invoice_write` and `attach_original` serve both kinds.

### Divided invoices

An invoice or credit note that is divided among several records, such as the cost centers of two houses, has its own
operation, so a module without it refuses the request and nothing lands on a wrong record. The request is a draft with
three more keys:

```json
{
  "kind": "invoice", "credited_invoice": null,
  "shares": [
    {"tag": "3", "percent": "60", "total": {"amount": "72.06", "currency": "EUR", "scale": 2},
     "taxes": [{"amount": "12.01", "currency": "EUR", "scale": 2}]},
    {"tag": "4", "percent": "40", "total": {"amount": "48.04", "currency": "EUR", "scale": 2},
     "taxes": [{"amount": "8.01", "currency": "EUR", "scale": 2}]}
  ]
}
```

- `kind` is `invoice` or `credit_note`. All rules for drafts, credit notes and keys apply.
- `tags` has only the records that hold for the whole invoice. Refuse them with 400 if the ERP cannot store them next to
  the shares.
- `taxes` of a share has an entry for each line of `taxes` of the draft, or null if that line has no amount. The net amount
  of a share is its `total` without them. The shares add up exactly to the draft, and the percentages to 100. Otherwise
  reply 400.
- Book the amounts as they are, and do not calculate them from the percentages again. Percentages have at most two
  decimal places, so they can give other cents.
- Two shares can have the same record. Add them up.
- The same draft can be divided, changed and made undivided again by an update, with `upsert_invoice` or
  `upsert_credit_note` for the last one. Keep what a person has chosen on the lines, such as an account, or reply 409.

### Keys

- Save the key with the company, the operation, a digest of the request and the reply, in the same
  transaction as the change. A unique constraint must stop two simultaneous requests.
- The same key and request return the first reply, even if the invoice has changed since or no
  longer exists. The same key with another request is a 409.
- `lookup_invoice_write` returns the first reply of a draft key with this document, and null for an unknown key.

### Originals

- Check the `Content-Digest` header (`sha-256=:<base64>:`) against the body. Reply 400 if it differs or if
  the file is larger than 25 MiB. The ERP can also refuse a file by its own upload rules with 400, for
  example a PDF that it cannot read.
- The invoice must be a draft for `document`. Otherwise reply 409.
- Store the file as a private attachment, and never replace another file. The same file on the same
  invoice is stored once, even under another key.

### Snapshots

A snapshot has `id`, `revision`, `state` (`draft`, `posted`, `cancelled`), `document`, `url`, `vendor`, `tags`
(record IDs), `invoice_number`, `invoice_date`, `posting_date`, `due_date`, `service_period`, `total`,
`subtotal`, `taxes`, `payment`, `attachments` (`[{"id", "sha256"}]`), `kind` (`invoice` or `credit_note`) and
`credited_invoice`. Send null for a value that the ERP does
not have, and an empty list for lists. A tax rate is never negative: for a withholding tax, send null and the signed
amount. A service period never ends before it starts. BillCraft refuses the whole reply for one invalid invoice.

Only a record that was last written with shares also has `shares`, a list of `{"tag", "total"}` sorted by `tag`, with what the
ERP now has on each record including taxes. `tags` names these records too. Without an edit, they are the reviewed
amounts, also after posting. Leave `shares` out for all others, because BillCraft before 2.18.0 refuses it.

The amounts of a credit note are positive, also if a person has created it in the ERP. Its `credited_invoice` is the
number of the invoice that the ERP links, or else the reviewed number. It is null for an invoice. BillCraft takes a record
without a `kind` for an invoice.

`revision` changes whenever one of these values except `url` and `attachments` changes. It stays the same
for anything else, such as a comment or an upload. A digest of the values meets both.

### Finding and searching

- `find_invoices` returns invoices of every state whose stored document ID is `document`, with the basis
  `document`, and those with the same number, with the basis `invoice_number`. Ignore case and surrounding spaces in the
  number. With `vendor`, the second kind must be from that vendor. List each invoice once, `document` matches first,
  and at most 50. Include credit notes only if `credit_notes` is `1`. Adapters from before credit notes do not send
  it, and would take them for invoices.
- `search_records` returns up to 25 records whose label or tax number contains `text`.
  Return the best matches first: equal values, then those that start with the text. BillCraft reads only
  four pages, so this order must hold across the first 100 records. A rename between two pages must not
  hide or repeat a record. Empty text lists all of them. `next_cursor` is an opaque string of at most
  2048 characters, or null on the last page.

### Bank evidence

Bank-capable connector releases grant three dedicated GET endpoints. All take
`company`, `account`, `from`, and `through`. The two record endpoints also
take an optional opaque `cursor`. Dates are ISO calendar dates and the window is
inclusive. An account ID comes from `search` with `kind=bank_account`. Validate
company and account access for each call. Continue while `next_cursor` is set, even
if a batch contains no matching allocations.

- `booked_transactions` returns `{items, next_cursor}`. A row has `id`,
  `revision`, `booking_date`, exact signed `amount`, `status`, and
  `provenance` with `provider_status` and UTC `observed_at`. Optional fields
  are `value_date`, `reverses` (a booking ID), `counterparty`,
  `counterparty_iban`, `description`, and an HTTPS `url`.
- `confirmed_allocations` returns `{items, next_cursor}`. A row has the same
  identity, date, status, and provenance fields, plain `invoice` and
  `transaction` IDs, `bank_amount`, and `invoice_amount` when known. It may
  name another allocation in `reverses`. Both amounts follow the booking sign.
  The refund of a credit note has `kind: "credit_note"` and positive amounts.
  A row without a `kind` belongs to an invoice. Include credit notes, also
  removed ones, only if `credit_notes` is `1`. Adapters from before refunds do
  not send it, and would take them for payments of an invoice.
  Consolidate explicit links for the same booking and invoice into one stable
  ID. Report removals with the original ID, the original booking date, a newer
  observation and revision, and `status: "retracted"`.
- `coverage` returns `{state, intervals, source, last_successful_at}`. Return
  `unknown` with empty intervals if the source cannot prove coverage. An empty
  page and an unavailable source are different results. A connector may return
  `{"status":"unsupported"}` for an unavailable capability.

Booking dates come from bank-origin transactions. Omit value dates the ERP
does not store. Drafts and pending entries are excluded. There are no matching,
posting, or payment operations in these endpoints. Internal removal records are
written in the transaction of the ERP's own reconciliation operation.

A posted invoice snapshot may also carry `settlement: {open, credited}` as
exact amounts in invoice currency. Count only evidenced non-payment settlement
in `credited`, such as an assigned credit note. Exclude settlement from the invoice content revision.

A posted snapshot may also carry `assignments`: what the ERP has assigned between this record and records of the other
kind. A credit note lists its invoices, an invoice its credit notes. Each row has the `id` and `invoice_number` of the
other record, the positive `amount` in the currency of this record, and the `url` of the other record. List each record
once, and send an empty list if there are none. Leave the field out if the ERP cannot tell. Include only recorded shares:
a reference to an invoice is no assignment, and a payment for several records does not say which invoice a credit note
reduces. Leave out records of other companies and those that the account may not read. Exclude assignments from the
content revision, and report a change of both records when one is made or undone.

For a posted credit note, `open` is what the supplier still has to pay back or somebody still has to assign, and
`credited` is what is assigned to invoices. Both are positive. Include it only in `read_invoice` with
`credit_notes=1`, and only together with refunds in `confirmed_allocations`: otherwise a refunded credit note looks
unexplained. Leave it out if the ERP cannot explain the amounts.

## Vendors

| Operation | Method | Request | Reply |
| --- | --- | --- | --- |
| `read_vendors` | POST | `{"company", "ids"}` with up to 50 IDs | `{"vendors": [{"requested": <ID>, "vendor": <snapshot or null>}]}` |
| `list_vendors` | GET | query `company`, `cursor` | `{"items": [<snapshot>], "next_cursor"}` |
| `update_vendor` | POST | `{"company", "expected": {"id", "revision"}, "values"}` | `{"vendor": <snapshot>}` |

A snapshot has `id`, `revision`, `active`, `changed_at`, `changed_by`, `url` and `values`: `name`, `vat_id`, `email`, `website`, `iban`,
`bic` and `address` with `street`, `street2`, `postal_code`, `city`, `region` and `country`, the code with two letters. An empty text
means that the ERP has no value. Beside `values`, `other_accounts` has up to 40 other bank accounts of the supplier as a list of `iban`
and `bic`, only those with a valid IBAN. Leave it out if the module only knows the main one.

- Many ERPs keep addresses, contacts and bank accounts as records of their own. Use the one that the supplier has as its primary
  one, always the same without such a choice, and change that record. Only create one if there is none.
- `revision` covers all values, `other_accounts`, `active`, and which address, contact and bank account they come from.
- `vendor` is null only if the supplier does not exist any more, or if the company cannot use it. For a supplier that was
  merged into another one, return the other one. Reply 403 if only the account cannot see it. Return a disabled supplier with
  `active` false.
- `update_vendor` changes the given values and keeps all others. Refuse everything but `name`, `address`, `vat_id`, `email` and
  `website` with 400. A bank account is never changed here. Compare `revision` and update under one lock, and reply 409 if it
  differs or if the supplier is gone.
- Reply 403 without `find_vendors` in the last `accepts`, or if the account may not change suppliers. The account needs that
  right only while the sync is on. The operation also needs the right for the [live connection](#live-connection).
- An empty country or region means that BillCraft does not know it. Keep the ERP's own. Refuse a value that the ERP does not
  accept, or an address that also belongs to somebody else, with 400, 417 or 422.

## Live connection

BillCraft keeps one request to `changes` open for each company. The module answers it as soon as something changed.
BillCraft opens it, so it also works where the ERP cannot reach BillCraft. All four endpoints need the same rights as
creating and reading a draft, and a right that only the service account has. Otherwise, somebody who enters invoices
could take changes away from BillCraft or answer for it.

| Operation | Method | Request | Reply |
| --- | --- | --- | --- |
| `read_changes` | POST | `{"company", "reader", "position", "wait", "accepts"}` | `{"position", "reset", "bank_periods": [{"bank_account", "from", "through"}], "invoices": [<ID>], "requests": [{"id", "kind", "input"}]}` |
| `read_upload` | GET | query `company`, `request` | the PDF as `application/pdf` |
| `answer_requests` | POST | `{"company", "results": [{"request", "outcome", "document", "reason", "data"}]}` | `{}` |
| `send_overview` | POST | `{"company", "reader", "overview"}` | `{}` |

**The list.** Store a change in the transaction that makes it, so a change that is rolled back is never sent. The rules
for [change notifications](#change-notifications) say what a change contains.

- Give a change its position when it is sent, not when it is stored. Otherwise a transaction that commits late can end
  up behind a position that BillCraft has already confirmed, and is lost.
- `position` in the request confirms everything up to it. Only then delete those changes. Send all later ones again,
  because the last reply can have been lost.
- Reply with `reset` and a new position if `position` is null or unknown, and drop the changes stored so far. BillCraft
  then reads everything. Use a new random value in the position for each list, so that a restored database does not
  accept a position from before.
- Store changes from the first request on. Stop after a week without contact or with more than 10,000 changes, and
  answer the next request with `reset`.
- A transaction that began before the first request can still commit a change that is not stored. So answer with `reset`
  once more some minutes after a list began.
- Send at most 500 changes and 100 requests at once. BillCraft accepts 512 KiB.

**Waiting.** Answer after `wait` seconds at the latest, and after no more than 25, with the same position if nothing
changed.

- Keep no transaction, lock or snapshot open in between.
- Limit how many requests wait, for example to a third of the workers or threads, so that people always find a free worker or thread. If all places
  are taken, answer at once. BillCraft then asks again after some seconds.
- `reader` is a random ID of the BillCraft process. A new request of the same reader ends its older one, for example
  after the connection broke. Refuse another reader with 409 until the first one has been silent for a minute.
- While a reader is active, do not also send change notifications. If it stops, send them after all, and keep the
  changes in the list.

**Requests** are what people in the ERP ask BillCraft to do. Send only the kinds in `accepts`, and keep the others.

- `id` is random and never used again, also after the database was restored. BillCraft carries out each ID once.
- Keep a request until it has a result, and send it again after a `reset`.
- `upload` has the `input` `{"file_name", "sha256"}`. BillCraft fetches the file with `read_upload`. Reply 409 if it is no
  longer there, never 404.
- `outcome` is `done`, `known`, `refused`, `not_allowed` or `unsupported`. For `known`, `reason` says where the invoice
  is: `pending`, `accepted`, `ignored` or `deleted`. For `refused`, it is `rejected`, `missing` or `unavailable`. Show the
  result to the person who asked. Ignore results of unknown requests, because BillCraft can repeat them.

**Links between existing invoices** use two more kinds. BillCraft's
[financial contract](https://github.com/EckPhi/billcraft/blob/main/docs/financial-integrations.md) describes both.
`server/erpnext/billcraft_connector/unlinked.py` checks and compares the lists, and both modules contain the same copy.

- `find_unlinked` has the `input` `{"skip", "records"}` and brings BillCraft's accepted invoices without an ERP record, 50 at
  a time, with their possible matches in the `data` of the result. `records` are up to 500 invoices of the ERP without a
  BillCraft document. The answer says in `linked` which of them BillCraft knows all the same.
- `link_invoice` has the `input` `{"document", "version", "record", "revision", "person"}`: the version of BillCraft's invoice
  and the revision of the ERP invoice that the person compared, and the person's name. BillCraft reads the ERP invoice
  again, and links only if both are still the same. Nothing changes in the ERP invoice.
- `refused` says why in `reason`: `invoice_changed`, `record_changed`, `invoice_linked`, `record_linked`, `record_gone`,
  `cancelled`, `other_kind`, `not_accepted`, `transfer_open`, `rejected` or `unavailable`. `known` means that this link
  exists already, for example because the first result was lost.
- Without `find_unlinked` in `accepts`, an administrator of BillCraft does not allow links. Then delete the last list.
- Without `link_invoice` in `accepts`, or after a week without contact, give up the links that still wait. Check the rights
  of the person again before you send one.
- Show the list only to people who can read the supplier invoices of the company. Compare each match with the current
  values of the ERP invoice, and only count the matches that the person cannot read. Linking also needs the right to
  change supplier invoices.

**The vendor sync** uses five more kinds, and the operations in [Vendors](#vendors).
`server/erpnext/billcraft_connector/vendors.py` checks and compares the lists, and both modules contain the same copy.

- While `accepts` contains `find_vendors`, report suppliers whose synced details changed, as `vendors` with their IDs. Leave
  `vendors` out otherwise, because an earlier BillCraft does not know it. After a merge, name both suppliers. Do not report
  what BillCraft itself has written. Reporting must never keep a person from saving a supplier.
- `find_vendors` has the `input` `{"skip_waiting", "skip_billcraft"}` and brings the linked suppliers that need a person, 50
  at a time, the vendors without a supplier, and the IDs of the suppliers that are linked.
- `start_vendors` starts the sync of vendors whose differences a person has seen. `keep_erp_value` takes the value of the ERP.
  `link_vendor` links a vendor with a supplier, and `create_vendor` creates one from a supplier. Send the version or the
  values that the person saw. BillCraft refuses the request if they are no longer right.
- To use BillCraft's value, save it in the ERP with the rights of the person. This is also how a person confirms a bank
  account. Show the old and the new account first, and ask for the right to change bank accounts.
- The list contains the bank details of all vendors. Show it only to people who can change all suppliers.
- Without `find_vendors` in `accepts`, the sync is off. Then delete the last list, and give up the requests that still wait.

**Open work** is what `send_overview` brings after each change, for the BillCraft page in the ERP. BillCraft's
[financial contract](https://github.com/EckPhi/billcraft/blob/main/docs/financial-integrations.md) describes `overview`.
`server/erpnext/billcraft_connector/overview.py` checks it, and both modules contain the same copy.

- Each overview replaces the previous one of the company. It is null while an administrator of BillCraft has not turned
  this on. Then delete the previous one.
- Refuse any reader but the current one with 409. Delete the overview if another BillCraft starts a new list, and after
  a week without contact.
- Keep only the known fields, and accept unknown kinds and sections. Links must start with `http://` or `https://`.
  Refuse another `version` with 400.
- Show it only to people who can read the supplier invoices of the company, and say when it can be out of date.

## Change notifications

Optionally, a module tells BillCraft that something changed, so that BillCraft does not wait for its next scheduled
read. They are not needed with a [live connection](#live-connection). This is the only part of the protocol in which the ERP calls BillCraft, with a credential that has the scope
`notify`. The request is described in BillCraft's
[financial contract](https://github.com/EckPhi/billcraft/blob/main/docs/financial-integrations.md).

- Send only the company, invoice IDs, and bank account IDs with a period of booking dates. These are the IDs of the
  endpoints above. BillCraft reads the data itself, so a notification never contains amounts, states or matches.
- Store a change in the transaction that makes it, and send it only after the commit and in the background. A change that
  is rolled back must not be sent, and an unreachable BillCraft must not block or slow down the ERP.
- Name the old and the new booking date if a booking moves.
- Do not report what BillCraft itself has written.
- Use HTTPS, follow no redirects, and never log the credential.
- Stop after a few failed attempts. BillCraft's scheduled reads continue and find the change.
