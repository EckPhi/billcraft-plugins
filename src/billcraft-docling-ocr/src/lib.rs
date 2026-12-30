//! Docling Serve converts the PDF with its standard pipeline on the user's own server.
use billcraft_ocr_guest::{area, ocr, parse, text, Answer, Block, Cell, Page, Reading, Table};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

ocr!(prepare, read);

const MAX_ITEMS: usize = 10_000;

fn prepare(input: &Value) -> Result<Value, String> {
    let mut form = vec![
        ("to_formats", "json"),
        ("image_export_mode", "placeholder"),
        ("do_ocr", "true"),
        ("pipeline", "standard"),
        ("include_images", "false"),
        ("include_page_images", "false"),
        ("do_picture_description", "false"),
        ("do_code_enrichment", "false"),
        ("do_formula_enrichment", "false"),
        ("document_timeout", "80"),
    ];
    let preset = text(&input["settings"]["preset"]);
    if !preset.is_empty() {
        form.push(("ocr_preset", preset));
    }
    Ok(json!({"path": "/v1/convert/file", "file": "files", "form": form}))
}

fn read(input: &[u8]) -> Result<String, String> {
    let Answer { settings, response } = parse::<Answer>(input)?;
    let status = text(&response["status"]);
    if !["success", "partial_success"].contains(&status) {
        return Err("The conversion did not succeed. Check the configuration of the server".into());
    }
    let errors = response["errors"].as_array();
    let document = Document::read(&response["document"]["json_content"])?;
    let reading = Reading {
        model: format!(
            "docling:{}:{}",
            text(&settings["version"]),
            text(&settings["preset"])
        ),
        pages: document.pages.into_values().collect(),
        fields: None,
        uncertain: document.uncertain
            || status != "success"
            || errors.is_some_and(|errors| !errors.is_empty()),
    };
    reading.json()
}

struct Document<'a> {
    pages: BTreeMap<u64, Page>,
    sizes: BTreeMap<u64, &'a Value>,
    uncertain: bool,
}

impl<'a> Document<'a> {
    fn read(source: &'a Value) -> Result<Self, &'static str> {
        let mut document = Self {
            pages: BTreeMap::new(),
            sizes: BTreeMap::new(),
            uncertain: false,
        };
        let pages = source["pages"]
            .as_object()
            .ok_or("The answer has no pages")?;
        for (key, page) in pages {
            let number = page["page_no"].as_u64().ok_or("A page has no number")?;
            if key != &number.to_string() {
                return Err("The page numbers contradict each other");
            }
            document.sizes.insert(number, &page["size"]);
            let page = Page {
                page: number,
                ..Default::default()
            };
            document.pages.insert(number, page);
        }
        if !source["body"].is_object() {
            return Err("The answer has no reading order");
        }
        let mut items = Vec::new();
        collect(source, &source["body"], 0, &mut BTreeSet::new(), &mut items)?;
        for item in items {
            document.add(item)?;
        }
        Ok(document)
    }

    fn add(&mut self, item: &Value) -> Result<(), &'static str> {
        let sources = item["prov"].as_array().map(Vec::as_slice).unwrap_or(&[]);
        if let (Some(text), false) = (item["text"].as_str(), sources.is_empty()) {
            return self.add_text(text, sources);
        }
        // The cells of a table on several pages do not say on which page they are.
        let known = self.pages_of(sources).is_some();
        if let (Some(cells), [source], true) =
            (item["data"]["table_cells"].as_array(), sources, known)
        {
            return self.add_table(cells, source);
        }
        self.leave_out(sources);
        Ok(())
    }

    /// Nothing around content that is left out may be combined. If its pages are not clear, that
    /// applies to all pages.
    fn leave_out(&mut self, sources: &[Value]) {
        self.uncertain = true;
        let on = self.pages_of(sources).filter(|on| !on.is_empty());
        for (number, page) in &mut self.pages {
            if on.as_ref().is_none_or(|on| on.contains(number)) {
                page.blocks.push(Block::BREAK);
            }
        }
    }

    /// The pages of the content, if the answer contains all of them.
    fn pages_of(&self, sources: &[Value]) -> Option<BTreeSet<u64>> {
        let numbers = sources.iter().map(|source| source["page_no"].as_u64());
        numbers
            .map(|number| number.filter(|number| self.pages.contains_key(number)))
            .collect()
    }

    /// The page, and its size for the positions on it.
    fn page(&mut self, source: &Value) -> Result<(&mut Page, &'a Value), &'static str> {
        let number = source["page_no"].as_u64().ok_or("Some text has no page")?;
        let page = self.pages.get_mut(&number);
        page.map(|page| (page, self.sizes[&number]))
            .ok_or("Some text is on a page that is missing")
    }

    fn add_text(&mut self, text: &str, sources: &[Value]) -> Result<(), &'static str> {
        // The parts are counted in characters, not bytes.
        let offsets: Vec<_> = text
            .char_indices()
            .map(|(index, _)| index)
            .chain([text.len()])
            .collect();
        // Docling can give wrong positions, for example for hyphenated words.
        let known = self.pages_of(sources).is_some();
        let Some(parts) = parts(text, &offsets, sources).filter(|_| known) else {
            self.leave_out(sources);
            return Ok(());
        };
        for ((start, end), source) in parts.into_iter().zip(sources) {
            let (page, size) = self.page(source)?;
            let region = region(&source["bbox"], size);
            let lines = text[offsets[start]..offsets[end]].lines();
            page.blocks
                .extend(lines.map(|line| Block::line(line, region)));
        }
        Ok(())
    }

    fn add_table(&mut self, cells: &[Value], source: &Value) -> Result<(), &'static str> {
        if cells.len() > MAX_ITEMS {
            return Err("A table has too many cells");
        }
        if cells
            .iter()
            .any(|cell| cell["start_row_offset_idx"].as_u64().is_none())
        {
            self.leave_out(std::slice::from_ref(source));
            return Ok(());
        }
        let (page, size) = self.page(source)?;
        let mut rows: BTreeMap<u64, Vec<Cell>> = BTreeMap::new();
        for cell in cells {
            let row = cell["start_row_offset_idx"].as_u64();
            let one = |name: &str| cell[name].as_u64().unwrap_or(1) == 1;
            let row = rows.entry(row.ok_or("A table cell has no row")?);
            row.or_default().push(Cell {
                text: cell["text"].as_str().map(str::to_owned),
                column: cell["start_col_offset_idx"].as_u64(),
                spans: !one("row_span") || !one("col_span"),
                region: region(&cell["bbox"], size),
            });
        }
        for row in rows.values_mut() {
            row.sort_by_key(|cell| cell.column.unwrap_or(u64::MAX));
        }
        let table = Table {
            rows: rows.into_values().collect(),
            region: region(&source["bbox"], size),
        };
        page.blocks.push(Block::Table { table });
        Ok(())
    }
}

/// The start and end of each part, if the parts follow each other and contain the whole text.
fn parts(text: &str, offsets: &[usize], sources: &[Value]) -> Option<Vec<(usize, usize)>> {
    let blank = |from: usize, to: usize| text[offsets[from]..offsets[to]].trim().is_empty();
    let last = offsets.len() - 1;
    let mut done = 0;
    let mut parts = Vec::new();
    for source in sources {
        let [start, end] = source["charspan"].as_array()?.as_slice() else {
            return None;
        };
        let start = usize::try_from(start.as_u64()?).ok()?;
        let end = usize::try_from(end.as_u64()?).ok()?;
        if start < done || start > end || end > last || !blank(done, start) {
            return None;
        }
        done = end;
        parts.push((start, end));
    }
    blank(done, last).then_some(parts)
}

/// Collects the items with content in reading order.
fn collect<'a>(
    document: &'a Value,
    item: &'a Value,
    depth: usize,
    seen: &mut BTreeSet<&'a str>,
    items: &mut Vec<&'a Value>,
) -> Result<(), &'static str> {
    if depth > 32 || seen.len() > MAX_ITEMS {
        return Err("The document has too many parts");
    }
    if ["text", "data", "graph"]
        .iter()
        .any(|name| item.get(name).is_some())
    {
        items.push(item);
    }
    for child in item["children"].as_array().into_iter().flatten() {
        let reference = child["$ref"]
            .as_str()
            .ok_or("A part of the document is missing")?;
        if !seen.insert(reference) {
            return Err("The document contains itself");
        }
        let child = referenced(document, reference).ok_or("A part of the document is missing")?;
        collect(document, child, depth + 1, seen, items)?;
    }
    Ok(())
}

/// Follows a reference such as `#/texts/3`, but only to an item of the document.
fn referenced<'a>(document: &'a Value, reference: &str) -> Option<&'a Value> {
    let (list, index) = reference.strip_prefix("#/")?.split_once('/')?;
    let lists = [
        "texts",
        "tables",
        "groups",
        "pictures",
        "field_regions",
        "field_items",
        "form_items",
        "key_value_items",
        "tracks",
    ];
    if !lists.contains(&list) {
        return None;
    }
    document[list].get(index.parse::<usize>().ok()?)
}

fn region(bbox: &Value, size: &Value) -> Option<[f64; 4]> {
    let number = |name: &str| bbox[name].as_f64();
    let (width, height) = (size["width"].as_f64()?, size["height"].as_f64()?);
    let (left, right) = (number("l")?, number("r")?);
    let (mut top, mut bottom) = (number("t")?, number("b")?);
    match bbox["coord_origin"].as_str()? {
        "TOPLEFT" => {}
        "BOTTOMLEFT" => {
            top = height - top;
            bottom = height - bottom;
        }
        _ => return None,
    }
    area(&[(left, top), (right, bottom)], width, height)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn answer(body: &[&str], items: Value) -> Value {
        let mut content =
            json!({"pages": {"1": {"page_no": 1, "size": {"width": 100, "height": 200}}}});
        content["body"] =
            json!({"children": body.iter().map(|item| json!({"$ref": item})).collect::<Vec<_>>()});
        for (name, list) in items.as_object().unwrap() {
            content[name] = list.clone();
        }
        json!({"status": "success", "errors": [], "document": {"json_content": content}})
    }

    fn text_item(text: &str) -> Value {
        json!({"text": text, "prov": [{"page_no": 1, "charspan": [0, text.chars().count()],
            "bbox": {"l": 10, "r": 90, "t": 190, "b": 180, "coord_origin": "BOTTOMLEFT"}}]})
    }

    fn read(response: Value) -> Result<Value, String> {
        let settings = json!({"version": "1", "preset": "fast"});
        let input = json!({"settings": settings, "response": response}).to_string();
        Ok(serde_json::from_str(&super::read(input.as_bytes())?).unwrap())
    }

    #[test]
    fn the_preset_is_only_sent_when_there_is_one() {
        let preset = json!(["ocr_preset", "fast"]);
        let form = |settings: Value| {
            let request = prepare(&json!({"settings": settings})).unwrap();
            assert_eq!(request["file"], "files");
            request["form"].as_array().unwrap().clone()
        };
        assert!(form(json!({"preset": "fast"})).contains(&preset));
        assert_eq!(form(json!({"preset": ""})).len(), 10);
    }

    #[test]
    fn text_keeps_its_order_and_position() {
        let texts = json!({"texts": [text_item("Müller"), text_item("Total")],
            "groups": [{"children": [{"$ref": "#/texts/0"}]}]});
        let reading = read(answer(&["#/texts/1", "#/groups/0"], texts)).unwrap();
        assert_eq!(reading["model"], "docling:1:fast");
        assert_eq!(reading["uncertain"], false);
        assert_eq!(
            reading["pages"],
            json!([{"page": 1, "blocks": [
                {"text": "Total", "region": [0.1, 0.05, 0.9, 0.1]},
                {"text": "Müller", "region": [0.1, 0.05, 0.9, 0.1]}]}])
        );
    }

    #[test]
    fn table_cells_are_sorted_and_say_whether_they_span() {
        let cells = json!([
            {"text": "2", "start_row_offset_idx": 1, "start_col_offset_idx": 1, "col_span": 2},
            {"text": "Paper", "start_row_offset_idx": 1, "start_col_offset_idx": 0},
            {"start_row_offset_idx": 0, "start_col_offset_idx": 0}]);
        let tables =
            json!({"tables": [{"prov": [{"page_no": 1}], "data": {"table_cells": cells}}]});
        let reading = read(answer(&["#/tables/0"], tables)).unwrap();
        let cell = |text: Value, column: u64, spans: bool| json!({"text": text, "column": column, "spans": spans, "region": null});
        assert_eq!(
            reading["pages"][0]["blocks"],
            json!([{"table": {"region": null, "rows": [
                [cell(Value::Null, 0, false)],
                [cell(json!("Paper"), 0, false), cell(json!("2"), 1, true)]]}}])
        );
    }

    #[test]
    fn content_without_a_page_leaves_a_break() {
        let items = json!({"texts": [text_item("Total")],
            "form_items": [{"prov": [{"page_no": 1}], "graph": {}}]});
        let reading = read(answer(&["#/texts/0", "#/form_items/0"], items)).unwrap();
        assert_eq!(reading["uncertain"], true);
        assert_eq!(reading["pages"][0]["blocks"][1], json!({"break": true}));
    }

    #[test]
    fn a_break_only_affects_the_page_of_the_content() {
        let mut wrong = text_item("Total");
        wrong["prov"][0]["charspan"] = json!([0, 999]);
        let mut unknown = wrong.clone();
        wrong["prov"][0]["page_no"] = json!(2);
        unknown["prov"][0]["page_no"] = json!(3);
        let mut text_elsewhere = text_item("Total");
        text_elsewhere["prov"][0]["page_no"] = json!(3);
        let mut text_nowhere = text_item("Total");
        text_nowhere["prov"][0]["page_no"] = Value::Null;
        let table_without_rows = json!({"prov": [{"page_no": 2}], "data": {"table_cells": [
            {"text": "2", "start_col_offset_idx": 0}]}});
        let table_elsewhere = json!({"prov": [{"page_no": 3}], "data": {"table_cells": [
            {"text": "2", "start_row_offset_idx": 0, "start_col_offset_idx": 0}]}});
        for (item, breaks) in [
            (wrong, [0, 1]),
            (unknown, [1, 1]),
            (text_elsewhere, [1, 1]),
            (text_nowhere, [1, 1]),
            (table_elsewhere, [1, 1]),
            (table_without_rows, [0, 1]),
        ] {
            let texts = json!({"texts": [text_item("Before"), item, text_item("After")]});
            let mut answer = answer(&["#/texts/0", "#/texts/1", "#/texts/2"], texts);
            answer["document"]["json_content"]["pages"]["2"] =
                json!({"page_no": 2, "size": {"width": 100, "height": 200}});
            let reading = read(answer).unwrap();
            assert_eq!(reading["uncertain"], true);
            let count = |page: usize| {
                let blocks = reading["pages"][page]["blocks"].as_array().unwrap();
                blocks.iter().filter(|b| b["break"] == true).count()
            };
            assert_eq!([count(0), count(1)], breaks);
        }
    }

    #[test]
    fn cells_without_a_usable_box_have_no_region() {
        let cell = |column: u64, left: u64, right: u64| {
            json!({"text": "x", "start_row_offset_idx": 0, "start_col_offset_idx": column,
                "bbox": {"l": left, "r": right, "t": 0, "b": 20, "coord_origin": "TOPLEFT"}})
        };
        let cells = json!([cell(0, 0, 0), cell(1, 50, 90), cell(2, 90, 120)]);
        let tables =
            json!({"tables": [{"prov": [{"page_no": 1}], "data": {"table_cells": cells}}]});
        let reading = read(answer(&["#/tables/0"], tables)).unwrap();
        let row = &reading["pages"][0]["blocks"][0]["table"]["rows"][0];
        assert_eq!(row[0]["region"], Value::Null);
        assert_eq!(row[1]["region"], json!([0.5, 0.0, 0.9, 0.1]));
        assert_eq!(row[2]["region"], Value::Null);
    }

    #[test]
    fn contradicting_positions_are_left_out_and_references_rejected() {
        let spans = |spans: Value| {
            let mut item = text_item("Total");
            let source = item["prov"][0].clone();
            let sources = spans.as_array().unwrap().iter().map(|span| {
                let mut source = source.clone();
                source["charspan"] = span.clone();
                source
            });
            item["prov"] = sources.collect();
            let texts = json!({"texts": [text_item("Before"), item, text_item("After")]});
            let reading = read(answer(&["#/texts/0", "#/texts/1", "#/texts/2"], texts)).unwrap();
            let blocks = reading["pages"][0]["blocks"].as_array().unwrap().clone();
            let texts = blocks
                .iter()
                .map(|block| block["text"].as_str().map(str::to_owned));
            (reading["uncertain"].clone(), texts.collect::<Vec<_>>())
        };
        let expected = |uncertain: bool, between: &[Option<&str>]| {
            let texts = [&[Some("Before")], between, &[Some("After")]].concat();
            let texts = texts.into_iter().map(|text| text.map(str::to_owned));
            (json!(uncertain), texts.collect::<Vec<_>>())
        };
        assert_eq!(spans(json!([[0, 5]])), expected(false, &[Some("Total")]));
        let two = expected(false, &[Some("To"), Some("tal")]);
        assert_eq!(spans(json!([[0, 2], [2, 5]])), two);
        for bad in [
            json!([[0, 999]]),
            json!([[0, 2]]),
            json!([[1, 5]]),
            json!([[0, 5], [0, 5]]),
            json!([null]),
        ] {
            assert_eq!(spans(bad.clone()), expected(true, &[None]), "{bad}");
        }
        for reference in ["#/body", "#/texts/9", "#/pages/1", "#/texts/0/text"] {
            let texts = json!({"texts": [text_item("Total")]});
            assert!(read(answer(&[reference], texts)).is_err(), "{reference}");
        }
        let cycle = json!({"groups": [{"children": [{"$ref": "#/groups/0"}]}]});
        assert!(read(answer(&["#/groups/0"], cycle)).is_err());
        assert!(read(json!({"status": "failure"})).is_err());
    }
}
