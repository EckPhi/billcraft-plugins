//! For exporters that include this file as a module, like `vendor_credit.rs`.
use billcraft_guest::exporter::{self, shortened, text, Failure, Reply};
use serde_json::{json, Value};

/// The export reference, and what the delivery left out.
pub type Delivery = Result<(String, Option<String>), Failure>;

/// The names of the tags that the invoice has in BillCraft.
pub fn tag_names(doc: &Value) -> Vec<&str> {
    let tags = doc["classification"]["tags"].as_array();
    tags.into_iter()
        .flatten()
        .map(|tag| text(&tag["name"]))
        .filter(|name| !name.is_empty())
        .collect()
}

/// Says which tags the service did not get. BillCraft shows it with the completed export.
pub fn note(missing: &[&str], reason: &str) -> Option<String> {
    let tags = match missing {
        [] => return None,
        [_] => "tag",
        _ => "tags",
    };
    // BillCraft cuts long notes, and the reason must stay.
    let mut names: Vec<_> = missing
        .iter()
        .take(5)
        .map(|name| shortened(name, 60))
        .collect();
    if missing.len() > names.len() {
        names.push(format!("and {} more", missing.len() - names.len()));
    }
    Some(format!(
        "Sent without the {tags} {}. {reason}",
        names.join(", ")
    ))
}

/// Like `exporter::run`, for a delivery that can have a note. BillCraft reads notes since 2.15.0.
pub fn run(
    operation: i32,
    input: &[u8],
    test: impl FnOnce() -> Reply,
    deliver: impl FnOnce(&Value) -> Delivery,
) -> Vec<u8> {
    let mut note = None;
    let reply = exporter::run(operation, input, test, |input| {
        let (reference, left_out) = deliver(input)?;
        note = left_out;
        Ok(reference)
    });
    let Some(note) = note else { return reply };
    let mut reply: Value = serde_json::from_slice(&reply).unwrap();
    reply["note"] = json!(note);
    serde_json::to_vec(&reply).unwrap()
}
