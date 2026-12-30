//! Azure Document Intelligence reads the pages with its prebuilt-layout model. It accepts the PDF
//! first and returns the result later at another address.
use billcraft_ocr_guest::{
    area, failed, ocr, parse, pending, Answer, Block, Page, Reading, PDF_BASE64,
};
use serde_json::{json, Value};

ocr!(prepare, read);

fn prepare(_input: &Value) -> Result<Value, String> {
    Ok(json!({
        "path": "/documentintelligence/documentModels/prebuilt-layout:analyze?api-version=2024-11-30",
        "body": {"base64Source": PDF_BASE64},
        "operation": {
            "header": "Operation-Location",
            "path": "/documentintelligence/documentModels/prebuilt-layout/analyzeResults/",
            "query": "api-version=2024-11-30"
        }
    }))
}

fn read(input: &[u8]) -> Result<String, String> {
    let response = parse::<Answer>(input)?.response;
    match response["status"].as_str() {
        Some("succeeded") => {}
        Some("running" | "notStarted") => return Ok(pending()),
        Some("failed" | "canceled") => {
            return Ok(failed(
                "The analysis failed. Check your Azure resource before you retry",
            ))
        }
        _ => return Err("Unknown status of the analysis".into()),
    }
    let pages = response["analyzeResult"]["pages"]
        .as_array()
        .ok_or("The answer has no pages")?;
    let reading = Reading {
        model: "azure:prebuilt-layout:2024-11-30".into(),
        pages: pages.iter().map(page).collect::<Result<_, _>>()?,
        fields: None,
        uncertain: false,
    };
    reading.json()
}

fn page(page: &Value) -> Result<Page, &'static str> {
    let size = |name: &str| page[name].as_f64().unwrap_or(0.);
    let (width, height) = (size("width"), size("height"));
    let line = |line: &Value| {
        let text = line["content"].as_str().ok_or("A line has no text")?;
        let region = area(&points(&line["polygon"]), width, height);
        Ok(Block::line(text, region))
    };
    let lines = page["lines"].as_array().into_iter().flatten();
    Ok(Page {
        page: page["pageNumber"].as_u64().ok_or("A page has no number")?,
        blocks: lines.map(line).collect::<Result<_, &str>>()?,
        ..Default::default()
    })
}

/// A list of x1, y1, x2, y2 and so on.
fn points(polygon: &Value) -> Vec<(f64, f64)> {
    let numbers = polygon.as_array().map(|list| list.iter());
    let numbers: Option<Vec<f64>> = numbers.and_then(|list| list.map(Value::as_f64).collect());
    let numbers = numbers.unwrap_or_default();
    if numbers.len() % 2 != 0 {
        return Vec::new();
    }
    numbers
        .chunks_exact(2)
        .map(|pair| (pair[0], pair[1]))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn answer(response: Value) -> Result<Value, String> {
        let input = json!({"settings": {}, "response": response}).to_string();
        Ok(serde_json::from_str(&read(input.as_bytes())?).unwrap())
    }

    #[test]
    fn the_status_decides_whether_to_ask_again() {
        assert_eq!(
            answer(json!({"status": "running"})),
            Ok(json!({"pending": true}))
        );
        assert!(answer(json!({"status": "failed"})).unwrap()["failed"].is_string());
        assert!(answer(json!({"status": "new"})).is_err());
        assert!(answer(json!({"status": "succeeded"})).is_err());
    }

    #[test]
    fn lines_keep_their_positions() {
        let page = json!({"pageNumber": 1, "width": 10, "height": 20, "lines": [
            {"content": "Zahlungsanweisung", "polygon": [1, 2, 9, 2, 9, 3, 1, 3]},
            {"content": "Betrag: 12,30", "polygon": [1, 4, 9]}]});
        let reading = answer(json!({"status": "succeeded", "analyzeResult": {"pages": [page]}}));
        let reading = reading.unwrap();
        assert_eq!(
            reading["pages"],
            json!([{"page": 1, "blocks": [
                {"text": "Zahlungsanweisung", "region": [0.1, 0.1, 0.9, 0.15]},
                {"text": "Betrag: 12,30", "region": null}]}])
        );
        assert_eq!(reading["uncertain"], false);
        assert!(reading.get("fields").is_none());
    }
}
