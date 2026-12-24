//! Supplier lookup ABI 1.
use serde_json::{json, Value};

/// Exports the Wasm entry points of a supplier provider.
///
/// `$manifest` is the text of the plugin's `manifest.json`, whose `capabilities` answer
/// discovery. `$lookup` is a `fn(&[u8]) -> Value` that maps the lookup input to evidence.
#[macro_export]
macro_rules! supplier {
    ($manifest:expr, $lookup:expr) => {
        $crate::entry_points!(|operation, input: &[u8]| $crate::supplier::run(
            operation, input, $manifest, $lookup
        ));
    };
}

#[doc(hidden)]
pub fn run(
    operation: i32,
    input: &[u8],
    manifest: &str,
    lookup: impl FnOnce(&[u8]) -> Value,
) -> Vec<u8> {
    let output = match operation {
        0 => {
            serde_json::from_str::<Value>(manifest).expect("valid manifest")["capabilities"].take()
        }
        1 => lookup(input),
        _ => json!({}),
    };
    serde_json::to_vec(&output).expect("serializable output")
}

/// Builds a lookup outcome without VAT evidence.
pub fn outcome(status: &str, candidates: Vec<Value>) -> Value {
    json!({"status":status,"candidates":candidates,"vat":null,"retry_after_seconds":null})
}

/// Sends `body` to an endpoint declared in the manifest's `hostCapability`. Returns `None` if
/// the host denies the request or the reply is not usable.
#[cfg(target_arch = "wasm32")]
pub fn https_request(endpoint: &str, body: &[u8]) -> Option<String> {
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

    let mut output = vec![0; 128 * 1024];
    let len = unsafe {
        https_request(
            endpoint.as_ptr(),
            endpoint.len(),
            body.as_ptr(),
            body.len(),
            output.as_mut_ptr(),
            output.len(),
        )
    };
    let len = usize::try_from(len)
        .ok()
        .filter(|len| *len <= output.len())?;
    output.truncate(len);
    String::from_utf8(output).ok()
}

/// Unit tests pass their own reply to the lookup function instead.
#[cfg(not(target_arch = "wasm32"))]
pub fn https_request(endpoint: &str, _body: &[u8]) -> Option<String> {
    panic!("Unexpected host call to {endpoint}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dispatches_operations() {
        let call = |operation| {
            let output = run(
                operation,
                b"query",
                r#"{"id":"x","capabilities":{"jurisdiction":"AT"}}"#,
                |input| json!(input.len()),
            );
            serde_json::from_slice::<Value>(&output).unwrap()
        };
        assert_eq!(call(0), json!({"jurisdiction": "AT"}));
        assert_eq!(call(1), json!(5));
        assert_eq!(call(2), json!({}));
    }
}
