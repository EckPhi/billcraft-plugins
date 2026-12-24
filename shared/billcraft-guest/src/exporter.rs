//! Exporter ABI 1.
use serde_json::{json, Value};

/// The export reference or an error message for the user.
pub type Reply = Result<String, String>;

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
        .map_err(|_| "Invalid exporter input".into())
        .and_then(|input| match operation {
            0 => Ok("Valid".into()),
            1 => test(),
            _ => deliver(&input),
        });
    let reply = match result {
        Ok(reference) => json!({"reference": reference}),
        Err(error) => json!({"error": error}),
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

/// Sends a request to an endpoint declared in the manifest's `hostCapability`.
pub fn http(endpoint: &str, body: Value, multipart: Value) -> Result<Value, String> {
    exchange(json!({"op":"http", "endpoint":endpoint, "json":body, "multipart":multipart}))
}

/// Sends any request that the manifest's `hostCapability` permits.
pub fn exchange(request: Value) -> Result<Value, String> {
    let reply = host_call(&serde_json::to_vec(&request).unwrap())?;
    let result: Value =
        serde_json::from_slice(&reply).map_err(|_| "Invalid exporter host response")?;
    if let Some(error) = result["error"].as_str() {
        return Err(error.into());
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
        let (result, requests) = with_host([json!({"error": "denied"})], || {
            http("send", Value::Null, Value::Null)
        });
        assert_eq!(result, Err("denied".into()));
        assert_eq!(requests[0]["endpoint"], "send");
    }
}
