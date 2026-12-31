use billcraft_guest::exporter::{document, http, shortened, status, text, Failure, Reply};
use serde_json::{json, Value};

billcraft_guest::exporter!(test_connection, deliver);

/// BillCraft does not follow redirects, so that the token only goes to the saved address.
fn redirected(code: u64) -> String {
    format!(
        "Paperless answered with a redirect (status {code}). Check the Paperless address: it may need \
         https:// instead of http://, or contain an extra path such as /dashboard. A login page in \
         front of Paperless can also cause this"
    )
}

fn test_connection() -> Reply {
    match status(&http("probe", Value::Null, Value::Null)?) {
        401 | 403 => Err("Invalid API token".into()),
        200..=299 => Ok("Connected".into()),
        code @ 300..=399 => Err(redirected(code).into()),
        code => Err(format!("Connection failed with status {code}").into()),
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
        let message = match code {
            300..=399 => redirected(code),
            _ => format!(
                "Paperless request failed with status {code}: {}",
                shortened(body, 500)
            ),
        };
        return Err(Failure::rejected(code, message));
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
            (301, Err(redirected(301).into())),
            (302, Err(redirected(302).into())),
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
    }

    #[test]
    fn failed_uploads_return_a_code() {
        let failure = |reply| {
            let input = json!({"documents": [{"id": "d1"}]});
            with_host([reply], || deliver(&input)).0.unwrap_err()
        };
        for (status, code) in [
            (400, "permanent_failure"),
            (401, "authentication_failed"),
            (429, "rate_limited"),
            (408, "temporary_failure"),
            (500, "partial_delivery"),
            (502, "partial_delivery"),
            (503, "service_unavailable"),
            (504, "partial_delivery"),
        ] {
            assert_eq!(
                failure(json!({"status": status, "text": "down"})),
                Failure::new(
                    code,
                    format!("Paperless request failed with status {status}: down")
                )
            );
        }
        assert_eq!(
            failure(json!({"status": 301, "text": "<html>"})),
            Failure::new("invalid_configuration", redirected(301))
        );
        for code in ["service_unavailable", "partial_delivery"] {
            assert_eq!(
                failure(json!({"error": "no answer", "code": code})),
                Failure::new(code, "no answer")
            );
        }
        assert_eq!(failure(json!({"error": "denied"})), "denied".into());
    }
}
