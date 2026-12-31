//! For exporters that include this file as a module. It is not part of `billcraft-guest`, because a
//! change there gives every plugin a new version.
use billcraft_guest::exporter::text;
use serde_json::Value;

/// Returns the credit for a vendor name from a company register, for a free text field of the
/// service. BillCraft sends the source since 2.14.0, and only for such names.
pub fn vendor_credit(doc: &Value) -> Option<String> {
    let source = doc["vendorSource"].as_object()?;
    let field = |key: &str| source.get(key).map(text).unwrap_or_default();
    let changed = if source.get("nameChanged") == Some(&Value::Bool(true)) {
        " The name was changed in BillCraft."
    } else {
        ""
    };
    Some(format!(
        "Source of the name \"{}\": {} ({} {}, looked up on {}).{changed}",
        text(&doc["vendor"]),
        field("source"),
        field("namespace"),
        field("id"),
        // The date of the timestamp.
        field("retrievedAt").get(..10).unwrap_or_default(),
    ))
}
