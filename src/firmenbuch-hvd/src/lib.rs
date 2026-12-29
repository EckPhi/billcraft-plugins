use billcraft_guest::supplier::outcome;
use roxmltree::{Document, Node};
use serde_json::{json, Value};

const SOAP: &str = "http://www.w3.org/2003/05/soap-envelope";
const REQ: &str = "ns://firmenbuch.justiz.gv.at/Abfrage/v2/AuszugRequest";
const RES: &str = "ns://firmenbuch.justiz.gv.at/Abfrage/v2/AuszugResponse";
const SEARCH_REQ: &str = "ns://firmenbuch.justiz.gv.at/Abfrage/SucheFirmaRequest";
const SEARCH_RES: &str = "ns://firmenbuch.justiz.gv.at/Abfrage/SucheFirmaResponse";
/// BillCraft accepts no more companies in one result.
const MAX_COMPANIES: usize = 32;
/// The reuse terms require this credit, and a visible note of every change or addition.
/// BillCraft shows the source above each record.
const SOURCE: &str = "Republic of Austria, represented by the Ministry of Justice (BMJ), \
    Firmenbuch HVD. Changed: number format, address joined into one line. \
    Comparison added by BillCraft";
const SEARCH_SOURCE: &str = "Republic of Austria, represented by the Ministry of Justice (BMJ), \
    Firmenbuch HVD. Changed: number format, name joined into one line, only registered companies";

billcraft_guest::supplier!(include_str!("../manifest.json"), |input| lookup(
    input,
    |body| billcraft_guest::supplier::https_request("extract", body)
));

fn normalized_fn(value: &str) -> Option<String> {
    let compact: String = value
        .chars()
        .filter(|ch| !ch.is_ascii_whitespace())
        .collect();
    let compact = compact.to_ascii_lowercase();
    let number = compact.strip_prefix("fn").unwrap_or(&compact);
    let (letter, digits) = number.as_bytes().split_last()?;
    if !letter.is_ascii_lowercase()
        || !(1..=6).contains(&digits.len())
        || !digits.iter().all(u8::is_ascii_digit)
    {
        return None;
    }
    let number = number.trim_start_matches('0');
    (number.len() >= 2).then(|| number.to_owned())
}

fn request_input(input: &Value) -> Option<(&str, String, &str, &str)> {
    let query = &input["query"];
    if query["kind"] != "identifier"
        || query["jurisdiction"] != "AT"
        || query["namespace"] != "firmenbuch"
    {
        return None;
    }
    let raw = query["value"].as_str()?;
    let number = normalized_fn(raw)?;
    let timestamp = input["retrieved_at"].as_str()?;
    let day = timestamp.get(..10)?;
    let valid = day.bytes().enumerate().all(|(i, b)| {
        if i == 4 || i == 7 {
            b == b'-'
        } else {
            b.is_ascii_digit()
        }
    });
    valid.then_some((raw, number, timestamp, day))
}

fn lookup(input: &[u8], send: impl FnOnce(&[u8]) -> Option<String>) -> Value {
    let Ok(input) = serde_json::from_slice::<Value>(input) else {
        return outcome("service_error", vec![]);
    };
    if input["query"]["kind"] == "name_location" {
        return search(&input, send);
    }
    let Some((raw, number, retrieved, day)) = request_input(&input) else {
        return outcome("service_error", vec![]);
    };
    let body = format!(
        r#"<soap:Envelope xmlns:soap="{SOAP}" xmlns:fb="{REQ}"><soap:Body><fb:AUSZUG_V2_REQUEST><fb:FNR>{number}</fb:FNR><fb:STICHTAG>{day}</fb:STICHTAG><fb:UMFANG>Kurzinformation</fb:UMFANG></fb:AUSZUG_V2_REQUEST></soap:Body></soap:Envelope>"#
    );
    let Some(xml) = send(body.as_bytes()) else {
        return outcome("unavailable", vec![]);
    };
    extract_response(&xml, raw, &number, retrieved, day)
        .unwrap_or_else(|| outcome("service_error", vec![]))
}

/// Finds registered companies with the name, or a part of it, in their current name.
fn search(input: &Value, send: impl FnOnce(&[u8]) -> Option<String>) -> Value {
    let query = &input["query"];
    let (Some(name), Some(locality), Some(retrieved)) = (
        query["name"].as_str(),
        query["locality"].as_str(),
        input["retrieved_at"].as_str(),
    ) else {
        return outcome("service_error", vec![]);
    };
    if query["jurisdiction"] != "AT" {
        return outcome("service_error", vec![]);
    }
    // The register finds a part of a name without a wildcard. It accepts one, or a shorter name,
    // only together with a legal form or a place number.
    let name = name.trim_matches(|c: char| c == '*' || c.is_whitespace());
    if name.chars().count() < 3 || name.contains('*') {
        return outcome("not_checked", vec![]);
    }
    let name = name
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;");
    // The phonetic search finds many more companies, and BillCraft rejects a reply above 128 KiB.
    // Search area 1 has the current names of registered companies and the last names of deleted ones.
    let body = format!(
        r#"<soap:Envelope xmlns:soap="{SOAP}" xmlns:fb="{SEARCH_REQ}"><soap:Body><fb:SUCHEFIRMAREQUEST><fb:FIRMENWORTLAUT>{name}</fb:FIRMENWORTLAUT><fb:EXAKTESUCHE>true</fb:EXAKTESUCHE><fb:SUCHBEREICH>1</fb:SUCHBEREICH><fb:GERICHT></fb:GERICHT><fb:RECHTSFORM></fb:RECHTSFORM><fb:RECHTSEIGENSCHAFT></fb:RECHTSEIGENSCHAFT><fb:ORTNR></fb:ORTNR></fb:SUCHEFIRMAREQUEST></soap:Body></soap:Envelope>"#
    );
    let Some(xml) = send(body.as_bytes()) else {
        return outcome("unavailable", vec![]);
    };
    search_response(&xml, locality, retrieved).unwrap_or_else(|| outcome("service_error", vec![]))
}

fn search_response(xml: &str, locality: &str, retrieved: &str) -> Option<Value> {
    let doc = parse(xml)?;
    let found = response(&doc, (SEARCH_RES, "SUCHEFIRMARESPONSE"))?;
    // The register can narrow a search only by the number of a place, so compare the seat here.
    // People may enter a postal code, which the seat does not have.
    let place = locality.trim();
    let place = match place.trim_start_matches(|c: char| c.is_ascii_digit() || c.is_whitespace()) {
        "" => place,
        name => name,
    }
    .to_lowercase();
    let mut candidates = vec![];
    let (mut deleted, mut more) = (false, false);
    for company in found
        .children()
        .filter(|node| node.has_tag_name((SEARCH_RES, "ERGEBNIS")))
    {
        let value = |name| one_line(&fields(company, SEARCH_RES, name));
        let seat = value("SITZ");
        if !has_words(&seat, &place) {
            continue;
        }
        // Only registered companies under their current name have no status.
        let status = value("STATUS");
        if !status.is_empty() {
            deleted |= status == "gelöscht";
            continue;
        }
        if candidates.len() == MAX_COMPANIES {
            more = true;
            break;
        }
        let number = normalized_fn(&value("FNR"))?;
        let name = Some(value("NAME")).filter(|name| !name.is_empty())?;
        let record = json!({"source":SEARCH_SOURCE,"jurisdiction":"AT",
            "namespace":"firmenbuch","id":number,"kind":"legal_entity"});
        let observations: Vec<_> = [("legal_name", name), ("registered_office", seat)]
            .into_iter()
            .filter(|(_, value)| !value.is_empty())
            .map(|(field, value)| {
                json!({"field":field,"value":value,"origin":"returned","provenance":record,
                "retrieved_at":retrieved,"effective_from":null,"effective_to":null,
                "retention":"transient"})
            })
            .collect();
        candidates.push(json!({"record":record,"observations":observations}));
    }
    let status = match candidates.len() {
        0 if deleted => "inactive",
        0 => "no_result",
        1 => "candidates",
        _ => "ambiguous",
    };
    let mut result = outcome(status, candidates);
    result["more"] = more.into();
    Some(result)
}

fn one_line(value: &str) -> String {
    value.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// Whether the text has the words in this order, so that Wien does not find Wiener Neustadt.
fn has_words(text: &str, words: &str) -> bool {
    let split = |value: &str| -> Vec<String> {
        value
            .to_lowercase()
            .split(|c: char| !c.is_alphanumeric())
            .filter(|word| !word.is_empty())
            .map(str::to_owned)
            .collect()
    };
    let words = split(words);
    words.is_empty() || split(text).windows(words.len()).any(|part| part == words)
}

/// Joins repeated elements with spaces.
fn fields(node: Node<'_, '_>, namespace: &str, name: &str) -> String {
    node.children()
        .filter(|n| n.has_tag_name((namespace, name)))
        .filter_map(|n| n.text())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}

fn join(parts: &[String], separator: &str) -> String {
    parts
        .iter()
        .filter(|part| !part.is_empty())
        .map(String::as_str)
        .collect::<Vec<_>>()
        .join(separator)
}

fn parse(xml: &str) -> Option<Document<'_>> {
    Document::parse_with_options(
        xml,
        roxmltree::ParsingOptions {
            allow_dtd: false,
            nodes_limit: 12_000,
            ..Default::default()
        },
    )
    .ok()
}

fn response<'a, 'input>(doc: &'a Document<'input>, name: (&str, &str)) -> Option<Node<'a, 'input>> {
    let envelope = doc.root_element();
    if !envelope.has_tag_name((SOAP, "Envelope")) {
        return None;
    }
    let body = envelope
        .children()
        .find(|node| node.has_tag_name((SOAP, "Body")))?;
    body.children().find(|node| node.has_tag_name(name))
}

fn extract_response(
    xml: &str,
    raw: &str,
    number: &str,
    retrieved: &str,
    day: &str,
) -> Option<Value> {
    let doc = parse(xml)?;
    let extract = response(&doc, (RES, "AUSZUG_V2_RESPONSE"))?;
    let actual = normalized_fn(extract.attribute((RES, "FNR"))?)?;
    if actual != number || extract.attribute((RES, "STICHTAG"))? != day {
        return None;
    }
    let company = extract
        .children()
        .find(|node| node.has_tag_name((RES, "FIRMA")))?;
    let current = |element| {
        company.children().filter(move |node| {
            node.has_tag_name((RES, element))
                && matches!(node.attribute((RES, "AUFRECHT")), Some("1" | "true"))
        })
    };
    let names: Vec<_> = current("FI_DKZ02")
        .map(|node| fields(node, RES, "BEZEICHNUNG"))
        .filter(|value| !value.is_empty())
        .collect();
    let addresses: Vec<_> = current("FI_DKZ03")
        .filter_map(|node| {
            let mut street = fields(node, RES, "STELLE");
            if street.is_empty() {
                street = join(
                    &[
                        fields(node, RES, "STRASSE"),
                        fields(node, RES, "HAUSNUMMER"),
                        fields(node, RES, "STIEGE"),
                        fields(node, RES, "TUERNUMMER"),
                    ],
                    " ",
                );
            }
            let postal_code = fields(node, RES, "PLZ");
            let locality = fields(node, RES, "ORT");
            if street.is_empty() || locality.is_empty() {
                return None;
            }
            Some(join(
                &[
                    street,
                    join(&[postal_code, locality], " "),
                    fields(node, RES, "STAAT"),
                ],
                ", ",
            ))
        })
        .collect();
    let record = json!({"source":SOURCE,"jurisdiction":"AT",
        "namespace":"firmenbuch","id":actual,"kind":"legal_entity"});
    let observation = |field, value: &str| {
        json!({"field":field,"value":value,
        "origin":"returned","provenance":record,"retrieved_at":retrieved,
        "effective_from":day,"effective_to":day,"retention":"transient"})
    };
    // Use the confirmed identifier's formatting only after comparing the returned FN.
    let mut observations = vec![observation("identifier", raw)];
    if let [name] = names.as_slice() {
        observations.push(observation("legal_name", name));
    }
    if let [address] = addresses.as_slice() {
        observations.push(observation("registered_office", address));
    }
    Some(outcome(
        "candidates",
        vec![json!({"record":record,"observations":observations})],
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exact_fn_lookup_maps_current_company_only() {
        let input = br#"{"query":{"kind":"identifier","namespace":"firmenbuch","jurisdiction":"AT","value":"FN 012345 a"},"retrieved_at":"2026-12-23T12:00:00Z"}"#;
        let result = lookup(input, |body| {
            assert!(std::str::from_utf8(body)
                .unwrap()
                .contains("<fb:FNR>12345a</fb:FNR>"));
            Some(format!(
                r#"<s:Envelope xmlns:s="{SOAP}" xmlns:f="{RES}">
              <s:Body><f:AUSZUG_V2_RESPONSE f:FNR="12345 a" f:STICHTAG="2026-12-23"><f:FIRMA>
              <f:FI_DKZ02 f:AUFRECHT="false"><f:BEZEICHNUNG>Former Name</f:BEZEICHNUNG></f:FI_DKZ02>
              <f:FI_DKZ02 f:AUFRECHT="true"><f:BEZEICHNUNG> Example  &amp; Co </f:BEZEICHNUNG></f:FI_DKZ02>
              <f:FI_DKZ03 f:AUFRECHT="true"><f:STELLE>Example Lane 12</f:STELLE><f:PLZ>1010</f:PLZ><f:ORT>Wien</f:ORT></f:FI_DKZ03>
              </f:FIRMA></f:AUSZUG_V2_RESPONSE></s:Body></s:Envelope>"#
            ))
        });
        assert_eq!(result["status"], "candidates");
        assert_eq!(
            result["candidates"][0]["observations"][1]["value"],
            "Example  & Co"
        );
        assert_eq!(
            result["candidates"][0]["observations"][2]["value"],
            "Example Lane 12, 1010 Wien"
        );
        let candidate = &result["candidates"][0];
        let source = candidate["record"]["source"].as_str().unwrap();
        assert!(source.contains("Republic of Austria, represented by the Ministry of Justice"));
        assert!(source.contains("Changed: number format, address joined into one line."));
        for observation in candidate["observations"].as_array().unwrap() {
            assert_eq!(observation["provenance"], candidate["record"]);
        }
        assert!(result["vat"].is_null());
    }

    fn found(name: &str, locality: &str, results: &str) -> (Value, String) {
        let input = json!({"query": {"kind": "name_location", "jurisdiction": "AT", "name": name,
            "locality": locality}, "retrieved_at": "2026-12-23T12:00:00Z"});
        let mut request = String::new();
        let result = lookup(input.to_string().as_bytes(), |body| {
            request = String::from_utf8(body.to_vec()).unwrap();
            Some(format!(
                r#"<s:Envelope xmlns:s="{SOAP}" xmlns:f="{SEARCH_RES}"><s:Body>
                <f:SUCHEFIRMARESPONSE>{results}</f:SUCHEFIRMARESPONSE></s:Body></s:Envelope>"#
            ))
        });
        (result, request)
    }

    fn row(number: &str, status: &str, name: &str, seat: &str) -> String {
        format!(
            "<f:ERGEBNIS><f:FNR>{number}</f:FNR><f:STATUS>{status}</f:STATUS><f:NAME>{name}</f:NAME>\
             <f:SITZ>{seat}</f:SITZ><f:RECHTSFORM><f:CODE>GES</f:CODE></f:RECHTSFORM></f:ERGEBNIS>"
        )
    }

    fn listed(result: &Value) -> Vec<(&str, &str, &str)> {
        let candidates = result["candidates"].as_array().unwrap().iter();
        candidates
            .map(|candidate| {
                let value = |index: usize| {
                    candidate["observations"][index]["value"]
                        .as_str()
                        .unwrap_or("")
                };
                (
                    candidate["record"]["id"].as_str().unwrap(),
                    value(0),
                    value(1),
                )
            })
            .collect()
    }

    #[test]
    fn search_lists_registered_companies() {
        let results = [
            row(
                "012345 a",
                "",
                "Example &amp; Co</f:NAME><f:NAME>GmbH",
                "Wien",
            ),
            row("23456b", "gelöscht", "Example Alt GmbH", "Wien"),
            row("34567c", "historisch", "Example Former GmbH", "Wien"),
            row("45678d", "", "Example\n  Zwei OG", "Klosterneuburg"),
        ]
        .concat();
        let (result, request) = found(" *Example & <Co>* ", "", &results);
        assert!(request.contains("<fb:FIRMENWORTLAUT>Example &amp; &lt;Co&gt;</fb:FIRMENWORTLAUT>"));
        assert_eq!(result["status"], "ambiguous");
        assert_eq!(result["more"], false);
        assert_eq!(
            listed(&result),
            [
                ("12345a", "Example & Co GmbH", "Wien"),
                ("45678d", "Example Zwei OG", "Klosterneuburg")
            ]
        );
        for candidate in result["candidates"].as_array().unwrap() {
            assert_eq!(candidate["record"]["source"], SEARCH_SOURCE);
            assert_eq!(
                candidate["observations"][0]["provenance"],
                candidate["record"]
            );
        }
        for place in ["wien", "1010 Wien"] {
            let (result, _) = found("Example", place, &results);
            assert_eq!(result["status"], "candidates", "{place}");
            assert_eq!(
                listed(&result),
                [("12345a", "Example & Co GmbH", "Wien")],
                "{place}"
            );
        }
    }

    #[test]
    fn search_compares_whole_words_of_the_seat() {
        for (place, seat, expected) in [
            ("1010 Wien", "Wien", true),
            ("Wien", "Wiener Neustadt", false),
            ("wiener  neustadt", "Wiener Neustadt", true),
            ("Neustadt", "Wiener Neustadt", true),
            ("ST. PÖLTEN", "St.Pölten", true),
            ("Linz", "Leonding", false),
            ("4020", "Linz", false),
            ("", "Linz", true),
        ] {
            let (result, _) = found("Example", place, &row("12345a", "", "Example", seat));
            let status = if expected { "candidates" } else { "no_result" };
            assert_eq!(result["status"], status, "{place} in {seat}");
        }
    }

    #[test]
    fn search_without_registered_companies_says_why() {
        let deleted = row("12345a", "gelöscht", "Example", "Wien");
        for (results, locality, status) in [
            ("", "", "no_result"),
            (&deleted, "", "inactive"),
            (&deleted, "Linz", "no_result"),
            (
                &row("12345a", "historisch", "Example", "Wien"),
                "",
                "no_result",
            ),
        ] {
            let (result, _) = found("Example", locality, results);
            assert_eq!(result["status"], status);
            assert_eq!(listed(&result), []);
        }
    }

    #[test]
    fn search_returns_at_most_32_companies() {
        let rows = |count: usize| -> String {
            (0..count)
                .map(|number| row(&format!("{}a", number + 10), "", "Example", "Wien"))
                .collect()
        };
        for (count, more) in [(32, false), (33, true)] {
            let (result, _) = found("Example", "", &rows(count));
            assert_eq!(listed(&result).len(), 32);
            assert_eq!(result["more"], more);
        }
        // Results in another place do not count.
        let results = rows(32) + &row("99999z", "", "Example", "Linz");
        assert_eq!(found("Example", "Wien", &results).0["more"], false);
    }

    #[test]
    fn search_rejects_what_the_register_cannot_answer() {
        for name in ["", "**", "ab", "ab*", "Exa*ple"] {
            let input = json!({"query": {"kind": "name_location", "jurisdiction": "AT", "name": name,
                "locality": ""}, "retrieved_at": "2026-12-23T12:00:00Z"});
            let result = lookup(input.to_string().as_bytes(), |_| panic!("sent {name}"));
            assert_eq!(result["status"], "not_checked", "{name}");
        }
        for results in [
            row("", "", "Example", "Wien"),
            row("12345a", "", "", "Wien"),
        ] {
            assert_eq!(found("Example", "", &results).0["status"], "service_error");
        }
        let fault =
            format!(r#"<s:Envelope xmlns:s="{SOAP}"><s:Body><s:Fault/></s:Body></s:Envelope>"#);
        for reply in [fault.as_str(), "<html/>", ""] {
            assert!(search_response(reply, "", "").is_none());
        }
    }

    #[test]
    fn country_only_entry_is_not_a_registered_address() {
        let reply = format!(
            r#"<s:Envelope xmlns:s="{SOAP}" xmlns:f="{RES}"><s:Body>
            <f:AUSZUG_V2_RESPONSE f:FNR="12345a" f:STICHTAG="2026-12-23"><f:FIRMA>
            <f:FI_DKZ03 f:AUFRECHT="true"><f:STAAT>AUT</f:STAAT></f:FI_DKZ03>
            </f:FIRMA></f:AUSZUG_V2_RESPONSE></s:Body></s:Envelope>"#
        );
        let data = extract_response(
            &reply,
            "12345a",
            "12345a",
            "2026-12-23T12:00:00Z",
            "2026-12-23",
        )
        .unwrap();
        let fields = data["candidates"][0]["observations"].as_array().unwrap();
        assert_eq!(fields.len(), 1);
        assert_eq!(fields[0]["field"], "identifier");
    }

    #[test]
    fn rejects_invalid_number_and_wrong_record() {
        assert!(normalized_fn("123<script>").is_none());
        let reply = format!(
            r#"<s:Envelope xmlns:s="{SOAP}" xmlns:f="{RES}">
         <s:Body><f:AUSZUG_V2_RESPONSE f:FNR="12345a" f:STICHTAG="2026-12-23"/></s:Body></s:Envelope>"#
        );
        assert!(extract_response(&reply, "12346a", "12346a", "", "2026-12-23").is_none());
        assert!(extract_response("<html/>", "12345a", "12345a", "", "2026-12-23").is_none());
    }
}
