use billcraft_guest::exporter::{document, http, shortened, status, text, Reply};
use serde_json::{json, Value};

billcraft_guest::exporter!(test_connection, deliver);

fn test_connection() -> Reply {
    match status(&http("probe", Value::Null, Value::Null)?) {
        401 | 403 => Err("Invalid API token".into()),
        200..=299 => Ok("Connected".into()),
        code => Err(format!("Connection failed with status {code}")),
    }
}

fn deliver(input: &Value) -> Reply {
    let (doc, id) = document(input);
    let clean = |value: &str| {
        value
            .chars()
            .map(|c| if c.is_ascii_alphanumeric() { c } else { '-' })
            .collect::<String>()
    };
    let vendor = text(&doc["vendor"]);
    let response = http(
        "send",
        Value::Null,
        json!({
            "field": "document", "filename": format!("{}-{}.pdf", clean(vendor), clean(id)),
            "fields": {"title": format!("{vendor} - {id}"), "created": doc["date"]},
        }),
    )?;
    let body = text(&response["text"]);
    let code = status(&response);
    if !(200..300).contains(&code) {
        return Err(format!(
            "Paperless request failed with status {code}: {}",
            shortened(body, 500)
        ));
    }
    Ok(body.trim_matches('"').into())
}

#[cfg(test)]
mod tests {
    use super::*;
    use billcraft_guest::exporter::testing::with_host;

    #[test]
    fn connection_test_reports_the_status() {
        for (code, expected) in [
            (200, Ok("Connected".into())),
            (401, Err("Invalid API token".into())),
            (500, Err("Connection failed with status 500".into())),
        ] {
            let (result, requests) = with_host([json!({"status": code})], test_connection);
            assert_eq!(result, expected);
            assert_eq!(requests[0]["endpoint"], "probe");
        }
    }

    #[test]
    fn uploads_the_pdf_with_its_title_and_date() {
        let input = json!({"documents": [{
            "id": "d1", "invoiceId": "INV/1", "vendor": "Example & Co", "date": "2026-12-24",
        }]});
        let (result, requests) = with_host([json!({"status": 200, "text": "\"task-1\""})], || {
            deliver(&input)
        });
        assert_eq!(result, Ok("task-1".into()));
        assert_eq!(requests[0]["endpoint"], "send");
        assert_eq!(
            requests[0]["multipart"],
            json!({
                "field": "document", "filename": "Example---Co-INV-1.pdf",
                "fields": {"title": "Example & Co - INV/1", "created": "2026-12-24"},
            })
        );
        let (result, _) = with_host([json!({"status": 500, "text": "down"})], || deliver(&input));
        assert_eq!(
            result,
            Err("Paperless request failed with status 500: down".into())
        );
    }
}
