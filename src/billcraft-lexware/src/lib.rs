use billcraft_guest::exporter::{
    attachment, document, http, response_json, shortened, status, text, Failure, Reply,
};
use serde_json::{json, Value};
use vendor_credit::vendor_credit;

#[path = "../../../shared/vendor_credit.rs"]
mod vendor_credit;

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
    if let Some(credit) = vendor_credit(doc) {
        body["remark"] = json!(credit);
    }
    let created = http("create", body, Value::Null)?;
    if !matches!(status(&created), 200 | 201) {
        return Err(Failure::rejected(
            status(&created),
            format!(
                "Lexware voucher creation failed: {}",
                shortened(text(&created["text"]), 500)
            ),
        ));
    }
    let voucher = response_json(&created);
    // Without a code, BillCraft records a possible partial delivery.
    let id = voucher["id"]
        .as_str()
        .ok_or("Lexware voucher creation did not return voucher ID")?;
    // The voucher exists from here on, whatever the reason for a failure.
    let uploaded = http("attach", Value::Null, attachment(&doc["filename"]))
        .map_err(|failure| Failure::partial_delivery(failure.message(), id))?;
    if status(&uploaded) >= 300 {
        return Err(Failure::partial_delivery(
            format!(
                "Lexware file upload failed: {}",
                shortened(text(&uploaded["text"]), 500)
            ),
            id,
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
    fn a_name_from_a_register_has_its_source_in_the_remark() {
        let created = |input: Value| {
            let replies = [
                json!({"status": 201, "text": r#"{"id":"v1"}"#}),
                json!({"status": 202, "text": "{}"}),
            ];
            with_host(replies, || deliver(&input)).1[0]["json"].clone()
        };
        let plain = created(input("invoice"));
        assert!(plain.get("remark").is_none());
        let mut input = input("invoice");
        input["documents"][0]["vendorSource"] = json!({"source": "Register", "jurisdiction": "AT",
            "namespace": "firmenbuch", "id": "123a", "retrievedAt": "2026-12-30T09:15:00Z",
            "nameChanged": true});
        let mut credited = created(input);
        assert_eq!(
            credited.as_object_mut().unwrap().remove("remark").unwrap(),
            "Source of the name \"Example\": Register (firmenbuch 123a, looked up on 2026-12-30). \
             The name was changed in BillCraft."
        );
        // Nothing else changes.
        assert_eq!(credited, plain);
    }

    fn failure(replies: impl IntoIterator<Item = Value>) -> Failure {
        with_host(replies, || deliver(&input("invoice")))
            .0
            .unwrap_err()
    }

    #[test]
    fn rejected_vouchers_get_the_code_of_their_status() {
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
                failure([json!({"status": status, "text": "bad"})]),
                Failure::new(code, "Lexware voucher creation failed: bad")
            );
        }
    }

    #[test]
    fn host_errors_during_creation_keep_their_code() {
        for code in ["service_unavailable", "partial_delivery"] {
            assert_eq!(
                failure([json!({"error": "no answer", "code": code})]),
                Failure::new(code, "no answer")
            );
        }
        assert_eq!(failure([json!({"error": "denied"})]), "denied".into());
    }

    #[test]
    fn accepted_vouchers_without_an_id_get_no_code() {
        for status in [200, 201] {
            assert_eq!(
                failure([json!({"status": status, "text": "{}"})]),
                "Lexware voucher creation did not return voucher ID".into()
            );
        }
        assert_eq!(
            failure([json!({"status": 202, "text": "later"})]),
            "Lexware voucher creation failed: later".into()
        );
    }

    #[test]
    fn failed_pdf_uploads_are_partial_deliveries_of_the_voucher() {
        let upload = |reply| failure([json!({"status": 201, "text": r#"{"id":"v1"}"#}), reply]);
        for status in [302, 400, 401, 429, 500, 503, 504] {
            assert_eq!(
                upload(json!({"status": status, "text": "down"})),
                Failure::partial_delivery("Lexware file upload failed: down", "v1")
            );
        }
        for reply in [
            json!({"error": "no answer"}),
            json!({"error": "no answer", "code": "partial_delivery"}),
            json!({"error": "no answer", "code": "service_unavailable"}),
        ] {
            assert_eq!(upload(reply), Failure::partial_delivery("no answer", "v1"));
        }
    }
}
