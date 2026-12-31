use billcraft_guest::exporter::{
    attachment, document, http, response_json, shortened, status, text, Failure, Reply,
};
use serde_json::{json, Value};
use tags::{note, tag_names, Delivery};
use vendor_credit::vendor_credit;

#[path = "../../../shared/tags.rs"]
mod tags;
#[path = "../../../shared/vendor_credit.rs"]
mod vendor_credit;

billcraft_guest::entry_points!(|operation, input: &[u8]| tags::run(
    operation,
    input,
    test_connection,
    deliver
));

/// The `maxCalls` of the endpoint for tags in the manifest.
const MAX_TAGS: usize = 32;

fn test_connection() -> Reply {
    Ok("API key saved; it is checked on the first export".into())
}

/// Tags the saved voucher. sevdesk adds the tags that it does not have. The voucher exists already, so
/// a failure only leads to a note.
fn tag_voucher(voucher: &Value, names: &[&str]) -> Option<String> {
    let id = &voucher["id"];
    let id = id.as_u64().or_else(|| text(id).parse().ok());
    let Some(id) = id else {
        return note(names, "sevdesk did not return the ID of the voucher");
    };
    let mut missing = vec![];
    let mut reason = String::new();
    for (index, &name) in names.iter().enumerate() {
        let tag = json!({"name": name, "object": {"id": id, "objectName": "Voucher"}});
        let failure = if index == MAX_TAGS {
            format!("BillCraft sends {MAX_TAGS} tags at most")
        } else {
            match http("tag", tag, Value::Null) {
                Err(failure) => format!("Adding tags failed: {}", failure.message()),
                Ok(reply) => match status(&reply) {
                    200..=299 => continue,
                    code @ (401 | 403 | 429) => format!("Adding tags failed with status {code}"),
                    code => {
                        reason = format!("Adding tags failed with status {code}");
                        missing.push(name);
                        continue;
                    }
                },
            }
        };
        missing.extend(&names[index..]);
        reason = failure;
        break;
    }
    note(&missing, &reason)
}

fn deliver(input: &Value) -> Delivery {
    let (doc, id) = document(input);
    // The upload is temporary, so a failure before the voucher is saved never leaves a record.
    let uploaded = http("upload", Value::Null, attachment(&doc["filename"]))
        .map_err(Failure::without_record)?;
    if status(&uploaded) >= 300 {
        return Err(Failure::rejected(
            status(&uploaded),
            format!(
                "sevdesk upload failed: {}",
                shortened(text(&uploaded["text"]), 100)
            ),
        )
        .without_record());
    }
    let upload = response_json(&uploaded);
    let filename = upload["objects"]["filename"].as_str().ok_or_else(|| {
        Failure::new(
            "temporary_failure",
            "sevdesk upload did not return filename",
        )
    })?;
    let date = chrono::NaiveDate::parse_from_str(text(&doc["date"]), "%Y-%m-%d")
        .map(|date| date.format("%d.%m.%Y").to_string())
        .unwrap_or_default();
    let amount = doc["amount"].as_f64();
    let rate = sevdesk_tax_rate(
        amount,
        doc["taxAmount"].as_f64().map(f64::abs),
        input["settings"]["defaultTaxRate"]
            .as_f64()
            .unwrap_or_default(),
    );
    let mut body = json!({
        "voucher": {
            "objectName": "Voucher", "mapAll": true, "voucherDate": date, "supplier": null,
            "supplierName": doc["vendor"], "description": id, "payDate": null, "status": 50,
            "taxRule": {"id": "9", "objectName": "TaxRule"}, "creditDebit": "C", "voucherType": "VOU"
        },
        "voucherPosSave": [{"objectName": "VoucherPos", "mapAll": true, "sumGross": amount.unwrap_or_default(), "taxRate": rate, "net": false}],
        "voucherPosDelete": null, "filename": filename,
    });
    if let Some(currency) = doc["currency"].as_str().filter(|c| *c != "EUR") {
        body["voucher"]["currency"] = json!(currency);
        body["voucher"]["propertyForeignCurrencyDeadline"] = json!(date);
    }
    // `description` is the voucher number, so the position has the only free text.
    if let Some(credit) = vendor_credit(doc) {
        body["voucherPosSave"][0]["comment"] = json!(credit);
    }
    let saved = http("save", body, Value::Null)?;
    if !matches!(status(&saved), 200 | 201) {
        let message = format!(
            "sevdesk voucher creation failed: {}",
            shortened(text(&saved["text"]), 100)
        );
        return Err(match status(&saved) {
            // The voucher may have been saved anyway. Without a code, BillCraft records a
            // possible partial delivery, because the upload succeeded.
            408 | 500..=599 => message.into(),
            code => Failure::rejected(code, message),
        });
    }
    let result = response_json(&saved);
    let voucher = &result["objects"]["voucher"];
    let reference = voucher["voucherNumber"]
        .as_str()
        .or(voucher["id"].as_str())
        .unwrap_or("created");
    Ok((reference.into(), tag_voucher(voucher, &tag_names(doc))))
}

fn sevdesk_tax_rate(amount: Option<f64>, tax: Option<f64>, default_rate: f64) -> f64 {
    let fallback = if (0.0..=100.0).contains(&default_rate) {
        (default_rate * 100.0).round() / 100.0
    } else {
        0.0
    };
    if tax == Some(0.0) {
        return 0.0;
    }
    let (Some(amount), Some(tax)) = (amount, tax) else {
        return fallback;
    };
    if !amount.is_finite() || amount <= tax || tax < 0.0 {
        return fallback;
    }
    let rate = tax / (amount - tax) * 100.0;
    let nearest = [0.0f64, 7.0, 10.0, 13.0, 19.0, 20.0]
        .into_iter()
        .fold(0.0, |best, candidate| {
            if (candidate - rate).abs() < (best - rate).abs() {
                candidate
            } else {
                best
            }
        });
    if (nearest - rate).abs() <= 0.5 {
        nearest
    } else {
        fallback
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use billcraft_guest::exporter::testing::with_host;

    fn input() -> Value {
        json!({"settings": {"defaultTaxRate": 20}, "documents": [{
            "id": "d1", "invoiceId": "INV-1", "vendor": "Example", "date": "2026-12-24",
            "amount": 119.0, "taxAmount": 19.0, "currency": "USD", "filename": "invoice.pdf",
        }]})
    }

    #[test]
    fn uploads_the_pdf_and_saves_a_voucher() {
        let (result, requests) = with_host(
            [
                json!({"status": 200, "text": r#"{"objects":{"filename":"stored.pdf"}}"#}),
                json!({"status": 201, "text": r#"{"objects":{"voucher":{"id":"42"}}}"#}),
            ],
            || deliver(&input()),
        );
        assert_eq!(result, Ok(("42".into(), None)));
        assert_eq!(requests[0]["endpoint"], "upload");
        assert_eq!(
            requests[0]["multipart"],
            json!({"field": "file", "filename": "invoice.pdf"})
        );
        assert_eq!(requests[1]["endpoint"], "save");
        let body = &requests[1]["json"];
        assert_eq!(body["filename"], "stored.pdf");
        assert_eq!(body["voucher"]["voucherDate"], "24.12.2026");
        assert_eq!(body["voucher"]["description"], "INV-1");
        assert_eq!(body["voucher"]["currency"], "USD");
        assert_eq!(body["voucherPosSave"][0]["sumGross"], 119.0);
        assert_eq!(body["voucherPosSave"][0]["taxRate"], 19.0);
    }

    #[test]
    fn a_name_from_a_register_has_its_source_in_the_comment() {
        let saved = |input: Value| {
            let replies = [
                json!({"status": 200, "text": r#"{"objects":{"filename":"stored.pdf"}}"#}),
                json!({"status": 201, "text": "{}"}),
            ];
            with_host(replies, || deliver(&input)).1[1]["json"].clone()
        };
        let plain = saved(input());
        assert!(plain["voucherPosSave"][0].get("comment").is_none());
        let mut input = input();
        input["documents"][0]["vendorSource"] = json!({"source": "Register", "jurisdiction": "AT",
            "namespace": "firmenbuch", "id": "123a", "retrievedAt": "2026-12-30T09:15:00Z",
            "nameChanged": false});
        let mut credited = saved(input);
        let position = credited["voucherPosSave"][0].as_object_mut().unwrap();
        assert_eq!(
            position.remove("comment").unwrap(),
            "Source of the name \"Example\": Register (firmenbuch 123a, looked up on 2026-12-30)."
        );
        // Nothing else changes.
        assert_eq!(credited, plain);
    }

    /// Saves a voucher with these tags. Returns the note and the requests for tags.
    fn tagged(names: &[&str], voucher: &str, replies: Vec<Value>) -> (Option<String>, Vec<Value>) {
        let mut input = input();
        let tags: Vec<_> = names.iter().map(|name| json!({"name": name})).collect();
        input["documents"][0]["classification"] = json!({"tags": tags});
        let saved = format!(r#"{{"objects":{{"voucher":{voucher}}}}}"#);
        let replies = [
            json!({"status": 200, "text": r#"{"objects":{"filename":"stored.pdf"}}"#}),
            json!({"status": 201, "text": saved}),
        ]
        .into_iter()
        .chain(replies);
        let (result, requests) = with_host(replies, || deliver(&input));
        (result.unwrap().1, requests[2..].to_vec())
    }

    #[test]
    fn the_voucher_gets_the_tags_of_the_invoice() {
        let ok = json!({"status": 201, "text": "{}"});
        for voucher in [r#"{"id":"42"}"#, r#"{"id":42}"#] {
            let (note, requests) = tagged(&["A", "B"], voucher, vec![ok.clone(), ok.clone()]);
            assert_eq!(note, None);
            for (request, name) in requests.iter().zip(["A", "B"]) {
                assert_eq!(request["endpoint"], "tag");
                let voucher = json!({"id": 42, "objectName": "Voucher"});
                assert_eq!(request["json"], json!({"name": name, "object": voucher}));
            }
        }
    }

    #[test]
    fn failed_tags_do_not_fail_the_voucher() {
        let voucher = r#"{"id":"42"}"#;
        let ok = json!({"status": 201, "text": "{}"});
        for (replies, expected) in [
            (
                vec![json!({"status": 403})],
                "tags A, B. Adding tags failed with status 403",
            ),
            (
                vec![json!({"status": 500}), ok.clone()],
                "tag A. Adding tags failed with status 500",
            ),
            (
                vec![
                    ok,
                    json!({"error": "no answer", "code": "partial_delivery"}),
                ],
                "tag B. Adding tags failed: no answer",
            ),
        ] {
            let (note, _) = tagged(&["A", "B"], voucher, replies);
            assert_eq!(note.unwrap(), format!("Sent without the {expected}"));
        }
        let (note, _) = tagged(&["A"], "{}", vec![]);
        assert_eq!(
            note.unwrap(),
            "Sent without the tag A. sevdesk did not return the ID of the voucher"
        );
    }

    #[test]
    fn many_tags_stay_within_the_limit_of_the_manifest() {
        let manifest: Value = serde_json::from_str(include_str!("../manifest.json")).unwrap();
        let endpoint = &manifest["hostCapability"]["endpoints"]["tag"];
        assert_eq!(endpoint["maxCalls"], MAX_TAGS);
        let replies = vec![json!({"status": 201}); MAX_TAGS];
        let (note, _) = tagged(&["T"; MAX_TAGS + 1], r#"{"id":"42"}"#, replies);
        assert_eq!(
            note.unwrap(),
            "Sent without the tag T. BillCraft sends 32 tags at most"
        );
    }

    fn failure(replies: impl IntoIterator<Item = Value>) -> Failure {
        with_host(replies, || deliver(&input())).0.unwrap_err()
    }

    fn save_failure(reply: Value) -> Failure {
        failure([
            json!({"status": 200, "text": r#"{"objects":{"filename":"stored.pdf"}}"#}),
            reply,
        ])
    }

    #[test]
    fn failed_uploads_are_never_partial_deliveries() {
        for (status, code) in [
            (400, "permanent_failure"),
            (401, "authentication_failed"),
            (429, "rate_limited"),
            (500, "temporary_failure"),
            (502, "temporary_failure"),
            (503, "service_unavailable"),
            (504, "temporary_failure"),
            (524, "temporary_failure"),
        ] {
            assert_eq!(
                failure([json!({"status": status, "text": "denied"})]),
                Failure::new(code, "sevdesk upload failed: denied")
            );
        }
        for (host, code) in [
            ("service_unavailable", "service_unavailable"),
            ("partial_delivery", "temporary_failure"),
        ] {
            assert_eq!(
                failure([json!({"error": "no answer", "code": host})]),
                Failure::new(code, "no answer")
            );
        }
        assert_eq!(failure([json!({"error": "denied"})]), "denied".into());
        assert_eq!(
            failure([json!({"status": 200, "text": "{}"})]),
            Failure::new(
                "temporary_failure",
                "sevdesk upload did not return filename"
            )
        );
    }

    #[test]
    fn rejected_vouchers_get_the_code_of_their_status() {
        for (status, code) in [
            (401, "authentication_failed"),
            (422, "permanent_failure"),
            (302, "invalid_configuration"),
            (429, "rate_limited"),
        ] {
            assert_eq!(
                save_failure(json!({"status": status, "text": "bad"})),
                Failure::new(code, "sevdesk voucher creation failed: bad")
            );
        }
    }

    #[test]
    fn saves_with_an_unclear_outcome_get_no_code() {
        for status in [202, 408, 500, 502, 503, 504, 524] {
            assert_eq!(
                save_failure(json!({"status": status, "text": "bad"})),
                "sevdesk voucher creation failed: bad".into(),
                "{status}"
            );
        }
    }

    #[test]
    fn unanswered_saves_keep_the_code_of_the_host() {
        assert_eq!(
            save_failure(json!({"error": "no answer", "code": "partial_delivery"})),
            Failure::new("partial_delivery", "no answer")
        );
        assert_eq!(save_failure(json!({"error": "denied"})), "denied".into());
    }

    #[test]
    fn tax_rate_uses_the_default_when_it_cannot_be_derived() {
        assert_eq!(sevdesk_tax_rate(Some(120.0), Some(20.0), 0.0), 20.0);
        assert_eq!(sevdesk_tax_rate(Some(100.0), Some(0.0), 19.0), 0.0);
        assert_eq!(sevdesk_tax_rate(Some(100.0), None, 19.0), 19.0);
        assert_eq!(sevdesk_tax_rate(Some(100.0), Some(30.0), 7.0), 7.0);
        assert_eq!(sevdesk_tax_rate(None, None, 101.0), 0.0);
    }
}
