# Seven invoice provider plugins

## Intent and scope
Add installable BillCraft invoice collection plugins for netcup, Hornbach Austria,
Bauhaus Austria, go green energy, oekostrom AG, Lidl Connect Austria, and Drei Austria. Austria for the two retailers
was explicitly selected by the user.

## Approach
Use BillCraft's existing Invoice Radar compatible JSON browser step format. Put
one definition per provider directly in `plugins/`, which BillCraft discovers
when this repository is added as a Git source. No application changes are needed.

Alternatives considered: provider-specific application code would duplicate the
existing plugin runner; email collection would not provide the requested website
plugins. The JSON approach is the recommended implementation choice.

## Behavior
Each plugin defines metadata, session checks, browser sign-in, and invoice PDF
collection. Reuse BillCraft's credential autofill and interactive sign-in support.
Use provider-specific authenticated invoice lists and original PDF downloads.
Extract stable document identifiers, invoice dates, and EUR totals where available.
Handle pagination and multiple contracts where the inspected portal requires them.
Do not substitute order confirmations for invoices or invent missing metadata.

Lidl Connect targets the top-up invoices listed in Mein Konto. Drei targets the
invoice copies available through its Kundenzone. Keep these as separate plugins
and inspect each login and collection flow independently.

Provider evidence:
- https://www.lidl-connect.at/faq-category/mein-konto/ confirms top-up invoices in Mein Konto.
- https://www.drei.at/de/hilfe/rechnung/zustellung-der-rechnung/wie-erhalte-ich-rechnungskopie.html documents invoice copies through drei.at/rechnung.

## Constraints and validation
Inspect public portal pages and available source evidence before writing selectors
or API requests. Do not assume undocumented authenticated routes or response shapes.
Validate the JSON structure and embedded extraction logic with appropriate fixtures.
Record each provider's validation status honestly: schema/fixture checks alone do
not establish that an authenticated collection succeeds. If private pages are
needed to finish a flow, request browser sign-in and continue once available.

## Delivery
Include installation instructions and provider-specific requirements in README.md.
Keep the existing uncommitted changes in the BillCraft application untouched.
Do not publish or push the repository as part of this request.
