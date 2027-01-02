# BillCraft for Odoo Community 20.0

This Odoo module serves the [ERP server protocol](../../docs/erp-server-protocol.md) that BillCraft's
**Odoo Community** adapter uses. BillCraft can create and update draft vendor bills and credit notes, attach the original
PDF, and read them, vendors and analytic accounts. It can also
[send all vendor bills through BillCraft](#route-vendor-bills-through-billcraft) and
[tell BillCraft what changed](#live-connection). The module cannot post a bill, register a payment or
create a bank account.

Tested with Odoo Community `20.0-20261215`, PostgreSQL 16.16 and the modules that `account` installs. Other
versions and Odoo Enterprise are not tested.

## Install

1. Copy the folder `billcraft_connector` into a directory of Odoo's `addons_path` and restart Odoo.
2. Enable developer mode, select **Apps → Update Apps List**, and install **BillCraft**.
3. Serve Odoo over HTTPS through a reverse proxy, and set `proxy_mode = True`. The proxy must send
   `X-Forwarded-Host` and `X-Forwarded-Proto`. Without them, bills have no link in BillCraft.
4. Allow request bodies of at least 25 MiB in the proxy, for example with `client_max_body_size 26m;` in
   nginx. The module's own limit replaces `web.max_file_upload_size` for its upload.
5. If the server has several databases, set `dbfilter` so that the address selects exactly one. Otherwise
   Odoo answers with 404.

## Service account

Create an internal user for BillCraft:

- Groups: only **BillCraft Connector** (`billcraft_connector.group_connector`), which includes **Internal
  User**. It can read journals, accounts, fiscal positions and analytic accounts, and can write vendor
  bills and vendor credit notes. It cannot use Odoo's **Confirm** action, see payments or customer invoices, or change vendors.
- Allowed companies: only those that BillCraft may use.
- API key: sign in as this user and create one in **Preferences → Account Security**. The
  group allows a key to last up to a year, and a key that already exists keeps its date. BillCraft
  shows the date on the page of the plugin and warns three weeks before it (BillCraft 2.16.0 and version 0.11.0 of the
  plugin). Create a new key in time, because BillCraft disables the connection when Odoo rejects the key.

The group is enough for Odoo's `account` module. Another module can read its own records when a bill is
created. If BillCraft then reports missing rights, give the account read access to those records. Odoo's
own **Invoicing** group adds them, but also lets the account post and pay bills. Never use it instead of the group above.

An Odoo API key also opens Odoo's general external API with the rights of its user. There, the account can
change any draft vendor bill or credit note in its companies, but it cannot post, schedule, cancel or reset a bill, move a
line to another bill, or change a posted one. Keep the key as safe as a password.

If a record rule hides one of the company's bills from the account, BillCraft gets an error (403) when it
looks for that bill. Otherwise it would take the bill for a deleted one.

In BillCraft, enter the address and the API key. **Load companies** then lists the companies that the account can
use, and fills in the ID (BillCraft 2.15.0 and version 0.10.0 of the plugin). You can also type it. It is in the address of the company's page, for example `1`. Odoo
does not accept the name here.

### Rights for the vendor sync

Add the group **BillCraft Vendor Sync** (`billcraft_connector.group_vendor_sync`) to the same user only while the [vendor sync](#vendor-sync)
is turned on in BillCraft, and remove it when you turn it off. It lets the account change contacts, but not create or delete them, and not
change bank accounts.

The module itself refuses changes from BillCraft while the sync is off, and any other field than the synced ones. But the API key of the account also opens
Odoo's external API, where it could change every field of a contact. Keep it as safe as a password.

## How values map

| BillCraft | Odoo |
| --- | --- |
| Company | The company with this ID |
| Vendor | A contact that is a company or a person. Contacts and addresses below a company are not listed, and a bill for one of them counts as a bill of the company |
| Tags | Analytic accounts, with 100% of the line each, or with their shares if the bill is divided |
| Document ID, service period, payment details | Tab **BillCraft** on the bill |
| Invoice number | Bill reference |
| Invoice date | Bill date |
| Posting date | Accounting date. Without one, the invoice date |
| Due date | Due date, without a payment term. Without one, the vendor's payment term applies, or the date stays empty |
| Total | One bill line on the [account of the vendor](#accounts-of-a-vendor), or else on the default account of the journal |
| Original PDF | Private attachment |

- **Taxes:** The line gets a purchase tax only if the invoice has one tax rate, the company has exactly one
  active purchase tax with this percentage, the vendor's fiscal position keeps it, and Odoo calculates the
  reviewed amounts from it. Otherwise the line contains the gross total without a tax, and the reviewed
  subtotal and taxes are shown in the **BillCraft** tab. Choose the tax there before posting. This is the
  normal case with the German and Austrian charts of accounts, which have several taxes for each rate.
- **Tags:** Accounts of different analytic plans can be combined. Two accounts of the same plan are refused
  with 400, because Odoo would need a percentage for each and nobody reviewed one. Subplans count as their
  main plan. Odoo's analytic distribution models are not applied.
- **Divided bills:** A bill that BillCraft divides, for example among two houses, gets one line with the percentages as its
  analytic distribution (BillCraft 2.18.0 and version 0.13.0 of the plugin). The accounts must belong to one plan. Odoo only
  keeps two decimal places of a percentage, so the module writes the reviewed amounts to the analytic items when somebody posts
  the bill. All parts together are then exactly the bill. After a person has changed the distribution, the lines or the
  total, Odoo calculates the items as usual. BillCraft then shows the other shares, and replaces them only if somebody
  decides so there.
- **Currencies:** The currency must be active and have an exchange rate on or before the invoice date.
  Amounts can have at most 15 digits before the decimal point.
- **Updates:** BillCraft can only update a draft that has not changed since it last read it. It keeps
  accounts, labels, split lines, analytic percentages, taxes, payment terms and accounting dates that a
  person has entered. It refuses the update with 409 if a new total, tax, tag or due date does not fit them.
  If the due date was removed in BillCraft, it is removed in Odoo, or calculated from the vendor's payment
  term. A due date that a person has entered stays. Without a posting date, the accounting date
  follows the invoice date until a person enters another one. A new vendor can get another tax.
- **Reading back:** BillCraft gets the current values from Odoo. It gets the reviewed subtotal and taxes
  only while the bill is a draft with the same vendor and total and without a tax in Odoo. The **BillCraft**
  tab still shows them afterwards. A tax rate is only returned if it gives the tax that Odoo has recorded
  and is not negative.
  In a foreign currency, the taxable amount is left out if Odoo's records do not confirm it.
- **Branches:** A branch can also use the vendors and analytic accounts of its parent company, as everywhere
  in Odoo.
- **Archived records:** An archived vendor or analytic account counts as missing.

### Accounts of a vendor

Without a setting, every draft uses the default account of the purchase journal. To use another one, open the vendor in
the **Contacts** or **Vendors** list, go to the **Invoicing** tab and choose an **Account for Bills** or an **Account for Credit
Notes** under **Drafts from BillCraft**. Both are optional, and each company has its own. An income account is possible too, for example
if your electricity supplier credits the electricity that you feed into the grid, while its bills stay expenses.

- The accounts apply to new drafts, and the vendor's fiscal position does not replace them. Change the account of an existing
  draft on its line.
- An account that somebody has changed on a draft stays. If BillCraft sends another vendor for a draft with one line that still
  has the account of the old vendor or the default one, the draft gets the account of the new vendor.
- A new draft is refused while the account of its vendor is archived.
- BillCraft neither shows nor changes the setting.

### Credit notes

A supplier credit note becomes a draft **Vendor Credit Note**. The mapping above applies, and the amounts
are positive in both programs.

- If the document names the credited bill, the **BillCraft** tab shows its number as **Credited Bill**. The module
  does not link the bill, because Odoo would reconcile a linked bill as soon as somebody posts the credit note.
  A person assigns it on the [BillCraft page](#assign-credit-notes), or on the posted bill under **Outstanding debits**. BillCraft then shows the credited
  amount on the bill.
- For a credit note that somebody has created with **Reverse**, BillCraft gets the number of the reversed bill.
- A draft never changes between bill and credit note. If the type was corrected in BillCraft, delete the draft in
  Odoo before you send the document again.

## Bank evidence

Upgrade the module before installing the matching Wasm adapter. The connector
group can read bank evidence through the dedicated routes for journals visible
to the service account in the selected company. The routes read the necessary
accounting links internally. The service account needs no payment or posting
role.

Import or enter the bank's booking date on the statement line. The adapter uses
the date of posted bank statement lines and leaves the separate value date
empty. Odoo's statement balance checks do not prove continuous bank coverage,
so coverage is unknown and can be confirmed in BillCraft.

Allocations follow native partial reconciliations, either directly to a bill
or through an explicitly linked payment and outstanding account. It makes no
difference whether Odoo or a person made the match. Each booking of a bill is
reported separately, with its own date and amount.

| Match in Odoo | Reported to BillCraft |
| --- | --- |
| A booking with one or more bills | Yes, with the amount of each bill |
| A booking with a whole payment | Yes, for every bill of the payment |
| Several bookings with a payment of one bill | Yes, if the payment and the bill have the same currency and the bill uses the whole payment |
| Several bookings with a payment of several bills | No, because Odoo does not record which booking paid which bill |
| A payment or booking with a discount or write-off | Yes, for one bill in the same currency, with the amount that the bank paid |
| A discount for several bills, or a discount together with a fee, an advance or an unmatched amount | No, because the share of each bill is not recorded |
| An incoming booking with one or more credit notes, or with their payment | Yes, as a refund of each credit note, by the same rules as for bills |
| A booking for one bill minus credit notes, such as 100 − 30 = 70, matched directly or with one payment for all of them | Yes, 70 for the bill. The credit notes count as assigned and not as refunded |
| A booking with separate payments for a bill and its credit note | Yes, but what is assigned stays unknown. Register one payment for both, or reconcile the credit note with its bill first |
| A booking with lines for several bills minus credit notes | No, because Odoo does not record which bill the credit note reduces. Reconcile the credit note with its bill first |
| A booking with a journal entry | No |

If a share is not reported, the payment status of the bill stays unknown in
BillCraft. To correct this, undo the match, remove the payment, and match each
booking directly with its bills. You can also register one payment for each
booking. Money that no bill uses is not assigned to a bill.

Resetting a matched bill or payment to draft retracts its allocations. They
return if it is posted again and Odoo has kept the match. Reversing the journal
entry of a booking also retracts them, but the booking itself stays confirmed,
because Odoo's reversal is not a bank transaction. A returned payment needs its
own bank statement line.

Posted invoices report the open amount and explicit vendor
credits. A discount or write-off is not reported as a credit. Settlement is
omitted if a journal entry or an early payment discount reduces the bill.

A posted credit note reports what is still open and what is assigned to bills
in the same way.

With version 0.8.0 of the plugin, BillCraft also shows which bill a credit note is
assigned to, and with which amount. The module reports each reconciliation between
the two. If one booking or payment settles both together, only the assigned amount
is known, not the bill.

Refunds need version 0.7.0 of the plugin. Update the module
before the plugin. BillCraft asks to approve the changed requests once.

### Matching in Odoo Community

Odoo Community 20.0 has no screen for matching bank statement lines. The
[BillCraft page](#match-bank-bookings) has one for vendor bills. An accountant can
also match a booking with a bill without it:

1. Open the journal entry of the booking and reset it to draft.
2. On the line with the suspense account, choose the payable account of the
   bill. The vendor must be set.
3. Post the entry, open the bill, and add the booking under **Outstanding debits**.

Do not register a payment for the same bill as well.

The OCA module `account_reconcile_oca` adds a matching screen. It is optional
and was not yet released for 20.0 in December 2026. See the
[OCA migration tracker](https://github.com/OCA/account-reconcile/issues/1052).
The connector was not tested with it.

## Route vendor bills through BillCraft

A bill that is only entered in Odoo never appears in BillCraft, so it is missing from its review, tags and
exports. This optional setting prevents that. It applies to one company and is off by default. Branches have
their own setting.

1. In BillCraft, an editor or administrator clicks their name at the bottom of the sidebar, and chooses **New key**.
   Choose the organization of this company, and allow only **Add PDFs** (the scope `upload`). BillCraft downloads
   the key as a file. Its content is the credential. The key belongs to this person and stops working when they
   lose their access or role. Before BillCraft 2.17.0, create it under **Settings → Server → Automation
   credentials**.
2. In Odoo, open **BillCraft → Configuration → Routing**. You
   need the rights for the settings. Add the company, BillCraft's address and the
   credential. The address must use HTTPS. HTTP only works for a server on the same computer.
3. Save, select **Check Connection**, and then turn the setting on.

The Odoo server must be able to reach BillCraft for this. If it cannot, for example because you use BillCraft's desktop
app, leave the address and the credential empty. BillCraft then fetches the uploads through the
[live connection](#live-connection) as soon as it runs. The person who uploaded a file gets a message with the result.
Allow this first in BillCraft, on the page of the Odoo plugin, with **Accept PDFs uploaded in the ERP**.

To replace a credential, enter the new one and remove the old one in BillCraft. BillCraft's portable backups contain
no credentials, so a restored server needs a new one.

### Uploads

These actions send the files to BillCraft's inbox instead of creating bills: **Upload** and dropping files in
the list of vendor bills and on a purchase journal in the dashboard, and sharing a file with the Odoo app on a
phone. Files that somebody attaches to an existing bill are not sent, nor are uploads for credit notes.

- Only PDFs up to 20 MiB are accepted. If one file does not fit, nothing is sent. This also applies to electronic
  invoices without a PDF, such as XRechnung. A PDF with embedded data (ZUGFeRD, Factur-X) is sent as a PDF.
- There is no automatic export and no bill in Odoo. The draft appears after the review, if BillCraft sends
  invoices to Odoo.
- **BillCraft → Uploads** lists every file with its result: accepted, already in BillCraft, or failed
  with the reason. Odoo keeps the file, and **Try Again** sends a failed one again. If BillCraft could not be
  reached, Odoo also repeats this every hour, up to 10 attempts. This never creates a second invoice in
  BillCraft, because it recognises the same PDF.
- BillCraft also counts ignored and deleted invoices as **already in BillCraft**. The result says whether the
  invoice waits in the inbox, was accepted, was ignored or was deleted. Restore an ignored or deleted one in BillCraft
  before a draft can appear here. An older BillCraft does not report all of this, so the result is then more general.

### Email address for vendor bills

Suppliers can keep using the address of the purchase journal. Each PDF of an email becomes an upload, and the
email stays with the first one. You can also give suppliers an address that BillCraft collects from.

- An email with attachments but without a PDF creates no bill. It appears as failed in the list of uploads, so check
  **Needs Attention** there regularly.
- Odoo itself returns an email without any attachment to the sender, with a note that the invoice is missing. It does
  not appear in the list.
- PDFs in answers about older bills are also sent, if the answer goes to the journal's address in To or Cc. If it goes
  to several journals, Odoo only looks at one of them, and so does the module. The files also stay on the old bill.

### New vendor bills

Odoo refuses new vendor bills of the company, with a link to BillCraft. Existing bills do not change.

| Way | With the setting on |
| --- | --- |
| Manual entry, duplicate, import, API | Refused |
| From purchase orders and receipts, also with an uploaded file | Refused. Open the draft from BillCraft, and choose the order under **Auto-Complete** or match it there |
| Debit notes (`account_debit_note`) and services of vehicles (`account_fleet`) | Refused |
| Changing a credit note to a bill, or moving a bill to this company | Refused |
| Drafts from BillCraft | Allowed |
| Credit notes, **Reverse and Create Invoice**, changes to existing bills | Allowed |
| Recurring bills | Allowed, but BillCraft does not see these bills |
| Purchase receipts, expenses | Allowed, because they are not vendor bills |
| Electronic invoices that Odoo fetches, by a scheduled action or the button on the journal | Allowed, because they are data that BillCraft cannot read. Only Peppol was tested |

Members of the group **BillCraft Direct Bills** can still create any vendor bill. Add only people who need
exceptions. Code of other modules that runs with all rights is not restricted either.

### Bills that Odoo already has

To connect one, upload its PDF to BillCraft and accept it there. Then select **Link to** next to the bill in
BillCraft's ERP preview. This changes nothing in Odoo.

## BillCraft page

**BillCraft → Overview** shows for one company:

- **What is open in BillCraft:** invoices to review, ERP records that need a decision, and open issues, with links. An
  administrator of BillCraft turns this on with **Show open work in the ERP** on the page of the Odoo plugin. It is off
  by default, because everybody who can read the company's vendor bills then sees these vendors, numbers, dates and amounts.
- **Uploads:** people who can create vendor bills send PDFs to BillCraft's inbox, and see the results of the last ten. This
  needs [routing](#route-vendor-bills-through-billcraft) or, without it, the [live connection](#live-connection) with
  **Accept PDFs uploaded in the ERP** in BillCraft.
- **Bank bookings to match:** outgoing bookings that are not reconciled yet, with the open vendor bills that may fit.
  See [Match bank bookings](#match-bank-bookings).
- **Credit notes to assign:** posted credit notes with an open amount, and drafts from BillCraft. See
  [Assign credit notes](#assign-credit-notes).
- **Invoices to link:** invoices that BillCraft and Odoo both have, but do not know of each other. See
  [Link existing invoices](#link-existing-invoices).
- **Suppliers:** what differs between BillCraft and Odoo, and which suppliers only one of them has. See
  [Vendor sync](#vendor-sync).
- **The connection:** whether BillCraft is connected, its last contact, why it did not get the last
  [change notification](#notify-billcraft-about-changes), and what is not set up yet.

BillCraft sends the open work over the live connection, and Odoo stores the last one. The browser only asks Odoo, so
it never gets a credential, and the page also opens while BillCraft is off. It then says how old the open work is.
Odoo deletes it after a week without contact, or if BillCraft turns it off.

The page is for people with the invoicing or read-only rights of accounting. It follows the companies that are active in
the company menu. The page, the settings, and the fields and lists of the module are in English and German, in the
language of the person. In German, **BillCraft Routing** is called **BillCraft-Einstellungen**, in the menu **Einstellungen**, and the groups **BillCraft
Direct Bills** and **BillCraft Vendor Sync** are called **BillCraft-Direkterfassung** and **BillCraft-Lieferantenabgleich**.

### Match bank bookings

The page lists the outgoing bookings of the company's bank journals that are not reconciled. For each one it suggests
open vendor bills, and says why: the bill's number is in the text, the IBAN or the name is the vendor's, or the amount is
the same. It only chooses a bill in advance if at least two of these fit, and no other bill fits equally well. If a payment
in Odoo has the same amount and no bank booking yet, the page names it and chooses nothing, because the booking probably
belongs to it. Nothing is booked until a person has checked the amounts and selected **Match**.

- **What Odoo books:** the booking's journal entry moves from the suspense account to the payable account, and Odoo
  reconciles it with the bill. There is no separate payment, and a failure changes nothing. BillCraft reads the new
  payment status with the next change, without further steps.
- **Several bills:** one booking can pay several bills of one vendor. If it does not cover all of them, the bills that are
  due first are paid first, and the last one stays partly open.
- **More than the bills:** the rest of the booking stays open on the suspense account. The page books no advances, fees or
  write-offs.
- **Undo:** Odoo resets all matches of the booking, also those that somebody made elsewhere. Only bookings that were
  matched on this page are listed there.
- **Currencies:** the booking and the bill need the same currency. The page shows other bookings, but you match them in Odoo.
- **Rights:** matching and undoing need at least the group **Basic** of accounting. Invoicing rights alone are not enough. The page acts with the rights of the person, never
  with those of the service account.
- **With `om_account_reconcile`:** if this module of Odoo Mates is installed, the button **Match in Odoo** opens its screen for
  the booking instead. The connector does not depend on it.

### Assign credit notes

The page lists the posted credit notes that still have an open amount, with the open bills of the vendor. It chooses a bill in
advance only if exactly one posted bill of the vendor has the number that the credit note names, and this bill is still open.
Drafts from BillCraft are listed too, but have to be posted first. The connector never assigns a credit note by itself. A
person enters how much each bill gets, checks the result and selects **Assign**.

- **What Odoo books:** Odoo reconciles the credit note with the bill, the same as under **Outstanding debits**, but only with the amount
  that was entered. All bills are reconciled in one step, so a failure changes nothing.
- **Several bills and parts:** one credit note can go to several bills, and one bill can take several credit notes. The rest of the
  credit note stays open.
- **Refunds:** if the vendor pays the money back, leave the credit note open and match the bank booking in Odoo. The page shows
  incoming bookings and payments that look like the refund, and then chooses nothing in advance.
- **Undo:** removes the reconciliation of this credit note with this bill, also if somebody made it elsewhere in Odoo. Others stay.
- **Linked credit notes:** Odoo reconciles a credit note that somebody created with **Reverse** as soon as it is posted. The page says so on
  drafts from BillCraft.
- **Currencies:** the credit note and the bill need the same currency and payable account. Assign others in Odoo.
- **Rights:** people who can edit vendor bills and reconcile them can assign and undo. The page acts with the rights of the person,
  never with those of the service account.

### Link existing invoices

Use this for vendor bills that somebody entered by hand, for example before BillCraft was connected. An administrator of
BillCraft allows it with **Let people link invoices in the ERP** on the page of the Odoo plugin. It is off by default, because
everybody who can read the company's vendor bills then sees the vendors, numbers, dates and amounts of BillCraft's accepted
invoices. It needs BillCraft 2.14.0 or later and the [live connection](#live-connection).

- **Invoices to link:** BillCraft's accepted invoices without a record in Odoo, 50 at a time, with the vendor bills
  that may be the same. BillCraft searches by supplier and invoice number, and by its own document ID. The page says
  which of them fits, and never chooses one. **Compare** shows both sides next to each other and marks every difference.
- **Link:** BillCraft follows this bill from then on, for example its payment status. Nothing changes in the bill itself, and
  BillCraft creates no second one. If either side has changed since the comparison, the page shows the new values instead
  of linking. A link cannot be undone on this page.
- **No match:** the page creates no drafts. Open the invoice in BillCraft and send it from there.
- **Invoices without a PDF in BillCraft:** the newest vendor bills that BillCraft does not know. **Upload PDF** sends the PDF to
  BillCraft's inbox. It can be linked here once somebody has accepted it there. Cancelled bills are left out.
- **How current it is:** the page asks BillCraft again when you open it and the list is older than 15 minutes, and when you
  select **Check again**. The values of the vendor bills are always current.
- **Rights:** seeing the list needs the right to read vendor bills, and linking also the right to change them. If a record rule hides a bill from a person, the page only says that there is one more. The page acts with the
  rights of the person, never with those of the service account.

### Vendor sync

BillCraft and Odoo can keep the details of linked suppliers the same, in both directions: name, address, VAT ID, email, website and
bank account. An administrator of BillCraft turns it on with **Sync vendors with the ERP** on the page of the Odoo plugin. It is off
by default. It needs BillCraft 2.14.0 or later, version 0.9.0 of the plugin, the [live connection](#live-connection), and more rights for the
[service account](#rights-for-the-vendor-sync).

- **Start:** nothing changes until a person has seen the differences of a supplier and selected **Start the sync**. Suppliers
  that are the same on both sides can be started together.
- **After that:** if somebody changes a detail on one side, the other side follows within seconds. If both sides changed it, the page
  shows both values and a person chooses. Saving a supplier in Odoo never waits for BillCraft. What changes while BillCraft
  is off is compared when it returns.
- **Bank accounts:** a new bank account from BillCraft is saved only after a person has compared the old and the new one here
  and confirmed it, while BillCraft is connected. A new one from Odoo waits for a person in BillCraft.
- **Several bank accounts:** the other accounts of a supplier are compared as one detail, by their IBANs, once both sides have the same main account. They are confirmed in the same way. Accounts without an IBAN are left out.
  Saving adds the missing ones and leaves the main account as it is. [Bank matching](#match-bank-bookings) uses all of them. Archive an account in
  Odoo if the supplier no longer uses it. This needs version 0.12.0 of the plugin.
- **Only on one side:** the page lists them and suggests pairs with the same VAT ID or IBAN. A person links them, or creates the missing
  one. Nothing is linked or created by itself. A bank account of a new supplier waits for a confirmation like any other.
- **Not synced:** sender addresses, accepted domains and other settings for incoming invoices. They stay in BillCraft. Tax IDs are not synced either, because Odoo has no
  separate field for them.
- **What Odoo stores:** the supplier is the contact of the company itself, and not its people or other addresses. The bank account is the first one
  that this company can use. Odoo does not trust a new one until somebody turns on **Trust Bank Account** for it.
- **Several companies:** a contact without a company belongs to all of them. If two companies are connected with two BillCraft organizations
  and both sync it, a change from one also reaches the other.
- **Merged and archived contacts:** after a merge with Odoo's **Merge** action, BillCraft continues with the contact that is left. An archived or deleted
  contact is shown and no longer synced. BillCraft never deletes or archives anything.
- **Rights:** the list needs the right to change all contacts (**Creation** under **Contact**), because it shows bank accounts. Confirming a bank
  account needs the right to change bank accounts. The page acts with the rights of the
  person, never with those of the service account.

## Live connection

BillCraft keeps a request open to Odoo for each connected company, and Odoo answers it as soon as an invoice, a bank
transaction or a payment changed. BillCraft then reads the change right away instead of with its next scheduled read.
This needs no settings in Odoo beyond the **BillCraft Connector** group of the service account, and also works with BillCraft's desktop app, because Odoo never calls BillCraft.

It needs version 0.5.0 of the plugin for the open work and the links on the [BillCraft page](#billcraft-page), 0.9.0 for the vendor sync, and 0.4.0 for the rest. BillCraft asks to approve its new requests once after the update.
The plugin's page in BillCraft shows whether the connection works. **BillCraft → Configuration → Routing** shows the same in Odoo.

- **Web server:** a request stays open for up to 25 seconds. Allow at least 40 seconds in the reverse proxy, for example
  `proxy_read_timeout 60s;` in nginx, which is also its default. Odoo's own `limit_time_real` must also be longer. The default is 120 seconds.
- **Workers:** a waiting request occupies one worker process, so only a third of them wait at the same time. With
  `workers = 0`, it is a third of the threads, whose number is `ODOO_MAX_HTTP_THREADS`, by default twice the processor
  cores plus one. The others ask every ten seconds instead, and so do all with one or two workers. The limit applies to
  one database, so set a smaller number if several databases with BillCraft share the workers. To change the number, set the system parameter
  `billcraft.waiting_requests`. `0` turns waiting off for all. No database transaction stays open meanwhile.
- **Stored changes:** Odoo keeps the IDs of changed records until BillCraft has confirmed them. If BillCraft does not
  ask for a week, or more than 10,000 changes are waiting, Odoo drops them. BillCraft reads everything again when it
  returns.
- **First connection:** BillCraft reads everything once more after five minutes, to find what was still being saved.
- **Several BillCrafts:** only one can use the live connection of a company. Another one, for example a copy, shows this
  and continues with its scheduled reads.

## Notify BillCraft about changes

You only need this if the [live connection](#live-connection) does not work, for example because a proxy ends requests
early. While the live connection works, Odoo sends no notifications.


BillCraft reads vendor bills, bank transactions and payments at regular times. That can take an hour for recent
months, and up to a week for old ones. With this optional setting, Odoo tells BillCraft what changed, and
BillCraft reads it right away. It applies to one company, is off by default, and does not depend on the routing
above.

1. In BillCraft, an administrator clicks their name at the bottom of the sidebar, and chooses **New key**. Choose
   the organization of this company, and allow **Notices from the ERP** (the scope `notify`). If you also route
   vendor bills, allow **Add PDFs** (`upload`) as well and use the same key for both. The key stops working
   when this person is no longer an administrator. Before BillCraft 2.17.0, create it under **Settings → Server →
   Automation credentials**.
2. In Odoo, open **BillCraft → Configuration → Routing**, and enter the company, BillCraft's address
   and the credential.
3. Save, select **Check Connection**, and then turn on **Notify BillCraft about changes**.

- **What is sent:** the company, the ID of a changed vendor bill, or the ID of a bank account with the first and
  last changed booking date of a month. It contains no amounts, names or matches. BillCraft reads those with the
  service account.
- **When:** after Odoo has saved the change, in the background, so scheduled actions must run. An unreachable
  BillCraft does not slow down or stop anybody's work. Changes that are made at the same time are combined.
- **After a failure:** Odoo tries again every five minutes, up to five attempts in total. Then BillCraft's
  regular read finds the change. The settings show the time and the problem of the last attempt.
- **What counts:** changes to existing vendor bills, bank transactions and their matches, and payments, credit
  notes and journal entries for a vendor bill. BillCraft ignores vendor bills and bank accounts that it does not
  use.
- **Requirements:** a BillCraft version with the scope `notify`. An older one is reported as a problem, and
  everything else works as before. Odoo must be able to reach BillCraft.

## Not supported

- Receipts. BillCraft neither creates nor finds them.
- Assigning a credit note to a bill without a person.
- Invoice lines, products and split amounts.
- A warning about another bill with the same reference. Odoo shows it on the bill, and BillCraft searches
  for the number before it sends an invoice.

## Upgrade and uninstall

To upgrade the module within Odoo 20, replace the folder, restart Odoo, and upgrade the module in **Apps** or
with `odoo -d <database> -u billcraft_connector --stop-after-init`.
Since version 20.0.1.22.0, the module is an app of its own, and its pages are no longer in the menus of accounting.

There is no supported upgrade from the module for Odoo 18. These steps do not migrate an Odoo 18 database, and
the module has not been tested with one that other tools have migrated. If you migrate one anyway, test it on a
copy, and finish or cancel all pending transfers first.

Version 18.0.1.0.0 did not record which due dates came from BillCraft. If a migration keeps a draft from that
version and its due date is removed in BillCraft, the first update therefore keeps the date in Odoo, because a
person could have entered it. Remove it in Odoo if it is wrong. Once an update has sent a due date, later
removals work as described above.

Uninstalling keeps the bills and attached files, but deletes the values in the **BillCraft** tab, including the
document IDs, the replies saved for each key, the routing settings and the list of uploads.
Send failed uploads before. After a new installation, BillCraft finds the old bills only
by their number. Finish or cancel all pending transfers first.

## Failures

The replies contain only a short reason. Odoo's log has the complete message. If two requests create a bill
for the same document at the same moment, the log also shows a violated constraint
(`account_move_billcraft_document_unique`). This is expected, and one bill remains.

Odoo only logs it when it cannot write an uploaded file. The module reads each original again and reports an
error (500) if it is incomplete. An incomplete file can stay in Odoo's storage and make further attempts fail
until Odoo's daily cleanup has removed it.

## Development

The scripts need Docker, Python 3 and `openssl`:

```bash
dev/test.sh                    # all tests, in a disposable Odoo
dev/start.sh /tmp/odoo.json    # Odoo with synthetic data, for scripts/test-erp-server.py
dev/stop.sh /tmp/odoo.json     # removes its containers, volumes and network
```

`scripts/test-erp-transfer.py` sends invoices from BillCraft itself through the adapter to this ERP. It checks
that a lost reply creates no second draft or file, that BillCraft notices edits and posting, and that changes and uploads
arrive through the live connection. It needs the
built packages and a BillCraft binary with the `package-test` feature:

```bash
python3 scripts/test-erp-transfer.py billcraft/target/release/billcraft dist/plugins-v2 odoo-community /tmp/odoo.json
```
