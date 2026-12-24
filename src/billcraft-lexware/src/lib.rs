use billcraft_guest::exporter::{
    attachment, document, http, response_json, shortened, status, text, Reply,
};
use serde_json::{json, Value};

billcraft_guest::exporter!(test_connection, deliver);

fn test_connection() -> Reply {
    Ok("API key saved; it is checked on the first export".into())
}

fn deliver(input: &Value) -> Reply {
    let (doc, id) = document(input);
    let voucher_type = match text(&doc["type"]) {
        "outgoing_invoice" => "salesinvoice",
        "outgoing_credit_note" => "salescreditnote",
        "refund" => "purchasecreditnote",
        _ => "purchaseinvoice",
    };
    let mut body = json!({
        "type": voucher_type, "voucherStatus": "unchecked", "taxType": "gross",
        "useCollectiveContact": true, "voucherNumber": id, "contactName": doc["vendor"], "voucherDate": doc["date"],
    });
    if let Some(amount) = doc["amount"].as_f64() {
        body["totalGrossAmount"] = json!(format!("{amount:.2}"));
    }
    let created = http("create", body, Value::Null)?;
    if !matches!(status(&created), 200 | 201) {
        return Err(format!(
            "Lexware voucher creation failed: {}",
            shortened(text(&created["text"]), 500)
        ));
    }
    let voucher = response_json(&created);
    let id = voucher["id"]
        .as_str()
        .ok_or("Lexware voucher creation did not return voucher ID")?;
    let uploaded = http("attach", Value::Null, attachment(&doc["filename"]))?;
    if status(&uploaded) >= 300 {
        return Err(format!(
            "Lexware file upload failed: {}",
            shortened(text(&uploaded["text"]), 500)
        ));
    }
    Ok(id.into())
}

#[cfg(test)]
mod tests {
    use super::*;
    use billcraft_guest::exporter::testing::with_host;

    fn input(kind: &str) -> Value {
        json!({"settings": {}, "documents": [{
            "id": "d1", "invoiceId": "INV-1", "type": kind, "vendor": "Example",
            "date": "2026-12-24", "amount": 12.5, "filename": "invoice.pdf",
        }]})
    }

    #[test]
    fn creates_a_voucher_and_attaches_the_pdf() {
        for (kind, expected) in [
            ("invoice", "purchaseinvoice"),
            ("refund", "purchasecreditnote"),
            ("outgoing_invoice", "salesinvoice"),
            ("outgoing_credit_note", "salescreditnote"),
        ] {
            let (result, requests) = with_host(
                [
                    json!({"status": 201, "text": r#"{"id":"v1"}"#}),
                    json!({"status": 202, "text": "{}"}),
                ],
                || deliver(&input(kind)),
            );
            assert_eq!(result, Ok("v1".into()));
            assert_eq!(requests[0]["endpoint"], "create");
            assert_eq!(requests[0]["json"]["type"], expected);
            assert_eq!(requests[0]["json"]["voucherNumber"], "INV-1");
            assert_eq!(requests[0]["json"]["totalGrossAmount"], "12.50");
            assert_eq!(requests[1]["endpoint"], "attach");
            assert_eq!(requests[1]["multipart"]["filename"], "invoice.pdf");
        }
    }

    #[test]
    fn reports_failed_requests() {
        let (result, _) = with_host([json!({"status": 400, "text": "bad"})], || {
            deliver(&input("invoice"))
        });
        assert_eq!(result, Err("Lexware voucher creation failed: bad".into()));
        let (result, _) = with_host(
            [
                json!({"status": 200, "text": r#"{"id":"v1"}"#}),
                json!({"status": 500, "text": "down"}),
            ],
            || deliver(&input("invoice")),
        );
        assert_eq!(result, Err("Lexware file upload failed: down".into()));
    }
}
