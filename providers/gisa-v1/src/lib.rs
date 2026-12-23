use roxmltree::{Document, Node};
use serde_json::{json, Value};

const DECLARATION: &str = include_str!("../capabilities.json");
const SOURCE: &str = "GISA";
const ENDPOINT: &[u8] = b"trade";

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
        0 => DECLARATION.as_bytes().to_vec(),
        1 => {
            let value = lookup(std::slice::from_raw_parts(input, len), |body| {
                let mut output = vec![0; 128 * 1024];
                let len = https_request(
                    ENDPOINT.as_ptr(),
                    ENDPOINT.len(),
                    body.as_ptr(),
                    body.len(),
                    output.as_mut_ptr(),
                    output.len(),
                );
                output.truncate(
                    usize::try_from(len)
                        .ok()
                        .filter(|len| *len <= output.len())?,
                );
                String::from_utf8(output).ok()
            });
            serde_json::to_vec(&value).expect("serializable evidence")
        }
        _ => b"{}".to_vec(),
    };
    let output = Box::leak(output.into_boxed_slice());
    ((output.as_ptr() as u64) << 32) | output.len() as u64
}

fn result(status: &str, candidates: Vec<Value>) -> Value {
    json!({"status":status,"candidates":candidates,"vat":null,"retry_after_seconds":null})
}

fn lookup(input: &[u8], send: impl FnOnce(&[u8]) -> Option<String>) -> Value {
    fn query(input: &[u8]) -> Option<(Value, String, String)> {
        let input: Value = serde_json::from_slice(input).ok()?;
        let query = &input["query"];
        if query["kind"] != "identifier"
            || query["jurisdiction"] != "AT"
            || query["namespace"] != "gisa"
        {
            return None;
        }
        let number = query["value"].as_str()?;
        if number.is_empty()
            || number.len() > 10
            || !number.bytes().all(|byte| byte.is_ascii_digit())
        {
            return None;
        }
        let holder = query["holder"].as_str()?;
        if holder.trim().is_empty() || holder.len() > 300 || holder.chars().any(char::is_control) {
            return None;
        }
        let holder = holder
            .replace('&', "&amp;")
            .replace('<', "&lt;")
            .replace('>', "&gt;");
        let body = format!(
            "<GewerbeRequest><GISAZahl>{number}</GISAZahl><Name>{holder}</Name></GewerbeRequest>"
        );
        Some((input["retrieved_at"].clone(), number.to_owned(), body))
    }
    let Some((date, number, body)) = query(input) else {
        return result("service_error", vec![]);
    };
    let Some(xml) = send(body.as_bytes()) else {
        return result("unavailable", vec![]);
    };
    evidence(&xml, &number, &date).unwrap_or_else(|| result("service_error", vec![]))
}

fn child<'a, 'input>(node: Node<'a, 'input>, tag: &str) -> Option<Node<'a, 'input>> {
    node.children().find(|element| element.has_tag_name(tag))
}

fn value<'a>(node: Node<'a, '_>, tag: &str) -> &'a str {
    child(node, tag)
        .and_then(|element| element.text())
        .unwrap_or_default()
        .trim()
}

fn join(parts: &[&str], separator: &str) -> String {
    parts
        .iter()
        .copied()
        .filter(|part| !part.is_empty())
        .collect::<Vec<_>>()
        .join(separator)
}

fn evidence(xml: &str, number: &str, date: &Value) -> Option<Value> {
    let document = Document::parse_with_options(
        xml,
        roxmltree::ParsingOptions {
            allow_dtd: false,
            nodes_limit: 4096,
            ..Default::default()
        },
    )
    .ok()?;
    let root = document.root_element();
    if !root.has_tag_name("GewerbeResponse") {
        return None;
    }
    match value(child(root, "Status")?, "Code") {
        "0" => {}
        "1" => return Some(result("inactive", vec![])),
        "2" => return Some(result("no_result", vec![])),
        _ => return None,
    }
    let trade = child(root, "Gewerbe")?;
    let returned = value(trade, "GISAZahl");
    if returned.is_empty()
        || !returned.bytes().all(|byte| byte.is_ascii_digit())
        || returned.trim_start_matches('0') != number.trim_start_matches('0')
    {
        return None;
    }
    let holder = child(trade, "Inhaber")?;
    let (name, fn_number) = if let Some(company) = child(holder, "JurPerson") {
        (
            value(company, "Firmenname").to_owned(),
            value(company, "FBNummer"),
        )
    } else {
        let person = child(holder, "NatPerson")?;
        (
            join(
                &[value(person, "Vorname"), value(person, "Familienname")],
                " ",
            ),
            value(person, "FBNummer"),
        )
    };
    let location = child(trade, "Standort")
        .map(|location| {
            let street = join(
                &[value(location, "Strasse"), value(location, "Hausnummer")],
                " ",
            );
            let town = join(&[value(location, "PLZ"), value(location, "Ort")], " ");
            join(&[&street, &town, value(location, "Staat")], ", ")
        })
        .unwrap_or_default();
    let record = json!({"source":SOURCE,"jurisdiction":"AT","namespace":"gisa","id":returned,"kind":"trade_registration"});
    let registered_holder = (!fn_number.is_empty()).then(|| json!({
        "source":SOURCE,"jurisdiction":"AT","namespace":"firmenbuch","id":fn_number,"kind":"legal_entity"
    }));
    let mut observations = Vec::new();
    // The returned number is equivalent. Keep its registry spelling in the
    // record and its confirmed input spelling for BillCraft's field comparison.
    for (field, field_value) in [
        ("identifier", number),
        ("legal_name", &name),
        ("trade_location", &location),
    ] {
        if !field_value.is_empty() {
            observations.push(json!({"field":field,"value":field_value,"origin":"returned","provenance":record,
                "retrieved_at":date,"effective_from":null,"effective_to":null,"retention":"transient"}));
        }
    }
    Some(result(
        "candidates",
        vec![
            json!({"record":record,"registered_holder":registered_holder,"observations":observations}),
        ],
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exact_query_escapes_xml_and_maps_explicit_holder_link() {
        let input = br#"{"query":{"kind":"identifier","namespace":"gisa","jurisdiction":"AT","value":"000123","holder":"Example & Co"},"retrieved_at":"2026-12-23T12:00:00Z"}"#;
        let result = lookup(input, |body| {
            assert!(std::str::from_utf8(body)
                .unwrap()
                .contains("<Name>Example &amp; Co</Name>"));
            Some(r#"<GewerbeResponse xmlns="urn:example"><Status><Code>0</Code></Status><Gewerbe><GISAZahl>123</GISAZahl><Inhaber><JurPerson><Firmenname>Example &amp; Co</Firmenname><FBNummer>123a</FBNummer></JurPerson></Inhaber><Standort><Ort>Linz</Ort></Standort></Gewerbe></GewerbeResponse>"#.to_owned())
        });
        assert_eq!(result["candidates"][0]["record"]["id"], "123");
        assert_eq!(
            result["candidates"][0]["observations"][0]["value"],
            "000123"
        );
        assert_eq!(result["candidates"][0]["registered_holder"]["id"], "123a");
        assert_eq!(
            result["candidates"][0]["observations"][1]["value"],
            "Example & Co"
        );
    }

    #[test]
    fn distinguishes_no_hit_inactive_and_malformed_response() {
        for (code, expected) in [(1, "inactive"), (2, "no_result")] {
            let xml =
                format!("<GewerbeResponse><Status><Code>{code}</Code></Status></GewerbeResponse>");
            assert_eq!(
                evidence(&xml, "123", &Value::Null).unwrap()["status"],
                expected
            );
        }
        assert!(evidence("<html/>", "123", &Value::Null).is_none());
    }
}
