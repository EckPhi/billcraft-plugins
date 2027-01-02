# BillCraft for ERPNext

A Frappe app that lets [BillCraft](https://github.com/EckPhi/billcraft) create draft Purchase Invoices
and credit notes in ERPNext. It can also [send all supplier invoices through BillCraft](#route-supplier-invoices-through-billcraft)
and [tell BillCraft what changed](#live-connection).
The [`erpnext`](../../src/erpnext) plugin calls it through the
[ERP server protocol](../../docs/erp-server-protocol.md). It never submits an invoice, registers a
payment or creates a bank account.

Tested with ERPNext 16.64.1 and MariaDB 11.8.10, and with ERPNext 15.129.5 and MariaDB 10.6. It needs MariaDB. PostgreSQL is not
supported.

## Install

The app is a folder of this repository, so `bench get-app` cannot install it. Run this in the bench folder:

```bash
cp -R /path/to/billcraft-plugins/server/erpnext apps/billcraft_connector
./env/bin/pip install -e apps/billcraft_connector
printf '\nbillcraft_connector\n' >> sites/apps.txt
bench --site <site> install-app billcraft_connector
```

Then restart the bench. With Docker, add the app to your image, because containers do not keep it.

- Installing adds the fields **BillCraft ID** (Supplier, Cost Center, Purchase Invoice), and **BillCraft
  Document**, **Service From**, **Service Through** and **Values Reviewed in BillCraft** (Purchase Invoice).
  Existing records get an ID. Suppliers also get the table **Accounts for Drafts from BillCraft**.
- Set a **Default Expense Account** in each company that BillCraft uses. Otherwise the connection test
  reports `degraded`, and new drafts are refused.
- A PDF can have 25 MiB. The limits of the site (`max_file_size`) and the web server must allow that.
- The web server must pass on the `Host` header with its port, and `X-Forwarded-Proto`. BillCraft
  refuses links to another address.

## Service account

Create a role in **Role List**, and give it only these permissions in **Role Permissions Manager**:

| DocType | Permissions |
| --- | --- |
| Company | Read |
| Supplier | Read |
| Cost Center | Read |
| Account | Select |
| Purchase Invoice | Read, Write, Create |
| BillCraft Connection | Read, Write |

Do not add **Submit**. Create a user with only this role, and add a **User Permission** for each company
that BillCraft may use. Without one, the account can use every company. Further User Permissions, for
example for suppliers, also apply. They must not hide invoices of the company: if a lookup finds one that
the account cannot read, it fails with 403, because BillCraft would otherwise take it for missing.

Generate the API key in the user's settings, and enter it in BillCraft as `key:secret`. In BillCraft, **Load
companies** lists the companies that the account can use (BillCraft 2.15.0 and version 0.10.0 of the plugin). You can also type the exact company name in ERPNext.

### Rights for the vendor sync

Add these to the same role only while the [vendor sync](#vendor-sync) is turned on in BillCraft, and remove them when you turn it off:

| DocType | Permissions |
| --- | --- |
| Supplier | Read, Write |
| Address | Read, Write, Create |
| Contact | Read, Write, Create |
| Bank Account | Read |

The app itself refuses changes from BillCraft while the sync is off, and any other field than the synced ones. A bank account is never changed with these
rights. But the API key of the account also opens ERPNext's general API, where it could change every field of these records. Keep it as safe
as a password.

## How values are stored

| BillCraft | ERPNext |
| --- | --- |
| Vendor | Supplier. Disabled suppliers do not appear, nor do internal suppliers that cannot transact with the company. |
| Tag | Cost center of the line, or one line for each if the invoice is divided. Only enabled cost centers of the company that are not groups appear. |
| Invoice number and date | Supplier Invoice No and Supplier Invoice Date |
| Posting date | Posting Date. Without one, ERPNext uses the day on which someone submits the invoice, and BillCraft sees no date until then. |
| Due date | Due Date. It takes priority over the supplier's payment terms. Without one, ERPNext calculates it. |
| Total | One line without an item, on the [account of the supplier](#accounts-of-a-supplier) or else on the default expense account, plus taxes. The rounded total is disabled. If someone enables it, BillCraft gets the rounded total. |
| Original PDF | Private file. A code is added to its name, so that it cannot replace another file. |
| Service period | **Service From** and **Service Through**, both read-only |
| Subtotal, taxes, payment details | **Values Reviewed in BillCraft**, as text |

- **Cost centers:** a line has only one. An invoice that BillCraft divides, for example among two houses, gets one line and
  its own tax rows for each cost center, with the reviewed amounts (BillCraft 2.18.0 and version 0.13.0 of the plugin). If you
  choose another account on one of the lines, an update keeps it for this cost center, or is refused if the cost center is no longer part of the invoice. The app never divides an invoice
  itself, so a draft with several cost centers and no shares is refused. Without a tag, the app uses the company's cost center if there is only one that is enabled and not a
  group. BillCraft does not show it as a tag. If there are several, the cost center stays empty, and someone must
  choose it before submitting.
- **Taxes:** the app adds a tax row for each tax if exactly one account fits. It looks in the company's
  default Purchase Taxes and Charges Template, or in all accounts of the type **Tax** if there is no
  default. An account with a tax rate only fits that rate. If an account or amount is missing, or the
  subtotal and taxes do not add up to the total, the line contains the gross total. An accountant then has to
  enter the taxes, using the reviewed values on the invoice.
- **Currencies:** another currency needs an exchange rate in ERPNext, either stored or from its
  configured service. For a supplier without postings, ERPNext also requires a payable account in that
  currency, or the setting **Allow multi-currency invoices against single party account**. Otherwise the
  draft is refused. An update gets a new rate if the currency or the reviewed posting date changes.
  Without a posting date, the rate of the draft stays.
- **Decimal digits:** ERPNext 15 rounds to **Currency Precision** in the System Settings, or else to the site's
  number format. The app refuses an amount that ERPNext would round. For a currency with three digits, such
  as KWD, set the precision to 3. BillCraft then gets three digits for every currency.
- **Edits in ERPNext:** BillCraft receives the current values. The reviewed subtotal and taxes are only
  returned for a draft whose vendor and amounts are unchanged. After that, BillCraft gets ERPNext's net total
  and tax rows. The service period and payment details always come from the last draft, because nobody can change
  them in ERPNext.
- **Filter by service period:** reports and other programs can use the fields `billcraft_service_from` and
  `billcraft_service_through` of the Purchase Invoice, for example through ERPNext's REST API. Invoices of older
  versions of this app get both dates when you run `bench --site <site> migrate`.
- **Updates from BillCraft** keep the lines if the amounts and cost centers are the same. If they differ and
  someone has split a line, the update is refused.
- **Payment terms and installments** stay if the vendor, total and due date are the same. If one of them
  changes and the payment has several installments, the update is refused, even if they come from the
  supplier's payment terms.
- **Cancelled invoices** still count as the invoice of their document. Amend them in ERPNext, or delete them
  before sending the document again.

### Accounts of a supplier

Without a setting, every draft uses the default expense account of the company. To use another one, open the supplier, go to
the **Accounting** tab and add a row for the company under **Accounts for Drafts from BillCraft**. Invoices and credit notes have
separate accounts, and both are optional. An income account is possible too, for example if your electricity supplier credits the
electricity that you feed into the grid, while its bills stay expenses.

- The accounts apply to new drafts. Change the account of an existing draft on its line.
- An account that someone has changed on a draft stays. If BillCraft sends another vendor for a draft with one line that still has
  the account of the old supplier or the default one, the draft gets the account of the new supplier.
- A new draft is refused while the account of its supplier is disabled.
- The row belongs to the supplier in ERPNext, so BillCraft neither shows nor changes it. If you merge two suppliers, ERPNext only
  keeps the rows of the one that is left.

### Credit notes

A supplier credit note becomes a draft Purchase Invoice with **Is Return (Debit Note)**. The mapping above applies,
but ERPNext stores the quantity, taxes and total as negative numbers. BillCraft always gets the credited amount as a
positive one.

- **Return Against** is set if the document names the credited invoice and ERPNext accepts the reference: exactly one
  submitted invoice of the supplier has this number, in the same currency and with no later posting date. If both have the
  same date, the credit note is not posted earlier in the day than the invoice. ERPNext then
  requires the exchange rate and the payable account of that invoice. Otherwise only **Values Reviewed in BillCraft**
  has the number. If someone clears the reference in the draft, updates from BillCraft leave it empty until another
  number is reviewed.
- **Update Outstanding for Self** is enabled together with the reference. Without it, submitting the
  credit note would reduce the open amount of the invoice at once. A person assigns it on the
  [BillCraft page](#assign-credit-notes) or with **Payment Reconciliation**, or disables the option before submitting. BillCraft then shows the credited
  amount on the invoice. An update from BillCraft keeps a disabled option.
- A draft never changes between invoice and credit note. If the type was corrected in BillCraft, delete the draft in
  ERPNext before you send the document again.

ERPNext's own rules also apply, for example for due dates, closed periods and duplicate supplier invoice
numbers. If one of them refuses a request, BillCraft gets a 400 without details. The reason is in
ERPNext's **Error Log**. ERPNext refuses PDFs that contain scripts or that it cannot read.

**BillCraft Request** stores the first reply to each request key. Do not delete entries while a transfer
is unfinished, because BillCraft uses them to find out whether an interrupted request succeeded.

## Bank evidence

Run the app migration before updating the Wasm adapter. In addition to the draft
permissions above, grant **Read** on **Bank Account**, **Bank Transaction**,
**Payment Entry**, and **Payment Ledger Entry**. Restrict the user to the
required companies and bank accounts with ERPNext user permissions. The app
assigns stable connector IDs to bank accounts and transactions at migration and
on creation.

Use the date supplied by the bank as the Bank Transaction date when importing a
statement. The connector returns submitted transactions using that date.
ERPNext has no separate value date on these records. Coverage is unknown and
can be confirmed in BillCraft.

Confirmed allocations follow Bank Transaction payment rows to submitted
Payment Entries and their Purchase Invoice references. It makes no difference
whether ERPNext or a person made the match. Each booking of an invoice is
reported separately, with its own date and amount.

| Match in ERPNext | Reported to BillCraft |
| --- | --- |
| One or more bookings with a Payment Entry for one invoice | Yes. In another currency, only if one booking covers the whole payment |
| One booking with several Payment Entries | Yes, by the same rules for each of them |
| One booking with a Payment Entry for several invoices | Yes, if the booking covers the whole payment in the same currency |
| Several bookings with a Payment Entry for several invoices | No, because ERPNext does not record which booking paid which invoice |
| A Payment Entry with a discount, write-off or fee | Yes, for one invoice in the same currency, with the amount that the bank paid for it. Several bookings only count if no fee is included |
| A Payment Entry with a deduction for several invoices, with both a discount and a fee, or with a discount and an unallocated amount | No, because the share of each invoice is not recorded |
| An incoming booking with a Payment Entry of the type **Receive** for one or more credit notes | Yes, as a refund of each credit note, by the same rules as for invoices |
| A Payment Entry for one invoice minus credit notes, such as 100 − 30 = 70 | Yes, 70 for the invoice. The credit notes count as assigned and not as refunded |
| A Payment Entry for several invoices minus credit notes | No, because ERPNext does not record which invoice the credit note reduces |
| A booking with a Journal Entry, or directly with a Purchase Invoice | No |

If a share is not reported, the payment status of the invoice stays unknown in
BillCraft. To correct this, undo the match, cancel the voucher, and create one
Payment Entry for each booking.

Unapplied cash is not
assigned to an invoice. A linked, equal offset to an earlier bank
transaction can carry the original booking ID. Reciprocal same-day full
offsets report both bookings as reversed without asserting their order. Removals use the app's own retraction
records and start being tracked after the migration.

Posted invoice settlement comes from the outstanding amount and explicit
vendor credits in the payment ledger. When a voucher or deduction cannot be
classified, settlement is omitted.

A posted credit note reports what is still open and what is assigned to
invoices in the same way. If **Update Outstanding for Self** is off, ERPNext
takes the whole amount off the invoice on submission. The credit note then has
no open amount of its own and counts as assigned.

With version 0.8.0 of the plugin, BillCraft also shows which invoice a credit
note is assigned to, and with which amount. The app reports what **Payment
Reconciliation** has assigned and what ERPNext has taken off on submission.
**Return Against** alone is no assignment. A credit note in a Payment Entry only
counts in the assigned amount, without the name of the invoice. The service
account needs read access to **Payment Ledger Entry**, as for the settlement.

Refunds need version 0.7.0 of
the plugin. Update the app before the plugin. BillCraft asks to approve the
changed requests once.

## Route supplier invoices through BillCraft

An invoice that is only entered in ERPNext never appears in BillCraft, so it is missing from its review, tags
and exports. This optional setting prevents that. It applies to one company and is off by default.

1. In BillCraft, an editor or administrator clicks their name at the bottom of the sidebar, and chooses **New key**.
   Choose the organization of this company, and allow only **Add PDFs** (the scope `upload`). BillCraft downloads
   the key as a file. Its content is the credential. The key belongs to this person and stops working when they
   lose their access or role. Before BillCraft 2.17.0, create it under **Settings → Server → Automation
   credentials**.
2. In ERPNext, open **BillCraft Routing** as a System Manager and add the company, BillCraft's address and the
   credential. The address must use HTTPS. HTTP only works for a server on the same computer.
3. Save, select **Check Connection**, and then turn the setting on.

The ERPNext server must be able to reach BillCraft for this. If it cannot, for example because you use BillCraft's
desktop app, leave the address and the credential empty. BillCraft then fetches the uploads through the
[live connection](#live-connection) as soon as it runs, and **BillCraft Upload** shows its result. Allow this first in
BillCraft, on the page of the ERPNext plugin, with **Accept PDFs uploaded in the ERP**.

To replace a credential, enter the new one and remove the old one in BillCraft. BillCraft's portable backups
contain no credentials, so a restored server needs a new one.

### Uploads

ERPNext has no action that turns a PDF into an invoice. The app adds **Upload to BillCraft** to the list of
purchase invoices. It needs the right to create purchase invoices of the company. Files that somebody attaches
to an existing invoice are not sent.

- Only PDFs up to 20 MiB are accepted, one or more at a time. ERPNext also refuses PDFs that contain scripts
  or that it cannot read. Upload these in BillCraft. The site and the web server must allow 20 MiB.
- The file goes to BillCraft's inbox, without an automatic export and without an invoice in ERPNext. The draft
  appears after the review, if BillCraft sends invoices to ERPNext.
- **BillCraft Upload** lists every file with its result: accepted, already in BillCraft, or failed with the
  reason. ERPNext keeps the file, and **Try Again** sends a failed one again. This never creates a second
  invoice in BillCraft, because it recognises the same PDF.
- BillCraft also counts ignored and deleted invoices as **already in BillCraft**. The result says whether the
  invoice waits in the inbox, was accepted, was ignored or was deleted. Restore an ignored or deleted one in BillCraft
  before a draft can appear here. An older BillCraft does not report all of this, so the result is then more general.

### New purchase invoices

ERPNext refuses new purchase invoices of the company, with a link to BillCraft. Existing invoices do not change.

| Way | With the setting on |
| --- | --- |
| Manual entry, duplicate, data import, API | Refused |
| From a purchase order, purchase receipt or supplier quotation, also in the supplier portal | Refused. Open the draft from BillCraft, and use **Get Items From** there |
| Opening Invoice Creation Tool, Import Supplier Invoice | Refused |
| Changing a return to an invoice, or moving an invoice to this company | Refused |
| Drafts from BillCraft | Allowed |
| Returns and debit notes, amendments of cancelled invoices, changes to existing invoices | Allowed |
| Auto Repeat and Subscription | Allowed if ERPNext creates the invoice itself, but BillCraft does not see it |
| Invoice for a sales invoice of another company in ERPNext | Allowed, because there is no supplier's PDF |
| Email Account that creates purchase invoices | Cannot be combined with the setting, because ERPNext would lose the emails. Suppliers can write to the inbox that BillCraft collects from |

The app extends ERPNext's **Subscription** to recognise its invoices. If another app replaces the same class, invoices of
supplier subscriptions can be refused.

If someone adds lines from an order to a draft, BillCraft treats the draft as edited and no longer updates it by
itself.

Users with the role **BillCraft Direct Bills** can still create any invoice. Give it only to people who need
exceptions, for example for opening invoices. The user **Administrator** always has every role.

### Invoices that ERPNext already has

To connect one, upload its PDF to BillCraft and accept it there. Then select **Link to** next to the invoice in
BillCraft's ERP preview. This changes nothing in ERPNext.

## BillCraft page

In ERPNext 16 (Frappe 16.50 or later), **BillCraft** is a tile on the start page, with a menu of its own: **Overview**, **Uploads**, and for a
System Manager **Configuration → BillCraft Routing**. Before that, the page is beside **Purchase Invoice** in the workspace
**Payables**. You can always open it at `/app/billcraft`. It shows for one company:

- **What is open in BillCraft:** invoices to review, ERP records that need a decision, and open issues, with links. An
  administrator of BillCraft turns this on with **Show open work in the ERP** on the page of the ERPNext plugin. It is off
  by default, because everybody who can read the company's purchase invoices then sees these vendors, numbers, dates and amounts.
- **Uploads:** people who can create purchase invoices send PDFs to BillCraft's inbox, and see the results of the last ten. This
  needs [routing](#route-supplier-invoices-through-billcraft) or, without it, the [live connection](#live-connection) with
  **Accept PDFs uploaded in the ERP** in BillCraft.
- **Bank bookings to match:** outgoing bookings that no payment explains yet, with the open purchase invoices that may
  fit. See [Match bank bookings](#match-bank-bookings).
- **Credit notes to assign:** posted credit notes with an open amount, and drafts from BillCraft. See
  [Assign credit notes](#assign-credit-notes).
- **Invoices to link:** invoices that BillCraft and ERPNext both have, but do not know of each other. See
  [Link existing invoices](#link-existing-invoices).
- **Suppliers:** what differs between BillCraft and ERPNext, and which suppliers only one of them has. See
  [Vendor sync](#vendor-sync).
- **The connection:** whether BillCraft is connected, its last contact, why it did not get the last
  [change notification](#notify-billcraft-about-changes), and what is not set up yet.

BillCraft sends the open work over the live connection, and ERPNext stores the last one. The browser only asks ERPNext, so
it never gets a credential, and the page also opens while BillCraft is off. It then says how old the open work is.
ERPNext deletes it after a week without contact, or if BillCraft turns it off.

The page is for the roles **Accounts User**, **Accounts Manager**, **Purchase User** and **Auditor**. You can change this in
**Role Permission for Page and Report**. It only offers companies that the person can use. People whose user permissions
limit them to some suppliers or invoices see no open work, because BillCraft's list contains all of them. The tile is only
shown to people who can open the page and read purchase invoices. In ERPNext 15, an administrator who does not want the link
should hide it instead of deleting it, because an upgrade adds a missing one again.

Older versions put the page into the sidebar of **Accounts** there. The upgrade removes that link.

The page, the settings, and the fields and lists of the app are in English and German, in the language of the person.
ERPNext stores the result of an upload in the language of the person who uploaded the file. You can change or add texts
under **Translation**. Enter a context, so that the same words elsewhere in ERPNext stay as they are:

- `BillCraft` for the texts of the page, and for buttons and messages in the browser.
- The name of the DocType for its fields, their descriptions and their options, for example `Purchase Invoice`.
- No context for the names of DocTypes and roles, the description of a table, and messages from the server, such as the
  result of an upload.

In German, **BillCraft Routing** is called **BillCraft-Einstellungen**, and the role **BillCraft Direct Bills** is called
**BillCraft-Direkterfassung**.

### Match bank bookings

The page lists the submitted withdrawals of the company's bank accounts that still have an open amount. For each one it
suggests open purchase invoices, and says why: the invoice number is in the text, the IBAN or the name is the supplier's,
or the amount is the same. It only chooses an invoice in advance if at least two of these fit, and no other invoice fits
equally well. If a submitted payment entry has the same amount and no bank booking yet, the page names it and chooses
nothing, because the booking probably belongs to it. Nothing is booked until a person has checked the amounts and selected **Match**.

- **What ERPNext books:** one payment entry with the date of the booking, matched with the booking by ERPNext's own bank
  reconciliation. Both happen in one step, so a failure leaves nothing behind. BillCraft reads the new payment status
  with the next change, without further steps.
- **Several invoices:** one booking can pay several invoices of one supplier. If it does not cover all of them, the
  invoices that are due first are paid first, and the last one stays partly open.
- **More than the invoices:** the rest of the booking stays open. The page books no advances, fees or write-offs.
- **Undo:** cancels the payment entry, which opens the booking and the invoices again. Only matches from this page are
  listed there. Undo others in ERPNext.
- **Currencies:** the booking and the invoice need the same currency. The page shows other bookings, but you match them with
  ERPNext's **Bank Reconciliation Tool**.
- **Rights:** reading needs **Read** for Bank Transaction and Purchase Invoice. Matching also needs **Write** for Bank
  Transaction and **Create**, **Write** and **Submit** for Payment Entry. Undoing needs **Write** for Bank Transaction and **Cancel** for Payment Entry. The page acts with the
  rights of the person, never with those of the service account.

The page marks its payment entries in the field **Bank Transaction Matched on the BillCraft Page**, which `bench migrate` adds.

### Assign credit notes

The page lists the submitted credit notes that still have an open amount, with the open invoices of the supplier. It
chooses an invoice in advance only if exactly one submitted invoice of the supplier has the number that the credit note
names, and this invoice is still open. Drafts from BillCraft are listed too, but have to be submitted first. The connector
never assigns a credit note by itself. A person enters how much each invoice gets, checks the result and selects **Assign**.

- **What ERPNext books:** its own **Payment Reconciliation** creates one journal entry of the type **Debit Note** for each
  invoice, with today's date. If the exchange rates differ, it also books
  the difference, with the date from the **Accounts Settings**. All of them are booked in one step, so a failure leaves nothing behind.
- **Several invoices and parts:** one credit note can go to several invoices, and one invoice can take several credit notes. The
  rest of the credit note stays open.
- **Refunds:** if the supplier pays the money back, leave the credit note open and match the bank booking in ERPNext. The page shows
  incoming bookings that look like the refund, and then chooses nothing in advance.
- **Undo:** cancels the journal entry, which opens the credit note and the invoice again. This also works for assignments
  that somebody made with **Payment Reconciliation**.
- **Update Outstanding for Self:** if this option is off, ERPNext takes a credit note off the invoice in **Return Against** as soon
  as somebody submits it. The page says so on the draft, and lists the assignment afterwards. There is no journal entry, so
  you undo it by canceling the credit note in ERPNext.
- **Currencies:** the credit note and the invoice need the same currency and payable account. Assign others in ERPNext.
- **Rights:** reading needs **Read** for Purchase Invoice. Assigning also needs **Write** for Payment Reconciliation, and **Create** and
  **Submit** for Journal Entry. Undoing needs **Cancel** for Journal Entry. The page acts with the rights of the person, never
  with those of the service account.

### Link existing invoices

Use this for purchase invoices that somebody entered by hand, for example before BillCraft was connected. An administrator of
BillCraft allows it with **Let people link invoices in the ERP** on the page of the ERPNext plugin. It is off by default, because
everybody who can read all purchase invoices of the company then sees the vendors, numbers, dates and amounts of BillCraft's accepted
invoices. It needs BillCraft 2.14.0 or later and the [live connection](#live-connection).

- **Invoices to link:** BillCraft's accepted invoices without a record in ERPNext, 50 at a time, with the purchase invoices
  that may be the same. BillCraft searches by supplier and invoice number, and by its own document ID. The page says
  which of them fits, and never chooses one. **Compare** shows both sides next to each other and marks every difference.
- **Link:** BillCraft follows this invoice from then on, for example its payment status. Nothing changes in the invoice itself, and
  BillCraft creates no second one. If either side has changed since the comparison, the page shows the new values instead
  of linking. A link cannot be undone on this page.
- **No match:** the page creates no drafts. Open the invoice in BillCraft and send it from there.
- **Invoices without a PDF in BillCraft:** the newest purchase invoices that BillCraft does not know. **Upload PDF** sends the PDF to
  BillCraft's inbox. It can be linked here once somebody has accepted it there. Opening invoices are left out.
- **How current it is:** the page asks BillCraft again when you open it and the list is older than 15 minutes, and when you
  select **Check again**. The values of the purchase invoices are always current.
- **Rights:** seeing the list needs the right to read all purchase invoices of the company, and linking also needs **Write**. People whose user permissions limit them to some suppliers or invoices see neither list. The page acts with the
  rights of the person, never with those of the service account.

### Vendor sync

BillCraft and ERPNext can keep the details of linked suppliers the same, in both directions: name, address, VAT ID, email, website and
bank account. An administrator of BillCraft turns it on with **Sync vendors with the ERP** on the page of the ERPNext plugin. It is off
by default. It needs BillCraft 2.14.0 or later, version 0.9.0 of the plugin, the [live connection](#live-connection), and more rights for the
[service account](#rights-for-the-vendor-sync).

- **Start:** nothing changes until a person has seen the differences of a supplier and selected **Start the sync**. Suppliers
  that are the same on both sides can be started together.
- **After that:** if somebody changes a detail on one side, the other side follows within seconds. If both sides changed it, the page
  shows both values and a person chooses. Saving a supplier in ERPNext never waits for BillCraft. What changes while BillCraft
  is off is compared when it returns.
- **Bank accounts:** a new bank account from BillCraft is saved only after a person has compared the old and the new one here
  and confirmed it, while BillCraft is connected. A new one from ERPNext waits for a person in BillCraft.
- **Several bank accounts:** the other accounts of a supplier are compared as one detail, by their IBANs, once both sides have the same main account. They are confirmed in the same way. Accounts without an IBAN are left out.
  Saving adds the missing ones and leaves the main account as it is. [Bank matching](#match-bank-bookings) uses all of them. Disable an account in
  ERPNext if the supplier no longer uses it. This needs version 0.12.0 of the plugin.
- **Only on one side:** the page lists them and suggests pairs with the same VAT ID or IBAN. A person links them, or creates the missing
  one. Nothing is linked or created by itself. A bank account of a new supplier waits for a confirmation like any other.
- **Not synced:** sender addresses, accepted domains and other settings for incoming invoices. They stay in BillCraft. Tax IDs are not synced either, because ERPNext has no
  separate field for them.
- **What ERPNext stores:** the VAT ID is the **Tax ID**. The address, the email and the bank account are the ones that the supplier
  has as primary or default, or else its oldest ones. BillCraft changes these records, and creates one only if there is none. It does not change
  an address or a contact that also belongs to somebody else, and says so.
- **Banks:** ERPNext needs a **Bank** for each bank account. The page finds it by the BIC or by the bank code in the IBAN, and otherwise
  creates it. By default, only a **System Manager** can create banks, so other people may have to ask for it first.
- **Renamed, merged and disabled suppliers:** a new name goes to BillCraft as any other change. The ID of a supplier in ERPNext stays the same
  when BillCraft changes its name. After a merge, BillCraft continues with the supplier that is left. A disabled or deleted supplier is
  shown and no longer synced. BillCraft never deletes or disables anything.
- **Rights:** the list needs the roles to read and write all suppliers, because it shows bank accounts. Creating a supplier needs **Create** for it,
  and confirming a bank account **Write** and **Create** for **Bank Account**. The page acts with the rights of the
  person, never with those of the service account.

## Live connection

BillCraft keeps a request open to ERPNext for each connected company, and ERPNext answers it as soon as an invoice, a bank
transaction or a payment changed. BillCraft then reads the change right away instead of with its next scheduled read.
This also works with BillCraft's desktop app, because ERPNext never calls BillCraft. The role of the
[service account](#service-account) needs **Read** and **Write** for **BillCraft Connection**. Add them if you created the
role before this version. Do not give them to people, because they could then take changes away from BillCraft.

It needs version 0.5.0 of the plugin for the open work and the links on the [BillCraft page](#billcraft-page), 0.9.0 for the vendor sync, and 0.4.0 for the rest. BillCraft asks to approve its new requests once after the update.
The plugin's page in BillCraft shows whether the connection works. **Check Connection** in **BillCraft Routing** shows the same in ERPNext.

- **Web server:** a request stays open for up to 25 seconds. Allow at least 40 seconds in the reverse proxy, for example
  `proxy_read_timeout 60s;` in nginx, which is also its default. The timeout of Gunicorn must also be longer than 40 seconds. The default is 120.
- **Threads:** a waiting request occupies one thread of the web server, but no database transaction. At most two wait at
  the same time on a site, or one if the workers have no threads. With the usual 2 workers of 4 threads, 6 stay
  free. ERPNext does not know how many threads there are, so set a smaller number if there are fewer than four, or if
  several sites with BillCraft share the workers. Change the number with `bench --site <site> set-config -p billcraft_waiting_requests 1`. With more companies than places,
  the others ask every ten seconds. `0` turns waiting off for all.
- **Stored changes:** ERPNext keeps the IDs of changed records until BillCraft has confirmed them. If BillCraft does not
  ask for a week, or more than 10,000 changes are waiting, ERPNext drops them. BillCraft reads everything again when it
  returns.
- **First connection:** BillCraft reads everything once more after five minutes, to find what was still being saved.
- **Several BillCrafts:** only one can use the live connection of a company. Another one, for example a copy, shows this
  and continues with its scheduled reads.

## Notify BillCraft about changes

You only need this if the [live connection](#live-connection) does not work, for example because a proxy ends requests
early. While the live connection works, ERPNext sends no notifications.


BillCraft reads purchase invoices, bank transactions and payments at regular times. That can take an hour for
recent months, and up to a week for old ones. With this optional setting, ERPNext tells BillCraft what changed,
and BillCraft reads it right away. It applies to one company, is off by default, and does not depend on the
routing above.

1. In BillCraft, an administrator clicks their name at the bottom of the sidebar, and chooses **New key**. Choose
   the organization of this company, and allow **Notices from the ERP** (the scope `notify`). If you also route
   supplier invoices, allow **Add PDFs** (`upload`) as well and use the same key for both. The key stops working
   when this person is no longer an administrator. Before BillCraft 2.17.0, create it under **Settings → Server →
   Automation credentials**.
2. In ERPNext, open **BillCraft Routing** as a System Manager, and enter the company, BillCraft's address and
   the credential.
3. Save, select **Check Connection**, and then turn on **Notify BillCraft About Changes**.

- **What is sent:** the company, the ID of a changed purchase invoice, or the ID of a bank account with the
  first and last changed booking date of a month. It contains no amounts, names or matches. BillCraft reads
  those with the service account.
- **When:** after ERPNext has saved the change, in the background, so the workers of the bench must run. An
  unreachable BillCraft does not slow down or stop anybody's work. Changes that are made at the same time are
  combined.
- **After a failure:** ERPNext tries again every five minutes, up to five attempts in total. Then BillCraft's
  regular read finds the change. The settings show the time and the problem of the last attempt.
- **What counts:** changes to existing purchase invoices, bank transactions and their matches, and payments,
  credit notes and journal entries for a purchase invoice. BillCraft ignores purchase invoices and bank accounts
  that it does not use.
- **Requirements:** a BillCraft version with the scope `notify`. An older one is reported as a problem, and
  everything else works as before. ERPNext must be able to reach BillCraft.

## Not supported

- Other accounting dimensions than the cost center
- Invoices with a negative total. A document that credits an amount must be a credit note in BillCraft
- Assigning a credit note to an invoice without a person
- Attachments that another app keeps outside the site's own file storage

Requests that Frappe rejects before it calls the app, such as invalid JSON, get Frappe's own error
reply. BillCraft does not send such requests.

## Upgrade and uninstall

To upgrade, replace `apps/billcraft_connector`, run `bench --site <site> migrate` and restart the bench.

`bench --site <site> uninstall-app billcraft_connector` removes the fields from the forms and deletes the
request log, the BillCraft settings, waiting changes and the list of uploads. Send failed uploads before.
Invoices and files stay. The database columns also stay, so records have the same IDs if you install the app
again. Disable the connection in BillCraft first, and finish all transfers.

## Tests

Docker is required. This starts a disposable ERPNext with made-up data on a free local port:

```bash
python3 server/erpnext/dev/start.py /tmp/erpnext.json
python3 scripts/test-erp-server.py erpnext /tmp/erpnext.json
python3 server/erpnext/dev/test.py /tmp/erpnext.json
python3 server/erpnext/dev/stop.py
```

The first script checks the protocol with every ERP. The second one checks what only ERPNext can show, such
as simultaneous edits, user permissions, rounding, the routing of invoices, the live connection and notifications. Set `ERPNEXT_VERSION=v16.64.1` and
`MARIADB_VERSION=11.8.10` for ERPNext 16.

`scripts/test-erp-transfer.py` sends invoices from BillCraft itself through the adapter to this ERP. It checks
that a lost reply creates no second draft or file, that BillCraft notices edits and posting, and that changes and uploads
arrive through the live connection. It needs the
built packages and a BillCraft binary with the `package-test` feature:

```bash
python3 scripts/test-erp-transfer.py billcraft/target/release/billcraft dist/plugins-v2 erpnext /tmp/erpnext.json
```
