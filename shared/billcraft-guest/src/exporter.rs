//! Exporter ABI 1.
use serde_json::{json, Value};

/// The export reference, or why the export failed.
pub type Reply = Result<String, Failure>;

const PARTIAL_DELIVERY: &str = "partial_delivery";

/// A failed export. Text converts to a failure without a code, and BillCraft then works out from
/// the requests whether the recipient may have a record.
#[derive(Clone, Debug, PartialEq)]
pub struct Failure {
    message: String,
    code: Option<String>,
    reference: Option<String>,
}

impl<T: Into<String>> From<T> for Failure {
    fn from(message: T) -> Self {
        Self {
            message: message.into(),
            code: None,
            reference: None,
        }
    }
}

impl Failure {
    pub fn new(code: &str, message: impl Into<String>) -> Self {
        Self {
            code: Some(code.into()),
            ..message.into().into()
        }
    }

    /// The service answered with an unexpected status. A 2xx status gets no code, because the
    /// service accepted the request and may have created a record.
    pub fn rejected(status: u64, message: impl Into<String>) -> Self {
        match status {
            200..=299 => message.into().into(),
            _ => Self::new(status_code(status), message),
        }
    }

    /// The recipient already has the record `reference`, but it is incomplete.
    pub fn partial_delivery(message: impl Into<String>, reference: &str) -> Self {
        Self {
            reference: Some(reference.into()),
            ..Self::new(PARTIAL_DELIVERY, message)
        }
    }

    /// For a request that never leaves a record, such as a temporary upload: replaces
    /// `partial_delivery` with `temporary_failure`.
    pub fn without_record(self) -> Self {
        if self.code.as_deref() == Some(PARTIAL_DELIVERY) {
            Self::new("temporary_failure", self.message)
        } else {
            self
        }
    }

    pub fn message(&self) -> &str {
        &self.message
    }

    fn into_json(self) -> Value {
        let mut reply = json!({"error": self.message});
        if let Some(code) = self.code {
            reply["code"] = code.into();
        }
        if let Some(reference) = self.reference {
            reply["reference"] = reference.into();
        }
        reply
    }
}

/// Maps an HTTP status to a failure code, like `status_code` in BillCraft's `exporters/src/lib.rs`.
/// A service can answer 500 after it saved the document, and a gateway can lose the answer (502, 504,
/// 524), so the document may have arrived. With 503 the service usually did not start.
fn status_code(status: u64) -> &'static str {
    match status {
        401 | 403 | 407 => "authentication_failed",
        300..=399 | 404 | 405 | 410 => "invalid_configuration",
        429 => "rate_limited",
        500 | 502 | 504 | 524 => PARTIAL_DELIVERY,
        503 => "service_unavailable",
        408 | 425 | 501..=599 => "temporary_failure",
        _ => "permanent_failure",
    }
}

/// Exports the Wasm entry points of an exporter.
///
/// `$test` is a `fn() -> Reply` that checks the connection. `$deliver` is a
/// `fn(&Value) -> Reply` that gets the operation input with `settings` and `documents`.
#[macro_export]
macro_rules! exporter {
    ($test:expr, $deliver:expr) => {
        $crate::entry_points!(|operation, input: &[u8]| $crate::exporter::run(
            operation, input, $test, $deliver
        ));
    };
}

#[doc(hidden)]
pub fn run(
    operation: i32,
    input: &[u8],
    test: impl FnOnce() -> Reply,
    deliver: impl FnOnce(&Value) -> Reply,
) -> Vec<u8> {
    let result = serde_json::from_slice(input)
        .map_err(|_| Failure::from("Invalid exporter input"))
        .and_then(|input| match operation {
            0 => Ok("Valid".into()),
            1 => test(),
            _ => deliver(&input),
        });
    let reply = match result {
        Ok(reference) => json!({"reference": reference}),
        Err(failure) => failure.into_json(),
    };
    serde_json::to_vec(&reply).unwrap()
}

/// Returns the first document and its invoice ID, or its document ID if it has none.
pub fn document(input: &Value) -> (&Value, &str) {
    let doc = &input["documents"][0];
    let id = doc["invoiceId"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| text(&doc["id"]));
    (doc, id)
}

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

/// Sends a request to an endpoint declared in the manifest's `hostCapability`.
pub fn http(endpoint: &str, body: Value, multipart: Value) -> Result<Value, Failure> {
    exchange(json!({"op":"http", "endpoint":endpoint, "json":body, "multipart":multipart}))
}

/// Sends any request that the manifest's `hostCapability` permits. A failure keeps the host's code.
pub fn exchange(request: Value) -> Result<Value, Failure> {
    let reply = host_call(&serde_json::to_vec(&request).unwrap())?;
    let result: Value =
        serde_json::from_slice(&reply).map_err(|_| "Invalid exporter host response")?;
    if let Some(error) = result["error"].as_str() {
        return Err(Failure {
            code: result["code"].as_str().map(Into::into),
            ..error.into()
        });
    }
    Ok(result)
}

pub fn text(value: &Value) -> &str {
    value.as_str().unwrap_or_default()
}

pub fn status(response: &Value) -> u64 {
    response["status"].as_u64().unwrap_or_default()
}

pub fn shortened(value: &str, length: usize) -> String {
    value.chars().take(length).collect()
}

pub fn response_json(response: &Value) -> Value {
    serde_json::from_str(text(&response["text"])).unwrap_or(Value::Null)
}

/// Describes a multipart upload of the original PDF in the field `file`.
pub fn attachment(filename: &Value) -> Value {
    json!({"field": "file", "filename": filename})
}

#[cfg(target_arch = "wasm32")]
fn host_call(input: &[u8]) -> Result<Vec<u8>, String> {
    #[link(wasm_import_module = "billcraft_exporter_v1")]
    extern "C" {
        fn call(ptr: *const u8, len: usize, out: *mut u8, capacity: usize) -> i32;
    }

    let mut output = vec![0u8; 2 * 1024 * 1024];
    let len = unsafe {
        call(
            input.as_ptr(),
            input.len(),
            output.as_mut_ptr(),
            output.len(),
        )
    };
    let len = usize::try_from(len)
        .ok()
        .filter(|len| *len <= output.len())
        .ok_or("Exporter host returned an invalid response")?;
    output.truncate(len);
    Ok(output)
}

#[cfg(not(target_arch = "wasm32"))]
use testing::host_call;

/// Replaces the BillCraft host in native unit tests.
#[cfg(not(target_arch = "wasm32"))]
pub mod testing {
    use super::*;
    use std::{cell::RefCell, collections::VecDeque};

    thread_local! {
        static HOST: RefCell<(VecDeque<Value>, Vec<Value>)> = RefCell::default();
    }

    /// Runs `action`, answers its host calls with `replies` in order, and returns its result
    /// with the requests it made. Panics if a reply is missing or left over.
    pub fn with_host<T>(
        replies: impl IntoIterator<Item = Value>,
        action: impl FnOnce() -> T,
    ) -> (T, Vec<Value>) {
        HOST.set((replies.into_iter().collect(), vec![]));
        let result = action();
        let (unused, requests) = HOST.take();
        assert!(unused.is_empty(), "Unused host replies: {unused:?}");
        (result, requests)
    }

    pub(super) fn host_call(input: &[u8]) -> Result<Vec<u8>, String> {
        let request: Value = serde_json::from_slice(input).unwrap();
        HOST.with_borrow_mut(|(replies, requests)| {
            let reply = replies
                .pop_front()
                .unwrap_or_else(|| panic!("Unexpected host call: {request}"));
            requests.push(request);
            Ok(serde_json::to_vec(&reply).unwrap())
        })
    }
}

#[cfg(test)]
mod tests {
    use super::{testing::with_host, *};

    fn reply(operation: i32, input: &[u8]) -> Value {
        let output = run(
            operation,
            input,
            || Err("tested".into()),
            |input| Ok(document(input).1.into()),
        );
        serde_json::from_slice(&output).unwrap()
    }

    #[test]
    fn dispatches_operations() {
        let input = br#"{"settings":{},"documents":[{"id":"d1","invoiceId":"INV-1"}]}"#;
        assert_eq!(reply(0, input), json!({"reference": "Valid"}));
        assert_eq!(reply(1, input), json!({"error": "tested"}));
        assert_eq!(reply(2, input), json!({"reference": "INV-1"}));
        assert_eq!(reply(2, b"{"), json!({"error": "Invalid exporter input"}));
    }

    #[test]
    fn falls_back_to_the_document_id() {
        for doc in [json!({"id": "d1"}), json!({"id": "d1", "invoiceId": ""})] {
            assert_eq!(document(&json!({"documents": [doc]})).1, "d1");
        }
    }

    #[test]
    fn host_errors_become_export_errors() {
        for (reply, expected) in [
            (json!({"error": "denied"}), Failure::from("denied")),
            (
                json!({"error": "down", "code": "service_unavailable"}),
                Failure::new("service_unavailable", "down"),
            ),
            (
                json!({"error": "new", "code": "added_later"}),
                Failure::new("added_later", "new"),
            ),
        ] {
            let (result, requests) = with_host([reply], || http("send", Value::Null, Value::Null));
            assert_eq!(result, Err(expected));
            assert_eq!(requests[0]["endpoint"], "send");
        }
    }

    #[test]
    fn returns_only_the_known_failure_fields() {
        for (failure, expected) in [
            (Failure::from("no"), json!({"error": "no"})),
            (
                Failure::new("rate_limited", "no"),
                json!({"error": "no", "code": "rate_limited"}),
            ),
            (
                Failure::partial_delivery("no", "v1"),
                json!({"error": "no", "code": "partial_delivery", "reference": "v1"}),
            ),
        ] {
            let output = run(2, b"{}", || Ok("".into()), |_| Err(failure));
            let output: Value = serde_json::from_slice(&output).unwrap();
            assert_eq!(output, expected);
        }
    }

    #[test]
    fn maps_statuses_to_codes() {
        for (code, statuses) in [
            ("authentication_failed", &[401, 403, 407][..]),
            ("invalid_configuration", &[300, 302, 399, 404, 405, 410]),
            ("rate_limited", &[429]),
            ("partial_delivery", &[500, 502, 504, 524]),
            ("service_unavailable", &[503]),
            ("temporary_failure", &[408, 425, 501, 599]),
            ("permanent_failure", &[0, 400, 409, 413, 422, 600]),
        ] {
            for status in statuses {
                assert_eq!(
                    Failure::rejected(*status, "no"),
                    Failure::new(code, "no"),
                    "{status}"
                );
            }
        }
        for status in [200, 202, 204, 299] {
            assert_eq!(Failure::rejected(status, "no"), Failure::from("no"));
        }
    }

    #[test]
    fn requests_without_a_record_are_never_partial_deliveries() {
        let temporary = Failure::new("temporary_failure", "no");
        assert_eq!(
            Failure::partial_delivery("no", "v1").without_record(),
            temporary
        );
        for failure in [Failure::from("no"), Failure::new("rate_limited", "no")] {
            assert_eq!(failure.clone().without_record(), failure);
        }
    }
}
