//! OCR provider contract 1.
//!
//! An OCR provider prepares a request and reads the answer. It has no imports, so it can neither
//! send anything nor see the PDF or the key. BillCraft adds both and sends the request.
//!
//! This is a crate of its own because any change to `billcraft-guest` changes the published packages of
//! all exporters and supplier providers.
#[doc(hidden)]
pub use billcraft_guest;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// BillCraft replaces these placeholders with the PDF. A request has exactly one of them.
pub const PDF_DATA_URL: &str = "{{pdfDataUrl}}";
pub const PDF_BASE64: &str = "{{pdfBase64}}";

/// Exports the Wasm entry points for `prepare(input)` and `read(input)`. Both return JSON or a
/// message for the user, which must not contain any part of the document.
#[macro_export]
macro_rules! ocr {
    ($prepare:path, $read:path) => {
        $crate::billcraft_guest::entry_points!(|operation, input| $crate::run(
            operation, input, $prepare, $read
        ));
    };
}

#[doc(hidden)]
pub fn run<P, R>(
    operation: i32,
    input: &[u8],
    prepare: fn(&Value) -> Result<Value, P>,
    read: fn(&[u8]) -> Result<String, R>,
) -> Vec<u8>
where
    P: Into<String>,
    R: Into<String>,
{
    let output = match operation {
        0 => parse::<Value>(input)
            .and_then(|input| prepare(&input).map_err(Into::into))
            .map(|output| output.to_string()),
        1 => read(input).map_err(Into::into),
        _ => Err("Unsupported operation".into()),
    };
    output
        .unwrap_or_else(|error| json!({ "error": error }).to_string())
        .into_bytes()
}

pub fn parse<'a, T: Deserialize<'a>>(input: &'a [u8]) -> Result<T, String> {
    serde_json::from_slice(input).map_err(|_| "The answer has an unknown format".into())
}

/// The input of `read`.
#[derive(Deserialize)]
pub struct Answer<T = Value> {
    /// The settings that the request was prepared with.
    #[serde(default)]
    pub settings: Value,
    pub response: T,
}

/// Left, top, right and bottom as shares of the page.
pub type Region = [f64; 4];

#[derive(Serialize)]
pub struct Reading {
    /// The model that read the document, for display.
    pub model: String,
    pub pages: Vec<Page>,
    /// The values that the provider recognized itself. Without them, BillCraft looks for printed
    /// labels in the blocks.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fields: Option<Value>,
    /// The answer is incomplete, or the position of some text is unclear.
    pub uncertain: bool,
}

impl Reading {
    pub fn json(&self) -> Result<String, String> {
        serde_json::to_string(self).map_err(|_| "The result is not valid".into())
    }
}

#[derive(Default, Serialize)]
pub struct Page {
    pub page: u64,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub text: String,
    /// In reading order.
    pub blocks: Vec<Block>,
}

#[derive(Debug, PartialEq, Serialize)]
#[serde(untagged)]
pub enum Block {
    Line {
        text: String,
        region: Option<Region>,
    },
    Table {
        table: Table,
    },
    /// Something is missing here, so the text before and after it does not belong together.
    Break {
        #[serde(rename = "break")]
        missing: bool,
    },
}

impl Block {
    pub const BREAK: Self = Self::Break { missing: true };

    pub fn line(text: impl Into<String>, region: Option<Region>) -> Self {
        Self::Line {
            text: text.into(),
            region,
        }
    }
}

#[derive(Debug, PartialEq, Serialize)]
pub struct Table {
    /// The cells of each row from left to right.
    pub rows: Vec<Vec<Cell>>,
    pub region: Option<Region>,
}

#[derive(Debug, PartialEq, Serialize)]
pub struct Cell {
    /// Without it, the provider sent no text for this cell.
    pub text: Option<String>,
    pub column: Option<u64>,
    /// The cell covers several rows or columns.
    pub spans: bool,
    pub region: Option<Region>,
}

/// The provider has not finished. BillCraft asks again later.
pub fn pending() -> String {
    json!({"pending": true}).to_string()
}

/// The provider gave up, so asking again is pointless.
pub fn failed(message: &str) -> String {
    json!({ "failed": message }).to_string()
}

pub fn text(value: &Value) -> &str {
    value.as_str().unwrap_or_default()
}

/// The area around these points of a page. Unusable coordinates only mean that BillCraft cannot
/// highlight the text.
pub fn area(points: &[(f64, f64)], width: f64, height: f64) -> Option<Region> {
    if points.len() < 2 || width <= 0. || height <= 0. {
        return None;
    }
    let edge = |value: fn(&(f64, f64)) -> f64, size: f64, pick: fn(f64, f64) -> f64, start| {
        points
            .iter()
            .map(|point| value(point) / size)
            .fold(start, pick)
    };
    let region = [
        edge(|point| point.0, width, f64::min, f64::INFINITY),
        edge(|point| point.1, height, f64::min, f64::INFINITY),
        edge(|point| point.0, width, f64::max, f64::NEG_INFINITY),
        edge(|point| point.1, height, f64::max, f64::NEG_INFINITY),
    ];
    let [left, top, right, bottom] = region;
    let inside = region.iter().all(|share| (0. ..=1.).contains(share));
    (inside && left < right && top < bottom).then_some(region)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn prepare(input: &Value) -> Result<Value, &'static str> {
        input["pages"].as_u64().ok_or("No pages")?;
        Ok(json!({"path": ""}))
    }

    fn read(input: &[u8]) -> Result<String, String> {
        parse::<Answer>(input).map(|answer| answer.response.to_string())
    }

    #[test]
    fn operations_return_json_or_an_error() {
        let run = |operation, input: &str| {
            String::from_utf8(run(operation, input.as_bytes(), prepare, read)).unwrap()
        };
        assert_eq!(run(0, r#"{"pages": 1}"#), r#"{"path":""}"#);
        assert_eq!(run(0, "{}"), r#"{"error":"No pages"}"#);
        assert_eq!(run(1, r#"{"response": [1]}"#), "[1]");
        assert!(run(1, "private").contains("unknown format"));
        assert!(run(2, "{}").contains("Unsupported operation"));
    }

    #[test]
    fn blocks_have_the_form_that_billcraft_reads() {
        let line = Block::line("Total", Some([0., 0., 1., 1.]));
        assert_eq!(
            json!(line),
            json!({"text": "Total", "region": [0., 0., 1., 1.]})
        );
        assert_eq!(json!(Block::BREAK), json!({"break": true}));
        let table = Block::Table {
            table: Table {
                rows: vec![vec![]],
                region: None,
            },
        };
        assert_eq!(
            json!(table),
            json!({"table": {"rows": [[]], "region": null}})
        );
    }

    #[test]
    fn areas_are_shares_of_the_page() {
        assert_eq!(
            area(&[(1., 2.), (9., 3.)], 10., 20.),
            Some([0.1, 0.1, 0.9, 0.15])
        );
        assert_eq!(area(&[(1., 2.)], 10., 20.), None);
        assert_eq!(area(&[(1., 2.), (9., 3.)], 0., 20.), None);
        for unusable in [(1., 9.), (9., 2.), (-1., 3.), (11., 3.), (f64::NAN, 3.)] {
            assert_eq!(area(&[(1., 2.), unusable], 10., 20.), None);
        }
    }
}
