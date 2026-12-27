use billcraft_guest::supplier::outcome;
use serde_json::{json, Map, Value};

const SOURCE: &str = "European Commission VIES";
const NAMESPACE: &str = "vat";
/// BillCraft rejects a result with a longer value.
const MAX_VALUE: usize = 1024;
const MAX_REFERENCE: usize = 300;

/// The match fields of the query and their names in the VIES request.
const DETAILS: [(&str, &str); 5] = [
    ("legal_name", "traderName"),
    ("street", "traderStreet"),
    ("postal_code", "traderPostalCode"),
    ("city", "traderCity"),
    ("company_type", "traderCompanyType"),
];

billcraft_guest::supplier!(include_str!("../manifest.json"), |input| lookup(
    input,
    |body| billcraft_guest::supplier::https_request("check", body)
));

/// The structures from the Commission's FAQ, without the country prefix. As there, 9 is a digit,
/// L a letter, X a letter or digit, and S a letter, digit, + or *. Other characters are literal.
fn formats(country: &str) -> &'static [&'static str] {
    match country {
        "AT" => &["U99999999"],
        "BE" => &["0999999999", "1999999999"],
        "BG" => &["999999999", "9999999999"],
        "CY" => &["99999999L"],
        "CZ" => &["99999999", "999999999", "9999999999"],
        "DE" | "EE" | "EL" | "PT" => &["999999999"],
        "DK" | "FI" | "HU" | "LU" | "MT" | "SI" => &["99999999"],
        // The first and last characters cannot both be digits.
        "ES" => &["L9999999X", "99999999L"],
        "FR" => &["XX999999999"],
        "HR" | "IT" | "LV" => &["99999999999"],
        "IE" => &["9S99999L", "9999999LL"],
        "LT" => &["999999999", "999999999999"],
        // The FAQ allows any 12 characters. This is the structure from the Dutch tax administration.
        "NL" => &["999999999B99"],
        "PL" | "SK" => &["9999999999"],
        "RO" => &[
            "99",
            "999",
            "9999",
            "99999",
            "999999",
            "9999999",
            "99999999",
            "999999999",
            "9999999999",
        ],
        // The FAQ allows any 12 digits. The Swedish Tax Agency says that the last two are always 01.
        "SE" => &["999999999901"],
        "XI" => &["999999999", "999999999999", "GD999", "HA999"],
        _ => &[],
    }
}

/// Splits a VAT number into the country and the number that VIES expects.
fn split(vat: &str) -> Option<(&str, &str)> {
    let (country, number) = vat.split_at_checked(2)?;
    let fits = |format: &&str| {
        format.len() == number.len()
            && format
                .bytes()
                .zip(number.bytes())
                .all(|(kind, c)| match kind {
                    b'9' => c.is_ascii_digit(),
                    b'L' => c.is_ascii_uppercase(),
                    b'X' => c.is_ascii_uppercase() || c.is_ascii_digit(),
                    b'S' => {
                        c.is_ascii_uppercase() || c.is_ascii_digit() || matches!(c, b'+' | b'*')
                    }
                    literal => c == literal,
                })
    };
    formats(country)
        .iter()
        .any(fits)
        .then_some((country, number))
}

fn lookup(input: &[u8], send: impl FnOnce(&[u8]) -> Option<String>) -> Value {
    let Ok(input) = serde_json::from_slice::<Value>(input) else {
        return outcome("service_error", vec![]);
    };
    let query = &input["query"];
    let (Some(jurisdiction), Some(vat)) = (query["jurisdiction"].as_str(), query["value"].as_str())
    else {
        return outcome("service_error", vec![]);
    };
    if query["kind"] != "identifier" || query["namespace"] != NAMESPACE {
        return outcome("service_error", vec![]);
    }
    let Some((country, number)) = split(vat).filter(|(country, _)| *country == jurisdiction) else {
        return outcome("not_checked", vec![]);
    };
    let mut request = Map::new();
    request.insert("countryCode".into(), country.into());
    request.insert("vatNumber".into(), number.into());
    if let Some(requester) = query["requester_vat"].as_str() {
        let Some((country, number)) = split(requester) else {
            return outcome("not_checked", vec![]);
        };
        request.insert("requesterMemberStateCode".into(), country.into());
        request.insert("requesterNumber".into(), number.into());
    }
    for detail in query["match_fields"].as_array().into_iter().flatten() {
        if let Some((_, key)) = DETAILS.iter().find(|(field, _)| detail["field"] == *field) {
            request.insert((*key).into(), detail["value"].clone());
        }
    }
    let request = Value::Object(request);
    let Some(reply) = send(request.to_string().as_bytes()) else {
        return outcome("unavailable", vec![]);
    };
    let Ok(reply) = serde_json::from_str::<Value>(&reply) else {
        return outcome("service_error", vec![]);
    };
    if let Some(failure) = failure(&reply) {
        return failure;
    }
    checked(&request, &reply, vat, &input["retrieved_at"])
        .unwrap_or_else(|| outcome("service_error", vec![]))
}

/// VIES reports errors with HTTP 200. Of several codes, the one with the widest pause counts.
fn failure(reply: &Value) -> Option<Value> {
    let (succeeded, errors) = (&reply["actionSucceed"], &reply["errorWrappers"]);
    // A malformed envelope may hide an error, so do not read the validity. Missing keys are fine.
    if !(succeeded.is_null() || succeeded.is_boolean()) || !(errors.is_null() || errors.is_array())
    {
        return Some(outcome("service_error", vec![]));
    }
    let errors = errors.as_array();
    if *succeeded != false && errors.is_none_or(|errors| errors.is_empty()) {
        return None;
    }
    let widest = errors
        .into_iter()
        .flatten()
        .map(|error| classify(error["error"].as_str().unwrap_or_default()))
        .max()
        .unwrap_or(Failure::Unknown);
    let mut result = outcome(
        match widest {
            Failure::Rejected => "not_checked",
            Failure::Unknown => "service_error",
            _ => "unavailable",
        },
        vec![],
    );
    if let Failure::Country(seconds) | Failure::Service(seconds) = widest {
        result["retry_after_seconds"] = seconds.into();
        result["retry_scope"] = match widest {
            Failure::Service(_) => "service",
            _ => "jurisdiction",
        }
        .into();
    }
    Some(result)
}

/// In ascending order of precedence. The pauses are in seconds.
#[derive(PartialEq, Eq, PartialOrd, Ord)]
enum Failure {
    Rejected,
    Unknown,
    Unavailable,
    Country(u32),
    Service(u32),
}

/// VIES publishes no waiting times, so the pauses are estimates. BillCraft allows up to an hour.
fn classify(code: &str) -> Failure {
    match code {
        "INVALID_INPUT" | "INVALID_REQUESTER_INFO" => Failure::Rejected,
        "TIMEOUT" | "VAT_BLOCKED" => Failure::Unavailable,
        "MS_MAX_CONCURRENT_REQ" | "MS_MAX_CONCURRENT_REQ_TIME" => Failure::Country(60),
        "MS_UNAVAILABLE" => Failure::Country(300),
        "GLOBAL_MAX_CONCURRENT_REQ" | "GLOBAL_MAX_CONCURRENT_REQ_TIME" => Failure::Service(60),
        "SERVICE_UNAVAILABLE" | "SERVER_BUSY" => Failure::Service(300),
        "IP_BLOCKED" => Failure::Service(3600),
        _ => Failure::Unknown,
    }
}

/// Joins the lines of a value. Placeholders such as `---` count as missing.
fn text(value: &Value) -> Option<String> {
    let lines: Vec<_> = value
        .as_str()?
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .collect();
    let value = lines.join(", ");
    (value.len() <= MAX_VALUE && value.chars().any(char::is_alphanumeric)).then_some(value)
}

/// Maps a conclusive reply. Returns `None` if it does not answer the request.
fn checked(request: &Value, reply: &Value, vat: &str, retrieved_at: &Value) -> Option<Value> {
    if ["countryCode", "vatNumber"]
        .iter()
        .any(|key| reply[key] != request[key])
    {
        return None;
    }
    let validity = if reply["valid"].as_bool()? {
        "valid"
    } else {
        "invalid"
    };
    let registration = json!({"source": SOURCE, "jurisdiction": request["countryCode"],
        "namespace": NAMESPACE, "id": vat, "kind": "vat_registration"});
    let observation = |field: &str, value: String, origin: &str| {
        json!({"field": field, "value": value, "origin": origin, "provenance": registration,
            "retrieved_at": retrieved_at, "effective_from": null, "effective_to": null,
            "retention": "transient"})
    };
    // The trader fields repeat the request, so they say nothing about the registered details.
    let repeated = |key: &str| text(&reply[key]).filter(|_| reply[key] == request[key]);
    let locality: Vec<_> = ["traderPostalCode", "traderCity"]
        .into_iter()
        .filter_map(repeated)
        .collect();
    let address: Vec<_> = repeated("traderStreet")
        .into_iter()
        .chain((!locality.is_empty()).then(|| locality.join(" ")))
        .collect();
    let observations: Vec<_> = [
        ("legal_name", text(&reply["name"]), "returned"),
        ("registered_office", text(&reply["address"]), "returned"),
        ("legal_name", repeated("traderName"), "echoed"),
        (
            "registered_office",
            text(&address.join(", ").into()),
            "echoed",
        ),
    ]
    .into_iter()
    .filter_map(|(field, value, origin)| Some(observation(field, value?, origin)))
    .collect();
    let matches: Vec<_> = DETAILS
        .iter()
        .filter(|(_, key)| request.get(key).is_some())
        .map(|(field, key)| {
            let result = match reply[format!("{key}Match")].as_str() {
                Some("VALID") => "valid",
                Some("INVALID") => "invalid",
                _ => "not_processed",
            };
            json!({"field": field, "result": result})
        })
        .collect();
    let reference = reply["requestIdentifier"]
        .as_str()
        .map(str::trim)
        .filter(|reference| !reference.is_empty() && reference.len() <= MAX_REFERENCE);
    let mut result = outcome("checked", vec![]);
    result["vat"] = json!({"validity": validity, "registration": registration,
        "checked_at": retrieved_at, "request_reference": reference, "matches": matches,
        "respondent_observations": observations, "retention": "transient"});
    Some(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: &str = "2026-12-27T12:00:00Z";

    fn query(vat: &str) -> Value {
        json!({"kind": "identifier", "namespace": "vat", "jurisdiction": &vat[..2], "value": vat})
    }

    fn run(query: &Value, send: impl FnOnce(Value) -> Option<String>) -> Value {
        let input = json!({"query": query, "retrieved_at": NOW}).to_string();
        lookup(input.as_bytes(), |body| {
            send(serde_json::from_slice(body).unwrap())
        })
    }

    fn check(vat: &str, reply: Value) -> Value {
        run(&query(vat), |_| Some(reply.to_string()))
    }

    fn unsent(query: &Value) -> Value {
        run(query, |body| panic!("Unexpected request {body}"))
    }

    fn errors(codes: &[&str]) -> Value {
        let errors: Vec<_> = codes.iter().map(|code| json!({"error": code})).collect();
        json!({"actionSucceed": false, "errorWrappers": errors})
    }

    fn observed(result: &Value) -> Vec<[&str; 3]> {
        result["vat"]["respondent_observations"]
            .as_array()
            .unwrap()
            .iter()
            .map(|item| ["field", "value", "origin"].map(|key| item[key].as_str().unwrap()))
            .collect()
    }

    fn spanish() -> Value {
        let mut query = query("ESB00000000");
        query["match_fields"] = json!([
            {"field": "legal_name", "value": "Example S.L."},
            {"field": "street", "value": "Calle Ejemplo 1"},
            {"field": "postal_code", "value": "28001"},
            {"field": "city", "value": "Madrid"},
            {"field": "company_type", "value": "ES-3"},
        ]);
        query
    }

    #[test]
    fn sends_only_the_split_number_and_reports_validity() {
        for (valid, validity) in [(true, "valid"), (false, "invalid")] {
            let result = run(&query("ATU00000001"), |body| {
                let number = json!({"countryCode": "AT", "vatNumber": "U00000001"});
                assert_eq!(body, number);
                let mut reply = number;
                reply["valid"] = valid.into();
                reply["requestIdentifier"] = "".into();
                Some(reply.to_string())
            });
            assert_eq!(result["status"], "checked");
            assert_eq!(result["vat"]["validity"], validity);
            assert_eq!(result["vat"]["registration"]["id"], "ATU00000001");
            assert_eq!(result["vat"]["registration"]["jurisdiction"], "AT");
            assert_eq!(result["vat"]["checked_at"], NOW);
            assert!(result["vat"]["request_reference"].is_null());
            assert_eq!(result["vat"]["matches"], json!([]));
            assert_eq!(result["vat"]["respondent_observations"], json!([]));
        }
    }

    #[test]
    fn splits_the_requester_and_passes_on_the_reference() {
        let mut query = query("DE000000001");
        query["requester_vat"] = "ELL".into();
        assert_eq!(unsent(&query)["status"], "not_checked");
        query["requester_vat"] = "ATU00000009".into();
        let result = run(&query, |body| {
            assert_eq!(
                body,
                json!({"countryCode": "DE", "vatNumber": "000000001",
                    "requesterMemberStateCode": "AT", "requesterNumber": "U00000009"})
            );
            let reply = json!({"countryCode": "DE", "vatNumber": "000000001", "valid": true,
                "requestIdentifier": "reference-1", "name": "---", "address": "---"});
            Some(reply.to_string())
        });
        assert_eq!(result["vat"]["request_reference"], "reference-1");
        assert_eq!(result["vat"]["respondent_observations"], json!([]));
    }

    #[test]
    fn returns_the_name_and_address_only_if_supplied() {
        let reply = |name: Value, address: Value| {
            json!({"countryCode": "FR",
            "vatNumber": "XX000000001", "valid": true, "name": name, "address": address})
        };
        let result = check(
            "FRXX000000001",
            reply(
                " Example SAS ".into(),
                "1 Rue Exemple\n75001 Paris\n".into(),
            ),
        );
        assert_eq!(
            observed(&result),
            [
                ["legal_name", "Example SAS", "returned"],
                [
                    "registered_office",
                    "1 Rue Exemple, 75001 Paris",
                    "returned"
                ],
            ]
        );
        for missing in [json!("---"), json!(""), json!(" \n"), Value::Null, json!(1)] {
            let result = check("FRXX000000001", reply(missing.clone(), missing));
            assert_eq!(result["status"], "checked");
            assert!(observed(&result).is_empty());
        }
        // BillCraft would reject the whole result.
        let result = check(
            "FRXX000000001",
            reply("A".repeat(1025).into(), "Paris".into()),
        );
        assert_eq!(
            observed(&result),
            [["registered_office", "Paris", "returned"]]
        );
    }

    #[test]
    fn reports_each_spanish_detail_separately() {
        let result = run(&spanish(), |body| {
            let mut reply = json!({"countryCode": "ES", "vatNumber": "B00000000",
                "traderName": "Example S.L.", "traderStreet": "Calle Ejemplo 1",
                "traderPostalCode": "28001", "traderCity": "Madrid", "traderCompanyType": "ES-3"});
            assert_eq!(body, reply);
            reply["valid"] = true.into();
            reply["name"] = "---".into();
            reply["traderNameMatch"] = "INVALID".into();
            reply["traderStreetMatch"] = "VALID".into();
            reply["traderPostalCodeMatch"] = "VALID".into();
            reply["traderCityMatch"] = "NOT_PROCESSED".into();
            Some(reply.to_string())
        });
        assert_eq!(result["vat"]["validity"], "valid");
        assert_eq!(
            result["vat"]["matches"],
            json!([
                {"field": "legal_name", "result": "invalid"},
                {"field": "street", "result": "valid"},
                {"field": "postal_code", "result": "valid"},
                {"field": "city", "result": "not_processed"},
                {"field": "company_type", "result": "not_processed"},
            ])
        );
        assert_eq!(
            observed(&result),
            [
                ["legal_name", "Example S.L.", "echoed"],
                [
                    "registered_office",
                    "Calle Ejemplo 1, 28001 Madrid",
                    "echoed"
                ],
            ]
        );
    }

    #[test]
    fn ignores_details_that_were_not_submitted() {
        let result = check(
            "ESB00000000",
            json!({"countryCode": "ES", "vatNumber": "B00000000", "valid": true,
                "traderName": "Someone else", "traderNameMatch": "VALID"}),
        );
        assert_eq!(result["vat"]["matches"], json!([]));
        assert!(observed(&result).is_empty());
    }

    #[test]
    fn maps_every_error_code() {
        for (code, status, seconds, scope) in [
            ("INVALID_INPUT", "not_checked", None, None),
            ("INVALID_REQUESTER_INFO", "not_checked", None, None),
            (
                "MS_UNAVAILABLE",
                "unavailable",
                Some(300),
                Some("jurisdiction"),
            ),
            (
                "MS_MAX_CONCURRENT_REQ",
                "unavailable",
                Some(60),
                Some("jurisdiction"),
            ),
            (
                "MS_MAX_CONCURRENT_REQ_TIME",
                "unavailable",
                Some(60),
                Some("jurisdiction"),
            ),
            (
                "SERVICE_UNAVAILABLE",
                "unavailable",
                Some(300),
                Some("service"),
            ),
            ("SERVER_BUSY", "unavailable", Some(300), Some("service")),
            ("IP_BLOCKED", "unavailable", Some(3600), Some("service")),
            (
                "GLOBAL_MAX_CONCURRENT_REQ",
                "unavailable",
                Some(60),
                Some("service"),
            ),
            (
                "GLOBAL_MAX_CONCURRENT_REQ_TIME",
                "unavailable",
                Some(60),
                Some("service"),
            ),
            ("TIMEOUT", "unavailable", None, None),
            ("VAT_BLOCKED", "unavailable", None, None),
            ("SOMETHING_NEW", "service_error", None, None),
        ] {
            let result = check("ATU00000001", errors(&[code]));
            assert_eq!(result["status"], status, "{code}");
            assert_eq!(result["retry_after_seconds"], json!(seconds), "{code}");
            assert_eq!(
                result.get("retry_scope").and_then(Value::as_str),
                scope,
                "{code}"
            );
            assert!(result["vat"].is_null(), "{code}");
        }
    }

    #[test]
    fn the_widest_pause_of_several_errors_counts() {
        let result = check(
            "ATU00000001",
            errors(&["IP_BLOCKED", "MS_UNAVAILABLE", "INVALID_INPUT"]),
        );
        assert_eq!(result["retry_scope"], "service");
        assert_eq!(result["retry_after_seconds"], 3600);
        let result = check("ATU00000001", errors(&["INVALID_INPUT", "SOMETHING_NEW"]));
        assert_eq!(result["status"], "service_error");
    }

    #[test]
    fn unusable_replies_never_report_validity() {
        let valid = json!({"countryCode": "AT", "vatNumber": "U00000001", "valid": true});
        let changed = |key: &str, value: Value| {
            let mut reply = valid.clone();
            reply[key] = value;
            reply
        };
        for reply in [
            changed("countryCode", "DE".into()),
            changed("vatNumber", "U00000002".into()),
            changed("valid", "false".into()),
            changed("valid", Value::Null),
            changed("actionSucceed", false.into()),
            changed("errorWrappers", json!([{}])),
            changed("actionSucceed", "false".into()),
            changed("actionSucceed", 0.into()),
            changed("errorWrappers", json!({"error": "MS_UNAVAILABLE"})),
            changed("errorWrappers", "MS_UNAVAILABLE".into()),
            json!({"actionSucceed": "false", "errorWrappers": [{"error": "MS_UNAVAILABLE"}]}),
            json!({}),
            json!([]),
        ] {
            let result = check("ATU00000001", reply.clone());
            assert_eq!(result["status"], "service_error", "{reply}");
            assert!(result["vat"].is_null());
        }
        let result = run(&query("ATU00000001"), |_| Some("<html/>".into()));
        assert_eq!(result["status"], "service_error");
        let result = run(&query("ATU00000001"), |_| None);
        assert_eq!(result["status"], "unavailable");
    }

    #[test]
    fn a_successful_reply_may_contain_an_empty_envelope() {
        for envelope in [
            json!({"actionSucceed": true, "errorWrappers": []}),
            json!({"actionSucceed": null, "errorWrappers": null}),
        ] {
            let mut reply = envelope;
            reply["countryCode"] = "AT".into();
            reply["vatNumber"] = "U00000001".into();
            reply["valid"] = true.into();
            assert_eq!(check("ATU00000001", reply)["status"], "checked");
        }
    }

    #[test]
    fn accepts_the_format_of_every_declared_country() {
        let examples = [
            ("AT", vec!["U00000000"]),
            ("BE", vec!["0000000000", "1000000000"]),
            ("BG", vec!["000000000", "0000000000"]),
            ("CY", vec!["00000000L"]),
            ("CZ", vec!["00000000", "000000000", "0000000000"]),
            ("DE", vec!["000000000"]),
            ("DK", vec!["00000000"]),
            ("EE", vec!["000000000"]),
            ("EL", vec!["000000000"]),
            ("ES", vec!["X0000000X", "X00000000", "00000000X"]),
            ("FI", vec!["00000000"]),
            ("FR", vec!["XX000000000", "00000000000"]),
            ("HR", vec!["00000000000"]),
            ("HU", vec!["00000000"]),
            ("IE", vec!["0S00000L", "0+00000L", "0*00000L", "0000000LL"]),
            ("IT", vec!["00000000000"]),
            ("LT", vec!["000000000", "000000000000"]),
            ("LU", vec!["00000000"]),
            ("LV", vec!["00000000000"]),
            ("MT", vec!["00000000"]),
            ("NL", vec!["000000000B00"]),
            ("PL", vec!["0000000000"]),
            ("PT", vec!["000000000"]),
            ("RO", vec!["00", "00000", "0000000000"]),
            ("SE", vec!["000000000001"]),
            ("SI", vec!["00000000"]),
            ("SK", vec!["0000000000"]),
            ("XI", vec!["000000000", "000000000000", "GD000", "HA000"]),
        ];
        let manifest: Value = serde_json::from_str(include_str!("../manifest.json")).unwrap();
        assert_eq!(
            manifest["capabilities"]["jurisdictions"],
            json!(examples.iter().map(|(code, _)| code).collect::<Vec<_>>())
        );
        for (country, numbers) in examples {
            for number in numbers {
                let vat = format!("{country}{number}");
                assert_eq!(split(&vat), Some((country, number)), "{vat}");
                assert_eq!(split(&format!("{vat}00000000000")), None, "{vat}");
            }
        }
    }

    #[test]
    fn numbers_in_another_format_are_not_sent() {
        for vat in [
            "ATU0000001",
            "ATU000000O1",
            "BE2000000000",
            "DE00000000O",
            "ES000000000",
            "GB000000000",
            "GR000000000",
            "NL00000000OB00",
            "NL000000000800",
            "RO0",
            "SE000000000000",
            "SE000000000002",
            "ATU0000000é",
            "atu00000001",
        ] {
            assert_eq!(unsent(&query(vat))["status"], "not_checked", "{vat}");
        }
        let mut other_country = query("DE000000001");
        other_country["jurisdiction"] = "AT".into();
        assert_eq!(unsent(&other_country)["status"], "not_checked");
        let mut other_namespace = query("DE000000001");
        other_namespace["namespace"] = "gisa".into();
        assert_eq!(unsent(&other_namespace)["status"], "service_error");
    }
}
