# Supplier evidence providers

1. In BillCraft, open **Settings → Provider Plugins** and install the package from the built-in
   **BillCraft Plugins** store. You do not need to add a source.
2. Select the organization and open **Organization settings** on the installed provider.
   BillCraft 2.8.0 calls this **Organization activation**.
3. For Firmenbuch HVD, enter your JustizOnline HVD key under **API key** and select
   **Save API key**. Each organization has its own key. BillCraft 2.8.0 does not have this field, so
   [provide the key through the server](#provide-the-firmenbuch-key-through-the-server) instead.
4. Review the requested endpoint, select **Allow transient supplier evidence in invoice review**,
   and then select **Activate**.
   For VIES, follow [its own steps](#vies-vat-check) as well.
5. In invoice review, open **Supplier evidence** in the vendor picker, choose the provider, enter
   the identifier, and select **Look up supplier**.

| Package | Lookup input | Returned evidence |
| --- | --- | --- |
| [GISA v1](src/gisa-v1/manifest.json) | GISA trade number and registered company name or holder surname | Trade number, holder name, trade location and a Firmenbuch holder reference when supplied |
| [Austrian Firmenbuch HVD](src/firmenbuch-hvd/manifest.json) | Firmenbuch number, including the check letter | Official legal name and registered business address from the current short extract |
| [VIES VAT check](src/vies/manifest.json) | VAT number from an EU country or Northern Ireland, with its country prefix | Whether the number is valid, and the name, address or match results that the country supplies |

All three interfaces are free. GISA and Firmenbuch HVD require BillCraft 2.8.0 or later, and VIES requires 2.9.0 or later. Firmenbuch HVD also requires a [JustizOnline IWG grant](https://justizonline.gv.at/jop/web/iwg) for the intended use.

## VIES VAT check

[VIES](https://ec.europa.eu/taxation_customs/vies/) is the European Commission's service for VAT
numbers. It needs no account or key.

### Set up VIES

1. To let VIES issue a request reference, enter your organization's VAT number with its country
   prefix in the settings of your BillCraft organization. VIES may still return a result without one.
2. In **Organization settings** of the provider, choose what BillCraft may send in addition to the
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

In BillCraft 2.8.0, or to keep the key in deployment secrets, configure the following entry in
BillCraft's host-only `BILLCRAFT_SUPPLIER_HTTPS_GRANTS` environment variable and restart BillCraft.
`GET /api/orgs` returns the organization ID. In versions after 2.8.0, a key saved in the settings
takes precedence over this variable.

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

Sources are the [GISA public interface](https://www.bmwet.gv.at/en/Topics/Enterprise/GISA-Austrian-Business-Licence-Information-System/GISA-interface.html),
the [BMJ HVD dataset and reuse terms](https://justizonline.gv.at/jop/web/iwg/terms),
and the [VIES technical information](https://ec.europa.eu/taxation_customs/vies/#/technical-information).
