# Supplier evidence providers

1. In BillCraft, open **Settings → Plugins** (before BillCraft 2.11.0: **Provider Plugins**) and install the package from the built-in
   **BillCraft Plugins** store. You do not need to add a source. From BillCraft 2.10.0, confirm the
   service terms first if the package declares them.
2. Select the organization and choose **Set up** next to the installed provider. Before BillCraft 2.11.0,
   this is **Organization settings**, and in 2.8.0 **Organization activation**.
3. For Firmenbuch HVD, enter your JustizOnline HVD key under **API key** and select
   **Save API key**. Each organization has its own key. You can also
   [provide the key through the server](#provide-the-firmenbuch-key-through-the-server).
4. Review the requested endpoint, select **Allow transient supplier evidence in invoice review**,
   and then select **Activate**. If the provider declares service terms, confirm that they permit
   your setup and use. Each organization accepts them separately, and again after every update.
   See also the sections on [GISA](#gisa-v1), [Firmenbuch HVD](#firmenbuch-hvd) and [VIES](#vies-vat-check).
5. In invoice review, open **Supplier evidence** in the vendor picker, choose the provider, enter
   the identifier, and select **Look up supplier**.

| Package | Lookup input | Returned evidence |
| --- | --- | --- |
| [GISA v1](src/gisa-v1/manifest.json) | GISA trade number and registered company name or holder surname | Trade number, holder name, trade location and a Firmenbuch holder reference when supplied |
| [Austrian Firmenbuch HVD](src/firmenbuch-hvd/manifest.json) | Firmenbuch number, including the check letter, or a company name for a new vendor | Official legal name and registered business address from the current short extract. The name search returns the legal name, seat and Firmenbuch number. |
| [VIES VAT check](src/vies/manifest.json) | VAT number from an EU country or Northern Ireland, with its country prefix | Whether the number is valid, and the name, address or match results that the country supplies |

All three interfaces are free. VIES requires 2.9.0 or later; GISA requires 2.10.0 or later, and Firmenbuch HVD 0.3.0 requires 2.11.0 or later. Firmenbuch HVD also requires an approved JustizOnline application.

## GISA v1

[GISA](https://www.bmwet.gv.at/en/Topics/Enterprise/GISA-Austrian-Business-Licence-Information-System/GISA-interface.html) is
the Austrian business licence register. Its public v1 interface needs no account or key.

- **Input:** enter the GISA number, which has up to 10 digits, and the holder's name. Use the registered
  company name, or only the surname if the holder is a person. GISA tolerates small spelling
  differences and also matches former names, so compare the returned name with the invoice.
- **Returned evidence:** each lookup returns one trade with its number, holder and location. Trades of
  the same holder stay separate records. BillCraft shows a Firmenbuch number only if GISA supplies it.
- **Retention:** BillCraft uses the evidence only for the current review response and does not store it.
- **Inconclusive results:** GISA returns no details if the trade is inactive or fully dormant, or if the
  number and name do not match a record. Neither result says anything about the supplier's identity.
- **Request limit:** GISA allows 100 requests per minute from one IP address, according to section 1.3 of
  the [v1 specification](https://www.bmwet.gv.at/dam/jcr:7b9317cf-f5a6-462d-b441-84492e75c831/GISA%20Schnittstelle%20V1%20bf.pdf) (PDF, in German).
  The provider allows 6 lookups per minute for each organization. All organizations on a server
  share its IP address, and BillCraft does not limit their total.

### GISA terms

The [terms](https://www.bmwet.gv.at/en/Topics/Enterprise/GISA-Austrian-Business-Licence-Information-System/GISA-interface.html)
limit the interface to validating individual persons or businesses. Bulk queries, such as lists of
industries or founders, are outside its purpose. You are responsible for meeting the data protection
obligations that apply to your use. BillCraft shows the terms before a server administrator installs the
package, and again when each organization activates the provider. Confirm that they permit your setup
and use. Every package update asks each organization to accept them again.

## Firmenbuch HVD

The Austrian Ministry of Justice (BMJ) provides this data under its
[reuse terms](https://justizonline.gv.at/jop/web/iwg/terms), last checked on 27 December 2026. This is
a summary. Read the terms before you activate the provider. Version 0.2.0 is the first that shows them.
If you installed an earlier version, update it.

- **Access:** [apply on JustizOnline](https://justizonline.gv.at/jop/web/iwg) for the Firmenbuch HVD
  interface. The approval must cover your organization's intended use. After approval, your API key is in
  your JustizOnline profile under **Informationsweiterverwendung**.
- **Passing on data:** the right of use is not transferable. You may share the data with parent,
  subsidiary and other linked companies, as defined in § 189a Z 6–9 of the Austrian Commercial Code
  (UGB), only if they commit to the terms. Do not pass essentially unchanged raw data to other companies.
- **Reuse:** name the Republic of Austria, represented by the BMJ, as the source. Mark every change or
  addition so that end users can clearly see it. Comply with data protection law.
- **Checks and termination:** the BMJ may ask for free access to check your use, limited to 60 samples
  per calendar year. It may end the use with 30 days' notice for good cause.

### Read the Firmenbuch result

The first line of a result names the source and what was changed. The provider shows the Firmenbuch
number as you entered it and joins the address into one line. It returns a result only if the register
sent the same number, including the check letter.

BillCraft adds the comparison with the invoice, such as **matching** or **conflicting**. It does not come
from the register. The extract applies only to the day of the lookup, so BillCraft shows **inconclusive**
if the invoice has another date. Compare the values yourself then. The result contains no VAT evidence.

If BillCraft shows "The provider could not complete the lookup", the cause can be a rejected API key, an
outage, an unknown number or an unreadable reply. BillCraft shows the same message for each of them.
Check the number and the key first, and then try again later.

### Search a company by name

When you add a vendor, open **Search company register** and enter the company name. Your server sends only
the name to JustizOnline.

- Enter at least three characters, best the distinctive part of the name without the legal form. The register
  finds the text anywhere in a name and ignores upper and lower case, but not other spellings.
- Enter a locality to see only companies whose seat contains these words. The package filters the results itself.
- The list has up to 32 registered companies under their current name. Deleted companies, former names and
  branches are left out.
- After you select a company, BillCraft reads its current extract and fills in the name and the address.

If the search cannot be completed, enter a longer name. A very common one can return more data than BillCraft
accepts. Each search and each selection counts towards the 6 requests per minute.

## VIES VAT check

[VIES](https://ec.europa.eu/taxation_customs/vies/) is the European Commission's service for VAT
numbers. It needs no account or key.

### Set up VIES

1. To let VIES issue a request reference, enter your organization's VAT number with its country
   prefix in the settings of your BillCraft organization. VIES may still return a result without one.
2. In the setup of the provider, choose what BillCraft may send in addition to the
   supplier's VAT number: your own VAT number, and the name, street, postal code, city and company
   type of Spanish suppliers.
3. Read the notice and the [VIES disclaimer](https://ec.europa.eu/taxation_customs/vies/#/disclaimer).
   Confirm that the terms permit your setup and use, and then activate the provider.

If you approve your own VAT number, it must be from an EU country or Northern Ireland. Otherwise
every lookup ends as not checked.

### What each country returns

| Country | Result |
| --- | --- |
| Germany | Validity only |
| Spain | Validity, and whether each submitted detail matches. VIES does not return the registered name or address. |
| Austria, Czechia, Denmark, Finland, France, Italy, Latvia, Netherlands, Sweden | Validity, name and address in a sample of one company per country |
| Other EU countries and Northern Ireland | Validity. The Commission does not publish which of them return a name and address. |

Select **Greece (EL)** for Greek numbers. A number printed with `GR` is sent with `EL`. Northern Irish
numbers start with `XI`. VIES does not support `GB` numbers. For Spain, enter the company type as a VIES
code such as `ES-3`.

### Read the result

- **Date:** a result applies to the date of the lookup, not the invoice date. VIES cannot check a past
  date. BillCraft can show a result again for up to 24 hours, with the original lookup time.
- **Valid:** this confirms the number, not the supplier's name or address. Compare those separately.
  Correct companies can be registered under a slightly different name.
- **Rejected detail in Spain:** this applies only to that detail. The number can still be valid.
- **Confirmed name in Spain:** small spelling differences can still count as a match. In one test, VIES
  confirmed a name with an extra letter. Compare the spelling yourself.
- **Repeated from the request:** VIES returned what BillCraft sent, which confirms nothing.
- **Invalid:** compare the number with the invoice first, because a misread character has the same
  effect. The supplier may also not be registered for trade between EU countries yet.
- **Not checked:** the number does not fit the country's format, or VIES did not accept it or your own
  number. This does not mean that the supplier's number is invalid.
- **Unavailable:** national services can be down or limit requests. BillCraft then pauses lookups for
  that country or for all of VIES, for one minute to one hour.

VIES publishes no request limit but blocks IP addresses for abusive use. The provider therefore allows
6 lookups per minute for each organization and 12 for the server. An organization can check the same
number 3 times in 24 hours.

## Provide the Firmenbuch key through the server

To keep the key in deployment secrets, configure the following entry in
BillCraft's host-only `BILLCRAFT_SUPPLIER_HTTPS_GRANTS` environment variable and restart BillCraft.
`GET /api/orgs` returns the organization ID. A key saved in the settings takes precedence over this
variable.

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

## Evidence

HVD provides company-register evidence. Check VAT UID separately. GISA results describe an
individual trade and its holder. Missing or inactive records are inconclusive for supplier
identity. All providers retain evidence only for the current review response, except that BillCraft can
keep conclusive VIES results in memory for up to 24 hours. It never stores them permanently.

The sources and synthetic tests are in `src/gisa-v1/`, `src/firmenbuch-hvd/` and `src/vies/`. See
[Wasm plugins](README.md#wasm-plugins) for how to add, change, and build a provider.

Sources are the [GISA public interface](https://www.bmwet.gv.at/en/Topics/Enterprise/GISA-Austrian-Business-Licence-Information-System/GISA-interface.html) and its
[v1 specification](https://www.bmwet.gv.at/dam/jcr:7b9317cf-f5a6-462d-b441-84492e75c831/GISA%20Schnittstelle%20V1%20bf.pdf),
the [BMJ HVD dataset and reuse terms](https://justizonline.gv.at/jop/web/iwg/terms),
and the [VIES technical information](https://ec.europa.eu/taxation_customs/vies/#/technical-information).
