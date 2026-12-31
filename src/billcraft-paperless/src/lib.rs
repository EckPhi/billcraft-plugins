use billcraft_guest::exporter::{
    document, exchange, http, response_json, shortened, status, text, Failure, Reply,
};
use serde_json::{json, Value};
use tags::{note, tag_names, Delivery};

#[path = "../../../shared/tags.rs"]
mod tags;

billcraft_guest::entry_points!(|operation, input: &[u8]| tags::run(
    operation,
    input,
    test_connection,
    deliver
));

/// The `maxCalls` of the endpoints for tags in the manifest.
const MAX_TAGS: usize = 32;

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
        200..=299 => match find_tag("BillCraft").map(|reply| status(&reply)) {
            Ok(403) => Ok(
                "Connected. Invoices are sent without their tags, because the Paperless user may \
                 not view tags"
                    .into(),
            ),
            _ => Ok("Connected".into()),
        },
        code @ 300..=399 => Err(redirected(code).into()),
        code => Err(format!("Connection failed with status {code}").into()),
    }
}

fn find_tag(name: &str) -> Result<Value, Failure> {
    exchange(json!({"op": "http", "endpoint": "findTag", "query": {"name__iexact": name}}))
}

/// Finds the tags in Paperless and adds the ones that it does not have. Returns their IDs, and a
/// note about the tags that the document does not get. Nothing here fails the export.
fn paperless_tags(names: &[&str]) -> (Vec<String>, Option<String>) {
    let mut ids = vec![];
    let mut missing = vec![];
    let mut reason = String::new();
    let mut may_add = true;
    for (index, &name) in names.iter().enumerate() {
        let stop = if index == MAX_TAGS {
            format!("BillCraft sends {MAX_TAGS} tags at most")
        } else {
            match find_tag(name) {
                Err(failure) => format!("Looking up tags failed: {}", failure.message()),
                Ok(reply) => match status(&reply) {
                    200..=299 => {
                        let found = response_json(&reply);
                        // A reply that BillCraft had to cut does not say that there is no such tag.
                        let Some(found) = found["results"].as_array() else {
                            missing.push(name);
                            reason = "Paperless did not return a list of tags".into();
                            continue;
                        };
                        // Users can have tags of their own whose names only differ in case.
                        let exact = found.iter().find(|tag| tag["name"] == name);
                        let id = exact.or(found.first()).and_then(|tag| tag["id"].as_u64());
                        if let Some(id) = id {
                            ids.push(id.to_string());
                        } else if !may_add {
                            missing.push(name);
                        } else {
                            match add_tag(name) {
                                Ok(id) => ids.push(id),
                                Err(error) => {
                                    may_add = error.may_add;
                                    reason = error.reason;
                                    missing.push(name);
                                }
                            }
                        }
                        continue;
                    }
                    401 | 403 => "The Paperless user may not view tags".into(),
                    code => format!("Looking up tags failed with status {code}"),
                },
            }
        };
        missing.extend(&names[index..]);
        reason = stop;
        break;
    }
    (ids, note(&missing, &reason))
}

struct NotAdded {
    reason: String,
    /// Whether adding another tag can work.
    may_add: bool,
}

fn add_tag(name: &str) -> Result<String, NotAdded> {
    // Without a matching algorithm, Paperless does not give the tag to other documents by itself.
    let tag = json!({"name": name, "matching_algorithm": 0});
    let reply = http("addTag", tag, Value::Null).map_err(|failure| NotAdded {
        reason: format!("Adding tags to Paperless failed: {}", failure.message()),
        may_add: false,
    })?;
    match status(&reply) {
        200..=299 => response_json(&reply)["id"]
            .as_u64()
            .map(|id| id.to_string())
            .ok_or_else(|| NotAdded {
                reason: "Paperless did not return the added tag".into(),
                may_add: true,
            }),
        401 | 403 => Err(NotAdded {
            reason: "The Paperless user may not add new tags".into(),
            may_add: false,
        }),
        code => Err(NotAdded {
            reason: format!(
                "Adding tags to Paperless failed with status {code}: {}",
                shortened(text(&reply["text"]), 200)
            ),
            may_add: true,
        }),
    }
}

fn deliver(input: &Value) -> Delivery {
    let (doc, id) = document(input);
    let clean = |value: &str| {
        value
            .chars()
            .map(|c| if c.is_ascii_alphanumeric() { c } else { '-' })
            .collect::<String>()
    };
    let vendor = text(&doc["vendor"]);
    let mut fields = json!({"title": format!("{vendor} - {id}"), "created": doc["date"]});
    let (tags, note) = paperless_tags(&tag_names(doc));
    if !tags.is_empty() {
        fields["tags"] = json!(tags);
    }
    let response = http(
        "send",
        Value::Null,
        json!({
            "field": "document", "filename": format!("{}-{}.pdf", clean(vendor), clean(id)),
            "fields": fields,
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
    Ok((body.trim_matches('"').into(), note))
}

#[cfg(test)]
mod tests {
    use super::*;
    use billcraft_guest::exporter::testing::with_host;

    #[test]
    fn connection_test_reports_the_status() {
        for (code, expected) in [
            (401, Err("Invalid API token".into())),
            (301, Err(redirected(301).into())),
            (302, Err(redirected(302).into())),
            (500, Err("Connection failed with status 500".into())),
        ] {
            let (result, requests) = with_host([json!({"status": code})], test_connection);
            assert_eq!(result, expected);
            assert_eq!(requests[0]["endpoint"], "probe");
        }
        for (code, expected) in [(200, "Connected"), (500, "Connected"), (403, NO_TAGS)] {
            let replies = [json!({"status": 200}), json!({"status": code})];
            let (result, requests) = with_host(replies, test_connection);
            assert_eq!(result, Ok(expected.into()));
            assert_eq!(requests[1]["endpoint"], "findTag");
        }
    }

    const NO_TAGS: &str = "Connected. Invoices are sent without their tags, because the Paperless \
                           user may not view tags";

    fn tagged(names: &[&str]) -> Value {
        let tags: Vec<_> = names
            .iter()
            .map(|name| json!({"id": "t", "name": name}))
            .collect();
        json!({"documents": [{"id": "d1", "classification": {"tags": tags}}]})
    }

    fn found(tags: Value) -> Value {
        json!({"status": 200, "text": json!({"results": tags}).to_string()})
    }

    fn sent() -> Value {
        json!({"status": 200, "text": "\"task-1\""})
    }

    /// Returns the tags of the upload and the note.
    fn deliver_tags(names: &[&str], replies: Vec<Value>) -> (Value, Option<String>, Vec<Value>) {
        let input = tagged(names);
        let replies = replies.into_iter().chain([sent()]);
        let (result, mut requests) = with_host(replies, || deliver(&input));
        let (reference, note) = result.unwrap();
        assert_eq!(reference, "task-1");
        let upload = requests.pop().unwrap();
        (
            upload["multipart"]["fields"]["tags"].clone(),
            note,
            requests,
        )
    }

    #[test]
    fn uploads_with_existing_and_new_tags() {
        let (tags, note, requests) = deliver_tags(
            &["Office", "House 1"],
            vec![
                found(json!([{"id": 3, "name": "office"}, {"id": 4, "name": "Office"}])),
                found(json!([])),
                json!({"status": 201, "text": r#"{"id":9}"#}),
            ],
        );
        assert_eq!((tags, note), (json!(["4", "9"]), None));
        assert_eq!(requests[0]["endpoint"], "findTag");
        assert_eq!(requests[0]["query"], json!({"name__iexact": "Office"}));
        assert_eq!(requests[2]["endpoint"], "addTag");
        assert_eq!(
            requests[2]["json"],
            json!({"name": "House 1", "matching_algorithm": 0})
        );
        // Another spelling is the same tag.
        let other = vec![found(json!([{"id": 3, "name": "office"}]))];
        assert_eq!(deliver_tags(&["Office"], other).0, json!(["3"]));
    }

    #[test]
    fn a_user_without_rights_for_tags_can_still_upload() {
        let denied = || json!({"status": 403, "text": "no"});
        let (tags, note, _) = deliver_tags(&["A", "B"], vec![denied()]);
        assert_eq!(tags, Value::Null);
        assert_eq!(
            note.unwrap(),
            "Sent without the tags A, B. The Paperless user may not view tags"
        );
        // After the first refusal, the other tags are only looked up.
        let (tags, note, _) = deliver_tags(
            &["A", "B", "C"],
            vec![
                found(json!([])),
                denied(),
                found(json!([])),
                found(json!([{"id": 5, "name": "C"}])),
            ],
        );
        assert_eq!(tags, json!(["5"]));
        assert_eq!(
            note.unwrap(),
            "Sent without the tags A, B. The Paperless user may not add new tags"
        );
    }

    #[test]
    fn failed_tag_requests_do_not_fail_the_upload() {
        for (replies, tags, reason) in [
            (
                vec![json!({"status": 500, "text": "down"})],
                Value::Null,
                "tags A, B. Looking up tags failed with status 500",
            ),
            (
                vec![json!({"error": "no answer", "code": "service_unavailable"})],
                Value::Null,
                "tags A, B. Looking up tags failed: no answer",
            ),
            (
                vec![
                    found(json!([])),
                    json!({"status": 400, "text": "too long"}),
                    found(json!([])),
                    json!({"status": 201, "text": r#"{"id":9}"#}),
                ],
                json!(["9"]),
                "tag A. Adding tags to Paperless failed with status 400: too long",
            ),
            (
                vec![
                    found(json!([])),
                    json!({"error": "no answer", "code": "partial_delivery"}),
                    found(json!([])),
                ],
                Value::Null,
                "tags A, B. Adding tags to Paperless failed: no answer",
            ),
            (
                vec![
                    json!({"status": 200, "text": "{\"results\": [{\"id\": 1"}),
                    found(json!([{"id": 9, "name": "B"}])),
                ],
                json!(["9"]),
                "tag A. Paperless did not return a list of tags",
            ),
        ] {
            let (sent, note, _) = deliver_tags(&["A", "B"], replies);
            assert_eq!(sent, tags);
            assert_eq!(note.unwrap(), format!("Sent without the {reason}"));
        }
    }

    #[test]
    fn a_long_list_of_missing_tags_keeps_the_reason() {
        let names = vec!["x".repeat(500); 32];
        let names: Vec<_> = names.iter().map(String::as_str).collect();
        let note = deliver_tags(&names, vec![json!({"status": 403})])
            .1
            .unwrap();
        assert!(note.len() < 500);
        assert!(note.ends_with(", and 27 more. The Paperless user may not view tags"));
    }

    #[test]
    fn many_tags_stay_within_the_limit_of_the_manifest() {
        let manifest: Value = serde_json::from_str(include_str!("../manifest.json")).unwrap();
        let endpoints = &manifest["hostCapability"]["endpoints"];
        for name in ["findTag", "addTag"] {
            assert_eq!(endpoints[name]["maxCalls"], MAX_TAGS);
        }
        let names: Vec<_> = (0..=MAX_TAGS).map(|n| format!("T{n}")).collect();
        let names: Vec<_> = names.iter().map(String::as_str).collect();
        let replies = vec![found(json!([{"id": 1, "name": "x"}])); MAX_TAGS];
        let (tags, note, _) = deliver_tags(&names, replies);
        assert_eq!(tags.as_array().unwrap().len(), MAX_TAGS);
        assert_eq!(
            note.unwrap(),
            "Sent without the tag T32. BillCraft sends 32 tags at most"
        );
    }

    #[test]
    fn the_reply_has_the_note() {
        let run = |replies: Vec<Value>| {
            let input = serde_json::to_vec(&tagged(&["A"])).unwrap();
            let reply = with_host(replies, || tags::run(2, &input, test_connection, deliver));
            serde_json::from_slice::<Value>(&reply.0).unwrap()
        };
        let known = found(json!([{"id": 1, "name": "A"}]));
        assert_eq!(run(vec![known, sent()]), json!({"reference": "task-1"}));
        assert_eq!(
            run(vec![json!({"status": 403}), sent()]),
            json!({
                "reference": "task-1",
                "note": "Sent without the tag A. The Paperless user may not view tags",
            })
        );
    }

    #[test]
    fn uploads_the_pdf_with_its_title_and_date() {
        let input = json!({"documents": [{
            "id": "d1", "invoiceId": "INV/1", "vendor": "Example & Co", "date": "2026-12-24",
        }]});
        let (result, requests) = with_host([json!({"status": 200, "text": "\"task-1\""})], || {
            deliver(&input)
        });
        assert_eq!(result, Ok(("task-1".into(), None)));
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
