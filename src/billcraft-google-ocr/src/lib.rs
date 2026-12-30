//! Google Document AI reads the pages with an Enterprise Document OCR processor.
use billcraft_ocr_guest::{area, ocr, parse, text, Answer, Block, Page, Reading, PDF_BASE64};
use serde_json::{json, Value};

ocr!(prepare, read);

fn prepare(input: &Value) -> Result<Value, String> {
    let setting = |name: &str| text(&input["settings"][name]);
    let processor = format!(
        "/v1/projects/{}/locations/{}/processors/{}",
        setting("project"),
        setting("region"),
        setting("processor")
    );
    let version = match setting("version") {
        "" => String::new(),
        version => format!("/processorVersions/{version}"),
    };
    Ok(json!({
        "check": {
            "path": processor,
            "expect": {"type": "OCR_PROCESSOR"},
            "message": "Select an Enterprise Document OCR processor (OCR_PROCESSOR). Other types have different prices and results"
        },
        "path": format!("{processor}{version}:process"),
        "body": {
            "rawDocument": {"content": PDF_BASE64, "mimeType": "application/pdf"},
            "skipHumanReview": true,
            "fieldMask": "text,pages.pageNumber,pages.dimension,pages.lines,pages.transforms,error"
        }
    }))
}

fn read(input: &[u8]) -> Result<String, String> {
    let Answer { settings, response } = parse::<Answer>(input)?;
    let document = &response["document"];
    if document["error"]["code"].as_i64().unwrap_or(0) != 0 {
        return Err("The processing of the document failed".into());
    }
    let source = document["text"]
        .as_str()
        .ok_or("The answer has no document text")?;
    let source = Source::new(source);
    let pages = document["pages"]
        .as_array()
        .ok_or("The answer has no pages")?;
    let version = match text(&settings["version"]) {
        "" => "deployed-version",
        version => version,
    };
    let reading = Reading {
        model: format!("google:document-ocr:{version}"),
        pages: pages
            .iter()
            .map(|entry| page(entry, &source))
            .collect::<Result<_, _>>()?,
        fields: None,
        uncertain: false,
    };
    reading.json()
}

/// Google sends the text once and refers to parts of it by character.
struct Source<'a> {
    text: &'a str,
    offsets: Vec<usize>,
}

impl<'a> Source<'a> {
    fn new(text: &'a str) -> Self {
        let mut offsets: Vec<_> = text.char_indices().map(|(index, _)| index).collect();
        offsets.push(text.len());
        Self { text, offsets }
    }

    fn part(&self, anchor: &Value) -> Result<String, &'static str> {
        let segments = anchor["textSegments"]
            .as_array()
            .ok_or("A line has no text")?;
        let mut result = String::new();
        for segment in segments {
            let start = segment.get("startIndex").map_or(Some(0), index);
            let part = start
                .zip(index(&segment["endIndex"]))
                .and_then(|(start, end)| {
                    let start = *self.offsets.get(start)?;
                    self.text.get(start..*self.offsets.get(end)?)
                });
            result.push_str(part.ok_or("A line refers to text that is missing")?);
        }
        Ok(result.trim_end().into())
    }
}

/// Google writes 64-bit numbers as text.
fn index(value: &Value) -> Option<usize> {
    let number = value.as_u64().or_else(|| value.as_str()?.parse().ok())?;
    usize::try_from(number).ok()
}

fn page(page: &Value, source: &Source) -> Result<Page, &'static str> {
    // The positions can refer to a straightened image, and the PDF still shows the original.
    let changed = page["transforms"]
        .as_array()
        .is_some_and(|transforms| !transforms.is_empty());
    let mut blocks = Vec::new();
    for line in page["lines"].as_array().into_iter().flatten() {
        let layout = &line["layout"];
        let text = source.part(&layout["textAnchor"])?;
        let region = (!changed)
            .then(|| region(&layout["boundingPoly"], &page["dimension"]))
            .flatten();
        blocks.push(Block::line(text, region));
    }
    Ok(Page {
        page: page["pageNumber"].as_u64().ok_or("A page has no number")?,
        blocks,
        ..Default::default()
    })
}

fn region(polygon: &Value, size: &Value) -> Option<[f64; 4]> {
    // Google leaves out coordinates that are zero.
    let number = |value: &Value| value.as_f64().unwrap_or(0.);
    let points = |vertices: &Vec<Value>| -> Vec<_> {
        let points = vertices.iter();
        points
            .map(|point| (number(&point["x"]), number(&point["y"])))
            .collect()
    };
    if let Some(vertices) = polygon["normalizedVertices"].as_array() {
        return area(&points(vertices), 1., 1.);
    }
    let vertices = points(polygon["vertices"].as_array()?);
    area(&vertices, number(&size["width"]), number(&size["height"]))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_processor_is_checked_before_the_document_is_sent() {
        let mut input = json!({"settings": {"region": "eu", "project": "p-1", "processor": "abc"}});
        let request = prepare(&input).unwrap();
        let processor = "/v1/projects/p-1/locations/eu/processors/abc";
        assert_eq!(request["check"]["path"], processor);
        assert_eq!(request["path"], format!("{processor}:process"));
        input["settings"]["version"] = json!("v1");
        let request = prepare(&input).unwrap();
        assert_eq!(
            request["path"],
            format!("{processor}/processorVersions/v1:process")
        );
    }

    #[test]
    fn text_parts_count_characters_and_stay_inside_the_text() {
        let source = Source::new("ä\nBetrag: 12,30");
        let part = |start: &str, end: &str| {
            source.part(&json!({"textSegments": [{"startIndex": start, "endIndex": end}]}))
        };
        assert_eq!(part("2", "15"), Ok("Betrag: 12,30".into()));
        assert!(part("0", "999").is_err());
        assert!(part("3", "2").is_err());
    }

    #[test]
    fn positions_are_left_out_when_google_changed_the_page() {
        let line = json!({"layout": {"textAnchor": {"textSegments": [{"endIndex": "5"}]},
            "boundingPoly": {"normalizedVertices": [{"x": 0.1, "y": 0.1}, {"x": 0.9, "y": 0.2}]}}});
        let mut page = json!({"pageNumber": 1, "lines": [line]});
        let read = |page: &Value| -> Value {
            let input = json!({"settings": {}, "response": {"document": {"text": "Total", "pages": [page]}}});
            serde_json::from_str(&super::read(input.to_string().as_bytes()).unwrap()).unwrap()
        };
        let reading = read(&page);
        assert_eq!(reading["model"], "google:document-ocr:deployed-version");
        let block = &reading["pages"][0]["blocks"][0];
        assert_eq!(
            *block,
            json!({"text": "Total", "region": [0.1, 0.1, 0.9, 0.2]})
        );
        page["transforms"] = json!([{}]);
        assert_eq!(read(&page)["pages"][0]["blocks"][0]["region"], Value::Null);
    }

    #[test]
    fn errors_of_the_provider_are_not_repeated() {
        let input = json!({"settings": {}, "response": {"document": {"error": {"code": 3, "message": "private"}}}});
        let error = read(input.to_string().as_bytes()).unwrap_err();
        assert_eq!(error, "The processing of the document failed");
    }
}
