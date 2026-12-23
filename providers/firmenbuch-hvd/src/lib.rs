use roxmltree::{Document, Node};
use serde_json::{json, Value};

const SOAP: &str = "http://www.w3.org/2003/05/soap-envelope";
const REQ: &str = "ns://firmenbuch.justiz.gv.at/Abfrage/v2/AuszugRequest";
const RES: &str = "ns://firmenbuch.justiz.gv.at/Abfrage/v2/AuszugResponse";
const CAPABILITIES: &str = include_str!("../capabilities.json");

#[cfg(target_arch = "wasm32")]
#[link(wasm_import_module = "billcraft_supplier_v1")]
extern "C" {
    fn https_request(
        name: *const u8,
        name_len: usize,
        body: *const u8,
        body_len: usize,
        output: *mut u8,
        capacity: usize,
    ) -> i32;
}

#[cfg(target_arch = "wasm32")]
#[no_mangle]
pub extern "C" fn alloc(len: usize) -> *mut u8 {
    Box::leak(vec![0; len].into_boxed_slice()).as_mut_ptr()
}

#[cfg(target_arch = "wasm32")]
#[no_mangle]
pub unsafe extern "C" fn invoke(operation: i32, input: *const u8, len: usize) -> u64 {
    let output = match operation {
        0 => CAPABILITIES.as_bytes().to_vec(),
        1 => {
            let result = lookup(std::slice::from_raw_parts(input, len), |body| {
                let name = b"extract";
                let mut output = vec![0; 128 * 1024];
                let length = usize::try_from(https_request(
                    name.as_ptr(),
                    name.len(),
                    body.as_ptr(),
                    body.len(),
                    output.as_mut_ptr(),
                    output.len(),
                ))
                .ok()?;
                if length > output.len() {
                    return None;
                }
                output.truncate(length);
                String::from_utf8(output).ok()
            });
            serde_json::to_vec(&result).expect("serializable evidence")
        }
        _ => b"{}".to_vec(),
    };
    let output = Box::leak(output.into_boxed_slice());
    ((output.as_ptr() as u64) << 32) | output.len() as u64
}

fn result(status: &str, candidates: Vec<Value>) -> Value {
    json!({"status":status,"candidates":candidates,"vat":null,"retry_after_seconds":null})
}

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
        return result("service_error", vec![]);
    };
    let Some((raw, number, retrieved, day)) = request_input(&input) else {
        return result("service_error", vec![]);
    };
    let body = format!(
        r#"<soap:Envelope xmlns:soap="{SOAP}" xmlns:fb="{REQ}"><soap:Body><fb:AUSZUG_V2_REQUEST><fb:FNR>{number}</fb:FNR><fb:STICHTAG>{day}</fb:STICHTAG><fb:UMFANG>Kurzinformation</fb:UMFANG></fb:AUSZUG_V2_REQUEST></soap:Body></soap:Envelope>"#
    );
    let Some(xml) = send(body.as_bytes()) else {
        return result("unavailable", vec![]);
    };
    extract_response(&xml, raw, &number, retrieved, day)
        .unwrap_or_else(|| result("service_error", vec![]))
}

fn fields(node: Node<'_, '_>, name: &str) -> String {
    node.children()
        .filter(|n| n.has_tag_name((RES, name)))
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

fn extract_response(
    xml: &str,
    raw: &str,
    number: &str,
    retrieved: &str,
    day: &str,
) -> Option<Value> {
    let doc = Document::parse_with_options(
        xml,
        roxmltree::ParsingOptions {
            allow_dtd: false,
            nodes_limit: 12_000,
            ..Default::default()
        },
    )
    .ok()?;
    let envelope = doc.root_element();
    if !envelope.has_tag_name((SOAP, "Envelope")) {
        return None;
    }
    let body = envelope
        .children()
        .find(|node| node.has_tag_name((SOAP, "Body")))?;
    let extract = body
        .children()
        .find(|node| node.has_tag_name((RES, "AUSZUG_V2_RESPONSE")))?;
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
        .map(|node| fields(node, "BEZEICHNUNG"))
        .filter(|value| !value.is_empty())
        .collect();
    let addresses: Vec<_> = current("FI_DKZ03")
        .filter_map(|node| {
            let mut street = fields(node, "STELLE");
            if street.is_empty() {
                street = join(
                    &[
                        fields(node, "STRASSE"),
                        fields(node, "HAUSNUMMER"),
                        fields(node, "STIEGE"),
                        fields(node, "TUERNUMMER"),
                    ],
                    " ",
                );
            }
            let postal_code = fields(node, "PLZ");
            let locality = fields(node, "ORT");
            if street.is_empty() || locality.is_empty() {
                return None;
            }
            Some(join(
                &[
                    street,
                    join(&[postal_code, locality], " "),
                    fields(node, "STAAT"),
                ],
                ", ",
            ))
        })
        .collect();
    let record = json!({"source":"Austrian Firmenbuch (BMJ HVD)","jurisdiction":"AT",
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
    Some(result(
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
              <f:FI_DKZ02 f:AUFRECHT="true"><f:BEZEICHNUNG>Example &amp; Co</f:BEZEICHNUNG></f:FI_DKZ02>
              <f:FI_DKZ03 f:AUFRECHT="true"><f:STELLE>Example Lane 12</f:STELLE><f:PLZ>1010</f:PLZ><f:ORT>Wien</f:ORT></f:FI_DKZ03>
              </f:FIRMA></f:AUSZUG_V2_RESPONSE></s:Body></s:Envelope>"#
            ))
        });
        assert_eq!(result["status"], "candidates");
        assert_eq!(
            result["candidates"][0]["observations"][1]["value"],
            "Example & Co"
        );
        assert_eq!(
            result["candidates"][0]["observations"][2]["value"],
            "Example Lane 12, 1010 Wien"
        );
        assert!(result["vat"].is_null());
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
        assert_eq!(
            serde_json::from_str::<Value>(CAPABILITIES).unwrap()["jurisdiction"],
            "AT"
        );
    }
}
