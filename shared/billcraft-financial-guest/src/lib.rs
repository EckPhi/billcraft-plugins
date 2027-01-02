//! Financial integration ABI 1.
//!
//! Every ERP needs its own server module, because BillCraft requires endpoints that only create
//! drafts and apply each key once. Those modules all speak the protocol in
//! `docs/erp-server-protocol.md`. This adapter translates it to BillCraft's contract, so that a
//! plugin consists of a manifest with the ERP's endpoints and one [`financial!`] line.
//!
//! This is a crate of its own because any change to `billcraft-guest` changes the published packages of
//! all exporters and supplier providers.
#[doc(hidden)]
pub use billcraft_guest;
use serde_json::{json, Map, Value};

/// The reply to one exchange: the response body, or the host's error code.
pub type Exchanged = Result<String, String>;

/// The endpoint names that a plugin's manifest declares.
const OPERATIONS: [&str; 22] = [
    "health",
    "upsert_invoice",
    "upsert_credit_note",
    "upsert_divided_invoice",
    "lookup_invoice_write",
    "attach_original",
    "find_invoices",
    "read_invoice",
    "search_records",
    "resolve_vendor",
    "resolve_tags",
    "booked_transactions",
    "confirmed_allocations",
    "coverage",
    "read_changes",
    "read_upload",
    "answer_requests",
    "send_overview",
    "read_vendors",
    "list_vendors",
    "update_vendor",
    "list_companies",
];

/// Exports the Wasm entry points of a financial integration.
#[macro_export]
macro_rules! financial {
    () => {
        #[cfg(target_arch = "wasm32")]
        const _: () = {
            #[no_mangle]
            pub extern "C" fn alloc(len: usize) -> *mut u8 {
                $crate::billcraft_guest::allocate(len)
            }

            #[no_mangle]
            pub unsafe extern "C" fn invoke(input: *const u8, len: usize) -> u64 {
                $crate::billcraft_guest::pack($crate::run(
                    std::slice::from_raw_parts(input, len),
                    $crate::call,
                ))
            }
        };
    };
}

/// Why a request has no successful reply.
#[derive(Debug, PartialEq)]
enum Failure {
    Unsupported,
    Error(String),
}

/// A response that does not follow the protocol. After a write, the host reports it as uncertain.
fn unusable() -> Failure {
    Failure::Error("unavailable".into())
}

#[doc(hidden)]
pub fn run(input: &[u8], call: impl FnMut(&Value) -> Exchanged) -> Vec<u8> {
    let reply = match serde_json::from_slice::<Value>(input) {
        Ok(invocation) => match answer(&invocation, call) {
            Ok(data) => json!({"status": "ok", "data": {
                "operation": invocation["request"]["operation"], "data": data}}),
            Err(Failure::Unsupported) => json!({"status": "unsupported"}),
            Err(Failure::Error(code)) => json!({"status": "error", "data": code}),
        },
        Err(_) => json!({"status": "error", "data": "invalid_request"}),
    };
    serde_json::to_vec(&reply).expect("serializable reply")
}

fn answer(invocation: &Value, mut call: impl FnMut(&Value) -> Exchanged) -> Result<Value, Failure> {
    if invocation["contract_version"] != 1 {
        return Err(Failure::Error("invalid_request".into()));
    }
    let request = &invocation["request"];
    let operation = request["operation"].as_str().unwrap_or_default();
    let input = &request["input"];
    let records = Records(&invocation["scope"]);
    let company = &invocation["scope"]["company"];
    let mut get = |fields: Value| exchange(&mut call, operation, Some(fields), None);
    match operation {
        "capabilities" => Ok(json!(OPERATIONS)),
        "health" => {
            let found = get(json!({"company": company}))?;
            // Null if the key does not expire, or if the module is too old to tell.
            Ok(pick(&found, &["state", "provider_version", "observed_at", "credential_expires_at"]))
        }
        // For the setup, so the company in the scope means nothing.
        "list_companies" => {
            let found = get(json!({}))?;
            list(&found["companies"])?
                .iter()
                .map(|company| Ok(json!({"id": company["id"], "label": one_line(&company["name"])})))
                .collect()
        }
        "upsert_invoice" | "upsert_credit_note" | "upsert_divided_invoice" => {
            let mut body = pick(
                input,
                &[
                    "document",
                    "document_sha256",
                    "invoice_number",
                    "invoice_date",
                    "posting_date",
                    "due_date",
                    "service_period",
                    "total",
                    "subtotal",
                    "taxes",
                    "payment",
                ],
            );
            body["company"] = company.clone();
            body["vendor"] = input["vendor"]["id"].clone();
            body["tags"] = list(&input["tags"])?
                .iter()
                .map(|tag| tag["target"]["id"].clone())
                .collect();
            body["expected"] = match &input["expected"] {
                Value::Null => Value::Null,
                expected => {
                    json!({"id": expected["record"]["id"], "revision": expected["revision"]})
                }
            };
            if operation == "upsert_credit_note" {
                body["credited_invoice"] = input["credited_invoice"].clone();
            }
            if operation == "upsert_divided_invoice" {
                // BillCraft leaves the kind of an invoice out.
                body["kind"] = match &input["kind"] {
                    Value::Null => "invoice".into(),
                    kind => kind.clone(),
                };
                body["credited_invoice"] = input["credited_invoice"].clone();
                body["shares"] = list(&input["shares"])?
                    .iter()
                    .map(|share| {
                        let mut part = pick(share, &["percent", "total", "taxes"]);
                        part["tag"] = share["tag"]["target"]["id"].clone();
                        part
                    })
                    .collect();
            }
            let found = exchange(&mut call, operation, None, Some(body))?;
            records.version(&found["invoice"])
        }
        "lookup_invoice_write" => {
            let found = get(json!({"company": company, "document": input["document"]}))?;
            optional(field(&found, "invoice")?, |found| records.version(found))
        }
        "attach_original" => {
            let found = get(json!({
                "company": company, "document": input["document"],
                "invoice": input["invoice"]["id"], "file_name": input["file_name"]}))?;
            records.attachment(&found["attachment"])
        }
        "find_invoices" => {
            // Older adapters take every match for an invoice, so credit notes have to be asked for.
            let mut fields = json!({
                "company": company, "document": input["document"],
                "invoice_number": input["invoice_number"], "credit_notes": "1"});
            if !input["vendor"].is_null() {
                fields["vendor"] = input["vendor"]["id"].clone();
            }
            let found = get(fields)?;
            list(&found["matches"])?
                .iter()
                .map(|found| {
                    Ok(json!({"basis": found["basis"], "invoice": records.snapshot(&found["invoice"])?}))
                })
                .collect()
        }
        "read_invoice" => {
            let found = get(
                json!({"company": company, "id": input["invoice"]["id"], "credit_notes": "1"}),
            )?;
            optional(field(&found, "invoice")?, |found| records.snapshot(found))
        }
        "search_records" => {
            let kind = &input["kind"];
            let mut fields = json!({"company": company, "kind": kind, "text": input["text"]});
            if !invocation["cursor"].is_null() {
                fields["cursor"] = invocation["cursor"].clone();
            }
            let found = get(fields)?;
            let items = list(&found["items"])?
                .iter()
                .map(|item| records.summary(kind, item))
                .collect::<Result<Vec<_>, _>>()?;
            Ok(json!({"items": items, "next_cursor": found["next_cursor"]}))
        }
        "resolve_vendor" => {
            // The ERP does not store BillCraft vendor IDs, so only a person can link a vendor.
            let Some(id) = input["candidate"]["id"].as_str() else {
                return Ok(Value::Null);
            };
            let found = existing(&mut call, operation, company, "vendor", &[id])?;
            let vendor = found.iter().find(|found| found["id"] == id);
            vendor.map_or(Ok(Value::Null), |found| {
                records.summary(&json!("vendor"), found)
            })
        }
        "resolve_tags" => {
            let candidates = list(&input["candidates"])?;
            let mut ids: Vec<&str> = candidates
                .iter()
                .filter_map(|tag| tag["target"]["id"].as_str())
                .collect();
            // Several tags can share one record.
            ids.sort_unstable();
            ids.dedup();
            let found = if ids.is_empty() {
                Vec::new()
            } else {
                existing(&mut call, operation, company, "tag_target", &ids)?
            };
            list(&input["tags"])?
                .iter()
                .map(|tag| {
                    let target = candidates
                        .iter()
                        .find(|candidate| candidate["tag"] == *tag)
                        .and_then(|candidate| {
                            found
                                .iter()
                                .find(|found| found["id"] == candidate["target"]["id"])
                        });
                    Ok(match target {
                        Some(found) => json!({"status": "mapped", "data": {
                            "tag": tag, "target": records.summary(&json!("tag_target"), found)?}}),
                        None => json!({"status": "unknown", "data": {"tag": tag}}),
                    })
                })
                .collect()
        }
        "booked_transactions" | "confirmed_allocations" | "coverage" => {
            let account = &input["account"];
            let dates = &input["dates"];
            let mut query = json!({
                "company": company, "account": account,
                "from": dates["from"], "through": dates["through"],
            });
            if !invocation["cursor"].is_null() {
                query["cursor"] = invocation["cursor"].clone();
            }
            if operation == "confirmed_allocations" {
                query["credit_notes"] = "1".into();
            }
            let found = get(query)?;
            if found["status"] == "unsupported" {
                return Err(Failure::Unsupported);
            }
            if operation == "coverage" {
                let mut coverage = pick(
                    &found,
                    &["state", "intervals", "source", "last_successful_at"],
                );
                coverage["scope"] = invocation["scope"].clone();
                coverage["account"] = account.clone();
                return Ok(coverage);
            }
            let items = list(&found["items"])?
                .iter()
                .map(|item| records.bank_item(operation, account, item))
                .collect::<Result<Vec<_>, _>>()?;
            Ok(json!({"items": items, "next_cursor": field(&found, "next_cursor")?}))
        }
        "read_changes" => {
            let body = json!({
                "company": company, "reader": input["reader"], "position": input["position"],
                "wait": input["wait_seconds"], "accepts": input["accepts"],
            });
            let found = exchange(&mut call, operation, None, Some(body))?;
            let mut batch = pick(&found, &["position", "reset"]);
            batch["bank_periods"] = list(&found["bank_periods"])?
                .iter()
                .map(|period| {
                    json!({"account": period["bank_account"], "dates": pick(period, &["from", "through"])})
                })
                .collect();
            batch["invoices"] = list(&found["invoices"])?
                .iter()
                .map(|id| records.id(&json!("invoice"), id))
                .collect::<Result<_, _>>()?;
            batch["requests"] = list(&found["requests"])?
                .iter()
                .map(|request| pick(request, &["id", "kind", "input"]))
                .collect();
            // An older server module does not report vendors.
            if let Some(vendors) = found.get("vendors") {
                batch["vendors"] = list(vendors)?
                    .iter()
                    .map(|id| records.id(&json!("vendor"), id))
                    .collect::<Result<_, _>>()?;
            }
            Ok(batch)
        }
        // The host keeps the file, and replies with its digest.
        "read_upload" => {
            let found = get(json!({"company": company, "request": input["request"]}))?;
            Ok(found["sha256"].clone())
        }
        "answer_requests" => {
            let body = json!({"company": company, "results": input["results"]});
            exchange(&mut call, operation, None, Some(body)).map(|_| Value::Null)
        }
        "send_overview" => {
            let body = json!({
                "company": company, "reader": input["reader"], "overview": input["overview"],
            });
            exchange(&mut call, operation, None, Some(body)).map(|_| Value::Null)
        }
        "read_vendors" => {
            let ids: Vec<&Value> = list(&input["vendors"])?
                .iter()
                .map(|id| &id["id"])
                .collect();
            let body = json!({"company": company, "ids": ids});
            let found = exchange(&mut call, operation, None, Some(body))?;
            list(&found["vendors"])?
                .iter()
                .map(|found| {
                    Ok(json!({
                        "requested": records.id(&json!("vendor"), &found["requested"])?,
                        "vendor": optional(field(found, "vendor")?, |found| records.vendor(found))?,
                    }))
                })
                .collect()
        }
        "list_vendors" => {
            let mut fields = json!({"company": company});
            if !invocation["cursor"].is_null() {
                fields["cursor"] = invocation["cursor"].clone();
            }
            let found = get(fields)?;
            let items = list(&found["items"])?
                .iter()
                .map(|item| records.vendor(item))
                .collect::<Result<Vec<_>, _>>()?;
            Ok(json!({"items": items, "next_cursor": field(&found, "next_cursor")?}))
        }
        "update_vendor" => {
            let expected = &input["expected"];
            let body = json!({
                "company": company, "values": input["values"],
                "expected": {"id": expected["record"]["id"], "revision": expected["revision"]},
            });
            let found = exchange(&mut call, operation, None, Some(body))?;
            records.vendor(&found["vendor"])
        }
        _ => Err(Failure::Unsupported),
    }
}

/// The records of `ids` that still exist.
fn existing(
    call: &mut impl FnMut(&Value) -> Exchanged,
    operation: &str,
    company: &Value,
    kind: &str,
    ids: &[&str],
) -> Result<Vec<Value>, Failure> {
    let body = json!({"company": company, "kind": kind, "ids": ids});
    let found = exchange(call, operation, None, Some(body))?;
    list(&found["records"]).cloned()
}

/// Sends one request to the endpoint that is named after the operation.
fn exchange(
    call: &mut impl FnMut(&Value) -> Exchanged,
    operation: &str,
    query: Option<Value>,
    body: Option<Value>,
) -> Result<Value, Failure> {
    let mut request = json!({"endpoint": operation});
    if let Some(query) = query {
        request["query"] = query;
    }
    if let Some(body) = body {
        request["body"] = body.to_string().into();
    }
    let text = call(&request).map_err(Failure::Error)?;
    let reply: Value = serde_json::from_str(&text).map_err(|_| unusable())?;
    reply.is_object().then_some(reply).ok_or_else(unusable)
}

/// Adds the connection's scope to the ERP's record IDs.
struct Records<'a>(&'a Value);

impl Records<'_> {
    fn id(&self, kind: &Value, id: &Value) -> Result<Value, Failure> {
        id.is_string()
            .then(|| json!({"scope": self.0, "account": null, "kind": kind, "id": id}))
            .ok_or_else(unusable)
    }

    fn bank_id(&self, kind: &str, account: &Value, id: &Value) -> Result<Value, Failure> {
        let mut record = self.id(&json!(kind), id)?;
        record["account"] = account.clone();
        Ok(record)
    }

    fn bank_item(&self, operation: &str, account: &Value, found: &Value) -> Result<Value, Failure> {
        let mut item = pick(found, &["booking_date", "status", "provenance"]);
        let kind = if operation == "booked_transactions" {
            for field in ["value_date", "amount", "url"] {
                item[field] = found[field].clone();
            }
            for field in ["counterparty", "counterparty_iban", "description"] {
                item[field] = bank_text(&found[field]);
            }
            "bank_transaction"
        } else {
            item["invoice"] = self.id(&json!("invoice"), &found["invoice"])?;
            item["transaction"] =
                self.bank_id("bank_transaction", account, &found["transaction"])?;
            item["bank_amount"] = found["bank_amount"].clone();
            item["invoice_amount"] = found["invoice_amount"].clone();
            if !found["kind"].is_null() {
                item["kind"] = found["kind"].clone();
            }
            "allocation"
        };
        item["version"] = json!({
            "record": self.bank_id(kind, account, &found["id"])?,
            "revision": found["revision"],
        });
        item["reverses"] = optional(&found["reverses"], |id| self.bank_id(kind, account, id))?;
        Ok(item)
    }

    fn version(&self, found: &Value) -> Result<Value, Failure> {
        Ok(
            json!({"record": self.id(&json!("invoice"), &found["id"])?, "revision": found["revision"]}),
        )
    }

    fn attachment(&self, found: &Value) -> Result<Value, Failure> {
        Ok(
            json!({"record": self.id(&json!("attachment"), &found["id"])?, "sha256": found["sha256"]}),
        )
    }

    fn summary(&self, kind: &Value, found: &Value) -> Result<Value, Failure> {
        let mut summary = pick(found, &["label", "detail", "url"]);
        // BillCraft requires a label.
        summary["label"] = match plain(&found["label"]) {
            Value::Null => found["id"].clone(),
            label => label,
        };
        summary["detail"] = plain(&found["detail"]);
        summary["record"] = self.id(kind, &found["id"])?;
        Ok(summary)
    }

    fn vendor(&self, found: &Value) -> Result<Value, Failure> {
        let mut vendor = pick(found, &["active", "changed_at", "changed_by", "url"]);
        vendor["changed_by"] = plain(&found["changed_by"]);
        vendor["version"] = json!({
            "record": self.id(&json!("vendor"), &found["id"])?, "revision": found["revision"],
        });
        vendor["values"] = one_line(&found["values"]);
        if !vendor["values"].is_object() {
            return Err(unusable());
        }
        // An older server module only reports the main account.
        if let Some(accounts) = found.get("other_accounts").filter(|value| !value.is_null()) {
            let accounts = list(accounts)?.iter();
            let accounts: Vec<_> = accounts
                .map(|account| one_line(&pick(account, &["iban", "bic"])))
                .collect();
            vendor["values"]["other_accounts"] = accounts.into();
        }
        Ok(vendor)
    }

    fn snapshot(&self, found: &Value) -> Result<Value, Failure> {
        let mut content = pick(
            found,
            &[
                "invoice_number",
                "invoice_date",
                "posting_date",
                "due_date",
                "service_period",
                "total",
                "subtotal",
                "payment",
            ],
        );
        content["invoice_number"] = plain(&found["invoice_number"]);
        content["taxes"] = list(&found["taxes"])?.clone().into();
        content["vendor"] = optional(&found["vendor"], |id| self.id(&json!("vendor"), id))?;
        content["tags"] = list(&found["tags"])?
            .iter()
            .map(|id| self.id(&json!("tag_target"), id))
            .collect::<Result<_, _>>()?;
        // An older server module reports no kind. BillCraft then takes the record for an invoice.
        if let Some(kind) = found.get("kind") {
            content["kind"] = kind.clone();
            content["credited_invoice"] = plain(&found["credited_invoice"]);
        }
        // Only for an invoice that was sent with shares.
        if let Some(shares) = found.get("shares").filter(|value| !value.is_null()) {
            content["shares"] = list(shares)?
                .iter()
                .map(|share| {
                    Ok(json!({
                        "target": self.id(&json!("tag_target"), &share["tag"])?,
                        "total": share["total"],
                    }))
                })
                .collect::<Result<_, _>>()?;
        }
        let mut snapshot = pick(found, &["state", "document", "url"]);
        snapshot["version"] = self.version(found)?;
        snapshot["attachments"] = list(&found["attachments"])?
            .iter()
            .map(|file| self.attachment(file))
            .collect::<Result<_, _>>()?;
        snapshot["content"] = content;
        if let Some(settlement) = found.get("settlement").filter(|value| !value.is_null()) {
            snapshot["settlement"] = settlement.clone();
        }
        // An older server module reports none.
        if let Some(rows) = found.get("assignments").filter(|value| !value.is_null()) {
            snapshot["assignments"] = list(rows)?
                .iter()
                .map(|row| {
                    let mut assignment = pick(row, &["amount", "url"]);
                    assignment["number"] = plain(&row["invoice_number"]);
                    assignment["record"] = self.id(&json!("invoice"), &row["id"])?;
                    Ok(assignment)
                })
                .collect::<Result<_, _>>()?;
        }
        Ok(snapshot)
    }
}

fn pick(from: &Value, names: &[&str]) -> Value {
    names
        .iter()
        .map(|name| ((*name).to_owned(), from[*name].clone()))
        .collect::<Map<_, _>>()
        .into()
}

/// Text as BillCraft accepts it: a space for each control character, and null if nothing is left.
/// It would refuse the whole reply for one such record, for example from an import.
fn plain(value: &Value) -> Value {
    let Some(text) = value.as_str() else {
        return value.clone();
    };
    let text = text.replace(char::is_control, " ");
    if text.trim().is_empty() {
        Value::Null
    } else {
        text.into()
    }
}

/// The same with every text on one line, without spaces around it.
fn one_line(value: &Value) -> Value {
    match value {
        Value::String(text) => text
            .replace(char::is_control, " ")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .into(),
        Value::Object(values) => values
            .iter()
            .map(|(name, value)| (name.clone(), one_line(value)))
            .collect::<Map<_, _>>()
            .into(),
        _ => value.clone(),
    }
}

fn bank_text(value: &Value) -> Value {
    let Value::String(mut text) = plain(value) else {
        return Value::Null;
    };
    let mut end = text.len().min(2048);
    while !text.is_char_boundary(end) {
        end -= 1;
    }
    text.truncate(end);
    if text.trim().is_empty() {
        Value::Null
    } else {
        Value::String(text)
    }
}

fn list(value: &Value) -> Result<&Vec<Value>, Failure> {
    value.as_array().ok_or_else(unusable)
}

/// A missing field must not look like a record that the ERP does not have.
fn field<'a>(from: &'a Value, name: &str) -> Result<&'a Value, Failure> {
    from.get(name).ok_or_else(unusable)
}

fn optional(
    value: &Value,
    map: impl FnOnce(&Value) -> Result<Value, Failure>,
) -> Result<Value, Failure> {
    if value.is_null() {
        Ok(Value::Null)
    } else {
        map(value)
    }
}

/// Sends a request to the ERP through BillCraft.
#[cfg(target_arch = "wasm32")]
pub fn call(request: &Value) -> Exchanged {
    #[link(wasm_import_module = "billcraft_financial_v1")]
    extern "C" {
        #[link_name = "call"]
        fn host_call(input: *const u8, len: usize, output: *mut u8, capacity: usize) -> i32;
    }

    let unavailable = || "unavailable".to_owned();
    let input = request.to_string();
    // The host allows 512 KiB, which escaping in the reply can enlarge.
    let mut output = vec![0; 2 * 1024 * 1024];
    let len = unsafe {
        host_call(
            input.as_ptr(),
            input.len(),
            output.as_mut_ptr(),
            output.len(),
        )
    };
    let reply: Value = usize::try_from(len)
        .ok()
        .and_then(|len| output.get(..len))
        .and_then(|bytes| serde_json::from_slice(bytes).ok())
        .ok_or_else(unavailable)?;
    let data = reply["data"].as_str().ok_or_else(unavailable)?.to_owned();
    if reply["status"] == "ok" {
        Ok(data)
    } else {
        Err(data)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scope() -> Value {
        json!({"organization": "o", "connection": "c", "company": "ACME"})
    }

    fn record(kind: &str, id: &str) -> Value {
        json!({"scope": scope(), "account": null, "kind": kind, "id": id})
    }

    /// Runs a request against scripted replies. Returns the reply and the requests that were sent.
    fn ask(request: Value, cursor: Value, replies: &[Exchanged]) -> (Value, Vec<Value>) {
        let input =
            json!({"contract_version": 1, "scope": scope(), "request": request, "cursor": cursor});
        let (mut sent, mut replies) = (Vec::new(), replies.iter());
        let output = run(input.to_string().as_bytes(), |request| {
            sent.push(request.clone());
            replies.next().expect("unexpected call").clone()
        });
        assert!(replies.next().is_none(), "unused reply");
        (serde_json::from_slice(&output).unwrap(), sent)
    }

    fn ok(reply: Value) -> Exchanged {
        Ok(reply.to_string())
    }

    fn data(operation: &str, data: Value) -> Value {
        json!({"status": "ok", "data": {"operation": operation, "data": data}})
    }

    fn snapshot() -> Value {
        json!({"id": "i1", "revision": "r1", "state": "draft", "document": "d1", "url": null,
            "vendor": "v1", "tags": ["t1"], "invoice_number": "R-1", "invoice_date": "2026-12-01",
            "posting_date": null, "due_date": null, "service_period": null,
            "total": {"amount": "120.00", "currency": "EUR", "scale": 2}, "subtotal": null,
            "taxes": [], "payment": null, "attachments": [{"id": "f1", "sha256": "ab"}]})
    }

    fn contract_snapshot() -> Value {
        json!({"version": {"record": record("invoice", "i1"), "revision": "r1"}, "state": "draft",
            "document": "d1", "url": null,
            "attachments": [{"record": record("attachment", "f1"), "sha256": "ab"}],
            "content": {"vendor": record("vendor", "v1"), "tags": [record("tag_target", "t1")],
                "invoice_number": "R-1", "invoice_date": "2026-12-01", "posting_date": null,
                "due_date": null, "service_period": null,
                "total": {"amount": "120.00", "currency": "EUR", "scale": 2}, "subtotal": null,
                "taxes": [], "payment": null}})
    }

    #[test]
    fn drafts_carry_plain_ids_and_exact_amounts() {
        let input = json!({"document": "d1", "document_sha256": "ab", "idempotency_key": "key",
            "expected": {"record": record("invoice", "i1"), "revision": "r0"},
            "vendor": record("vendor", "v1"),
            "tags": [{"tag": "a", "group": null, "target": record("tag_target", "t1")}],
            "invoice_number": "R-1", "invoice_date": "2026-12-01", "posting_date": null,
            "due_date": null, "service_period": null,
            "total": {"amount": "120.10", "currency": "EUR", "scale": 2}, "subtotal": null,
            "taxes": [], "payment": null});
        let (reply, sent) = ask(
            json!({"operation": "upsert_invoice", "input": input}),
            Value::Null,
            &[ok(json!({"invoice": {"id": "i1", "revision": "r1"}}))],
        );
        assert_eq!(
            reply,
            data(
                "upsert_invoice",
                json!({"record": record("invoice", "i1"), "revision": "r1"})
            )
        );
        assert_eq!(sent[0]["endpoint"], "upsert_invoice");
        let body: Value = serde_json::from_str(sent[0]["body"].as_str().unwrap()).unwrap();
        assert_eq!(
            body,
            json!({"company": "ACME", "document": "d1", "document_sha256": "ab",
                "expected": {"id": "i1", "revision": "r0"}, "vendor": "v1", "tags": ["t1"],
                "invoice_number": "R-1", "invoice_date": "2026-12-01", "posting_date": null,
                "due_date": null, "service_period": null,
                "total": {"amount": "120.10", "currency": "EUR", "scale": 2}, "subtotal": null,
                "taxes": [], "payment": null})
        );
    }

    #[test]
    fn divided_invoices_send_and_return_their_parts() {
        let money = |amount: &str| json!({"amount": amount, "currency": "EUR", "scale": 2});
        let share = |id: &str, percent: &str, total: &str| {
            json!({"tag": {"tag": id, "group": "g", "target": record("tag_target", id)},
                "percent": percent, "total": money(total), "taxes": [null]})
        };
        let input = json!({"document": "d1", "document_sha256": "ab", "idempotency_key": "key",
            "expected": null, "vendor": record("vendor", "v1"), "tags": [], "invoice_number": "R-1",
            "invoice_date": "2026-12-01", "posting_date": null, "due_date": null, "service_period": null,
            "total": money("100.01"), "subtotal": null, "payment": null,
            "taxes": [{"rate": null, "taxable": null, "amount": null}],
            "shares": [share("t1", "60", "60.01"), share("t2", "40", "40.00")]});
        let (_, sent) = ask(
            json!({"operation": "upsert_divided_invoice", "input": input}),
            Value::Null,
            &[ok(json!({"invoice": {"id": "i1", "revision": "r1"}}))],
        );
        let body: Value = serde_json::from_str(sent[0]["body"].as_str().unwrap()).unwrap();
        assert_eq!(sent[0]["endpoint"], "upsert_divided_invoice");
        assert_eq!(body["kind"], "invoice");
        assert_eq!(body["credited_invoice"], Value::Null);
        assert_eq!(
            body["shares"][0],
            json!({"tag": "t1", "percent": "60", "total": money("60.01"), "taxes": [null]})
        );

        let (mut found, mut expected) = (snapshot(), contract_snapshot());
        found["shares"] = json!([{"tag": "t1", "total": money("120.00")}]);
        expected["content"]["shares"] =
            json!([{"target": record("tag_target", "t1"), "total": money("120.00")}]);
        let (reply, _) = ask(
            json!({"operation": "read_invoice", "input": {"invoice": record("invoice", "i1")}}),
            Value::Null,
            &[ok(json!({"invoice": found}))],
        );
        assert_eq!(reply, data("read_invoice", expected));
    }

    #[test]
    fn credit_notes_have_their_own_endpoint_and_can_name_the_credited_invoice() {
        let total = json!({"amount": "120.10", "currency": "EUR", "scale": 2});
        let mut input = json!({"document": "d1", "document_sha256": "ab", "idempotency_key": "key",
            "expected": null, "vendor": record("vendor", "v1"), "tags": [], "invoice_number": "C-1",
            "invoice_date": "2026-12-01", "posting_date": null, "due_date": null, "service_period": null,
            "total": total, "subtotal": null, "taxes": [], "payment": null, "kind": "credit_note"});
        // BillCraft leaves the number out if the document has none.
        for number in [Value::Null, "R-1".into()] {
            if !number.is_null() {
                input["credited_invoice"] = number.clone();
            }
            let (reply, sent) = ask(
                json!({"operation": "upsert_credit_note", "input": input}),
                Value::Null,
                &[ok(json!({"invoice": {"id": "i1", "revision": "r1"}}))],
            );
            let version = json!({"record": record("invoice", "i1"), "revision": "r1"});
            assert_eq!(reply, data("upsert_credit_note", version));
            assert_eq!(sent[0]["endpoint"], "upsert_credit_note");
            let body: Value = serde_json::from_str(sent[0]["body"].as_str().unwrap()).unwrap();
            assert_eq!(
                body,
                json!({"company": "ACME", "document": "d1", "document_sha256": "ab",
                    "expected": null, "vendor": "v1", "tags": [], "invoice_number": "C-1",
                    "invoice_date": "2026-12-01", "posting_date": null, "due_date": null,
                    "service_period": null, "total": total, "subtotal": null, "taxes": [],
                    "payment": null, "credited_invoice": number})
            );
        }
    }

    #[test]
    fn the_kind_of_a_found_record_is_passed_on() {
        let read =
            json!({"operation": "read_invoice", "input": {"invoice": record("invoice", "i1")}});
        for (kind, number, shown) in [
            ("invoice", Value::Null, Value::Null),
            ("credit_note", Value::Null, Value::Null),
            ("credit_note", "R\t1".into(), "R 1".into()),
        ] {
            let mut found = snapshot();
            found["kind"] = kind.into();
            found["credited_invoice"] = number;
            let mut expected = contract_snapshot();
            expected["content"]["kind"] = kind.into();
            expected["content"]["credited_invoice"] = shown;
            let (reply, _) = ask(read.clone(), Value::Null, &[ok(json!({"invoice": found}))]);
            assert_eq!(reply, data("read_invoice", expected));
        }
    }

    #[test]
    fn assignments_name_their_record_and_older_modules_report_none() {
        let read =
            json!({"operation": "read_invoice", "input": {"invoice": record("invoice", "i1")}});
        let amount = json!({"amount": "30.00", "currency": "EUR", "scale": 2});
        let row = json!({"id": "i2", "invoice_number": "C\t1", "amount": amount,
            "url": "https://erp.example/i2"});
        let passed = json!({"record": record("invoice", "i2"), "number": "C 1", "amount": amount,
            "url": "https://erp.example/i2"});
        for (reported, expected) in [
            (None, None),
            (Some(Value::Null), None),
            (Some(json!([])), Some(json!([]))),
            (Some(json!([row])), Some(json!([passed]))),
        ] {
            let mut found = snapshot();
            if let Some(rows) = reported {
                found["assignments"] = rows;
            }
            let (reply, _) = ask(read.clone(), Value::Null, &[ok(json!({"invoice": found}))]);
            assert_eq!(reply["data"]["data"].get("assignments"), expected.as_ref());
        }
    }

    #[test]
    fn invoices_are_read_and_found_with_their_content() {
        let read =
            json!({"operation": "read_invoice", "input": {"invoice": record("invoice", "i1")}});
        let (reply, sent) = ask(
            read.clone(),
            Value::Null,
            &[ok(json!({"invoice": snapshot()}))],
        );
        assert_eq!(reply, data("read_invoice", contract_snapshot()));
        assert_eq!(
            sent,
            [
                json!({"endpoint": "read_invoice", "query": {"company": "ACME", "id": "i1", "credit_notes": "1"}})
            ]
        );

        let find = json!({"operation": "find_invoices", "input": {
            "document": "d1", "vendor": null, "invoice_number": "R-1"}});
        let (reply, sent) = ask(
            find,
            Value::Null,
            &[ok(
                json!({"matches": [{"basis": "document", "invoice": snapshot()}]}),
            )],
        );
        let found = json!([{"basis": "document", "invoice": contract_snapshot()}]);
        assert_eq!(reply, data("find_invoices", found));
        assert_eq!(
            sent[0]["query"],
            json!({"company": "ACME", "document": "d1", "invoice_number": "R-1", "credit_notes": "1"})
        );
    }

    #[test]
    fn control_characters_and_blank_text_do_not_spoil_a_reply() {
        for (text, expected) in [("R\t1", json!("R 1")), (" \n", Value::Null)] {
            let mut found = snapshot();
            found["invoice_number"] = text.into();
            let mut content = contract_snapshot();
            content["content"]["invoice_number"] = expected.clone();
            let read =
                json!({"operation": "read_invoice", "input": {"invoice": record("invoice", "i1")}});
            let (reply, _) = ask(read, Value::Null, &[ok(json!({"invoice": found}))]);
            assert_eq!(reply, data("read_invoice", content));

            for (label, shown) in [("A\tB", "A B"), (" \n", "v1")] {
                let item = json!({"id": "v1", "label": label, "detail": text, "url": null});
                let (reply, _) = ask(
                    json!({"operation": "search_records", "input": {"kind": "vendor", "text": ""}}),
                    Value::Null,
                    &[ok(json!({"items": [item], "next_cursor": null}))],
                );
                let item = json!({"record": record("vendor", "v1"), "label": shown, "detail": expected, "url": null});
                assert_eq!(
                    reply,
                    data(
                        "search_records",
                        json!({"items": [item], "next_cursor": null})
                    )
                );
            }
        }
    }

    #[test]
    fn a_missing_record_differs_from_an_unusable_or_failed_reply() {
        for (operation, input) in [
            ("read_invoice", json!({"invoice": record("invoice", "i1")})),
            (
                "lookup_invoice_write",
                json!({"document": "d1", "idempotency_key": "key"}),
            ),
        ] {
            let request = json!({"operation": operation, "input": input});
            let error = |code: &str| json!({"status": "error", "data": code});
            for (reply, expected) in [
                (ok(json!({"invoice": null})), data(operation, Value::Null)),
                (ok(json!({})), error("unavailable")),
                (ok(json!([])), error("unavailable")),
                (Ok("<html>".into()), error("unavailable")),
                (Err("unauthorized".into()), error("unauthorized")),
            ] {
                assert_eq!(ask(request.clone(), Value::Null, &[reply]).0, expected);
            }
        }
    }

    #[test]
    fn originals_are_addressed_without_a_body() {
        let input = json!({"document": "d1", "document_sha256": "ab", "idempotency_key": "key",
            "invoice": record("invoice", "i1"), "file_name": "R-1.pdf"});
        let (reply, sent) = ask(
            json!({"operation": "attach_original", "input": input}),
            Value::Null,
            &[ok(json!({"attachment": {"id": "f1", "sha256": "ab"}}))],
        );
        let file = json!({"record": record("attachment", "f1"), "sha256": "ab"});
        assert_eq!(reply, data("attach_original", file));
        assert_eq!(
            sent,
            [
                json!({"endpoint": "attach_original", "query": {"company": "ACME",
                "document": "d1", "invoice": "i1", "file_name": "R-1.pdf"}})
            ]
        );
    }

    #[test]
    fn search_passes_the_cursor_on() {
        let item = json!({"id": "v1", "label": "Example", "detail": null, "url": null});
        let (reply, sent) = ask(
            json!({"operation": "search_records", "input": {"kind": "vendor", "text": "ex"}}),
            json!("page-2"),
            &[ok(json!({"items": [item], "next_cursor": "page-3"}))],
        );
        let item = json!({"record": record("vendor", "v1"), "label": "Example", "detail": null, "url": null});
        assert_eq!(
            reply,
            data(
                "search_records",
                json!({"items": [item], "next_cursor": "page-3"})
            )
        );
        assert_eq!(
            sent[0]["query"],
            json!({"company": "ACME", "kind": "vendor", "text": "ex", "cursor": "page-2"})
        );
    }

    #[test]
    fn mappings_are_confirmed_by_id_only() {
        let target = |tag: &str, id: &str| json!({"tag": tag, "group": null, "target": record("tag_target", id)});
        let request = |candidates: Value| json!({"operation": "resolve_tags", "input": {"tags": ["a", "b", "c"], "candidates": candidates}});
        let unknown = |tag: &str| json!({"status": "unknown", "data": {"tag": tag}});
        let found = json!({"id": "t1", "label": "House A", "detail": null, "url": null});
        let (reply, sent) = ask(
            request(json!([target("a", "t1"), target("b", "gone")])),
            Value::Null,
            &[ok(json!({"records": [found]}))],
        );
        let mapped = json!({"status": "mapped", "data": {"tag": "a", "target": {
            "record": record("tag_target", "t1"), "label": "House A", "detail": null, "url": null}}});
        assert_eq!(
            reply,
            data("resolve_tags", json!([mapped, unknown("b"), unknown("c")]))
        );
        let body: Value = serde_json::from_str(sent[0]["body"].as_str().unwrap()).unwrap();
        assert_eq!(
            body,
            json!({"company": "ACME", "kind": "tag_target", "ids": ["gone", "t1"]})
        );
        // Nothing to confirm, so nothing is sent.
        let (reply, _) = ask(request(json!([])), Value::Null, &[]);
        assert_eq!(
            reply,
            data(
                "resolve_tags",
                json!([unknown("a"), unknown("b"), unknown("c")])
            )
        );
        let vendor =
            json!({"operation": "resolve_vendor", "input": {"vendor": "v", "candidate": null}});
        assert_eq!(
            ask(vendor, Value::Null, &[]).0,
            data("resolve_vendor", Value::Null)
        );
    }

    #[test]
    fn bank_reads_forward_the_window_and_preserve_unsupported() {
        let (reply, sent) = ask(
            json!({"operation": "booked_transactions", "input": {
                "account": "bank-a", "dates": {"from": "2026-12-01", "through": "2026-12-31"}
            }}),
            json!("cursor-2"),
            &[ok(json!({"status": "unsupported"}))],
        );
        assert_eq!(reply, json!({"status": "unsupported"}));
        assert_eq!(
            sent[0]["query"],
            json!({
                "company": "ACME", "account": "bank-a", "from": "2026-12-01",
                "through": "2026-12-31", "cursor": "cursor-2"
            })
        );
    }

    #[test]
    fn refunds_are_requested_and_keep_their_kind() {
        let amount = json!({"amount": "30.00", "currency": "EUR", "scale": 2});
        let mut found = json!({"id": "a1", "revision": "r", "booking_date": "2026-12-13",
            "status": "confirmed", "provenance": {}, "invoice": "i1", "transaction": "t1",
            "bank_amount": amount, "invoice_amount": amount});
        for kind in [None, Some("credit_note")] {
            if let Some(kind) = kind {
                found["kind"] = kind.into();
            }
            let (reply, sent) = ask(
                json!({"operation": "confirmed_allocations", "input": {
                    "account": "bank-a", "dates": {"from": "2026-12-01", "through": "2026-12-31"}
                }}),
                Value::Null,
                &[ok(json!({"items": [found.clone()], "next_cursor": null}))],
            );
            let item = &reply["data"]["data"]["items"][0];
            // BillCraft takes an allocation without a kind for one of an invoice.
            assert_eq!(item.get("kind").and_then(Value::as_str), kind);
            assert_eq!(item["invoice_amount"], amount);
            assert_eq!(sent[0]["query"]["credit_notes"], "1");
        }
    }

    #[test]
    fn changes_and_requests_get_their_scope() {
        let input =
            json!({"reader": "r", "position": "e:1", "wait_seconds": 25, "accepts": ["upload"]});
        let request =
            json!({"id": "q1", "kind": "upload", "input": {"file_name": "a.pdf", "sha256": "ab"}});
        let (reply, sent) = ask(
            json!({"operation": "read_changes", "input": input}),
            Value::Null,
            &[ok(json!({
                "position": "e:2", "reset": false, "invoices": ["i1"], "requests": [request],
                "bank_periods": [{"bank_account": "b1", "from": "2026-12-01", "through": "2026-12-03"}],
            }))],
        );
        let batch = json!({
            "position": "e:2", "reset": false, "invoices": [record("invoice", "i1")], "requests": [request],
            "bank_periods": [{"account": "b1", "dates": {"from": "2026-12-01", "through": "2026-12-03"}}],
        });
        assert_eq!(reply, data("read_changes", batch));
        let body: Value = serde_json::from_str(sent[0]["body"].as_str().unwrap()).unwrap();
        assert_eq!(
            body,
            json!({"company": "ACME", "reader": "r", "position": "e:1", "wait": 25, "accepts": ["upload"]})
        );

        let (reply, sent) = ask(
            json!({"operation": "read_upload", "input": {"request": "q1", "sha256": "ab"}}),
            Value::Null,
            &[ok(json!({"sha256": "ab", "size": 12}))],
        );
        assert_eq!(reply, data("read_upload", json!("ab")));
        assert_eq!(
            sent,
            [json!({"endpoint": "read_upload", "query": {"company": "ACME", "request": "q1"}})]
        );

        let results =
            json!([{"request": "q1", "outcome": "done", "document": "d1", "reason": null}]);
        let (reply, sent) = ask(
            json!({"operation": "answer_requests", "input": {"results": results}}),
            Value::Null,
            &[ok(json!({}))],
        );
        assert_eq!(reply, data("answer_requests", Value::Null));
        let body: Value = serde_json::from_str(sent[0]["body"].as_str().unwrap()).unwrap();
        assert_eq!(body, json!({"company": "ACME", "results": results}));

        let overview = json!({"version": 1, "made_at": "2026-12-31T10:00:00Z", "sections": []});
        for overview in [overview, Value::Null] {
            let input = json!({"reader": "r", "overview": overview});
            let (reply, sent) = ask(
                json!({"operation": "send_overview", "input": input}),
                Value::Null,
                &[ok(json!({}))],
            );
            assert_eq!(reply, data("send_overview", Value::Null));
            assert_eq!(sent[0]["endpoint"], "send_overview");
            let body: Value = serde_json::from_str(sent[0]["body"].as_str().unwrap()).unwrap();
            assert_eq!(
                body,
                json!({"company": "ACME", "reader": "r", "overview": overview})
            );
        }
    }

    #[test]
    fn vendors_are_read_listed_and_changed() {
        let values = json!({"name": " Example\tEnergy ", "email": "",
            "address": {"street": "Hauptstraße 1\n", "street2": "", "postal_code": "4020",
                "city": "Linz", "region": "", "country": "AT"}});
        let found = json!({"id": "v2", "revision": "r2", "active": true, "values": values,
            "changed_at": "2026-12-31T10:00:00Z", "changed_by": " ", "url": null});
        let vendor = json!({"version": {"record": record("vendor", "v2"), "revision": "r2"},
            "active": true, "changed_at": "2026-12-31T10:00:00Z", "changed_by": null, "url": null,
            "values": {"name": "Example Energy", "email": "",
                "address": {"street": "Hauptstraße 1", "street2": "", "postal_code": "4020",
                    "city": "Linz", "region": "", "country": "AT"}}});
        let body = |sent: &[Value]| -> Value {
            serde_json::from_str(sent[0]["body"].as_str().unwrap()).unwrap()
        };

        let ids = json!([record("vendor", "v1"), record("vendor", "gone")]);
        let (reply, sent) = ask(
            json!({"operation": "read_vendors", "input": {"vendors": ids}}),
            Value::Null,
            &[ok(json!({"vendors": [
                {"requested": "v1", "vendor": found}, {"requested": "gone", "vendor": null}]}))],
        );
        // The ERP merged the first one into another supplier.
        let expected = json!([{"requested": record("vendor", "v1"), "vendor": vendor},
            {"requested": record("vendor", "gone"), "vendor": null}]);
        assert_eq!(reply, data("read_vendors", expected));
        assert_eq!(
            body(&sent),
            json!({"company": "ACME", "ids": ["v1", "gone"]})
        );
        let (reply, _) = ask(
            json!({"operation": "read_vendors", "input": {"vendors": ids}}),
            Value::Null,
            // This must not look like a deleted supplier.
            &[ok(json!({"vendors": [{"requested": "v1"}]}))],
        );
        assert_eq!(reply, json!({"status": "error", "data": "unavailable"}));

        let (reply, sent) = ask(
            json!({"operation": "list_vendors"}),
            json!("page-2"),
            &[ok(json!({"items": [found], "next_cursor": null}))],
        );
        assert_eq!(
            reply,
            data(
                "list_vendors",
                json!({"items": [vendor], "next_cursor": null})
            )
        );
        assert_eq!(
            sent[0]["query"],
            json!({"company": "ACME", "cursor": "page-2"})
        );

        // A server module that knows all bank accounts of a supplier.
        let mut all = found.clone();
        all["other_accounts"] = json!([{"iban": "DE1 ", "bic": "", "bank": "x"}]);
        let (reply, _) = ask(
            json!({"operation": "list_vendors"}),
            Value::Null,
            &[ok(json!({"items": [all], "next_cursor": null}))],
        );
        assert_eq!(
            reply["data"]["data"]["items"][0]["values"]["other_accounts"],
            json!([{"iban": "DE1", "bic": ""}])
        );

        let input = json!({"expected": {"record": record("vendor", "v2"), "revision": "r1"},
            "values": {"name": "Example Energy"}});
        let (reply, sent) = ask(
            json!({"operation": "update_vendor", "input": input}),
            Value::Null,
            &[ok(json!({"vendor": found}))],
        );
        assert_eq!(reply, data("update_vendor", vendor));
        assert_eq!(
            body(&sent),
            json!({"company": "ACME", "expected": {"id": "v2", "revision": "r1"},
                "values": {"name": "Example Energy"}})
        );
    }

    #[test]
    fn companies_are_listed_without_a_company() {
        let reply = json!({"companies": [{"id": "3", "name": "Third\n Ltd"}]});
        let (found, calls) = ask(json!({"operation": "list_companies"}), Value::Null, &[ok(reply)]);
        let expected = json!([{"id": "3", "label": "Third Ltd"}]);
        assert_eq!(found, data("list_companies", expected));
        assert_eq!(calls[0]["query"], json!({}));
    }

    #[test]
    fn changed_vendors_are_reported_if_the_server_module_can() {
        let mut found = json!({"position": "e:2", "reset": false, "bank_periods": [],
            "invoices": [], "requests": []});
        let request = json!({"operation": "read_changes", "input": {"reader": "r",
            "position": "e:1", "wait_seconds": 0, "accepts": ["find_vendors"]}});
        let (reply, _) = ask(request.clone(), Value::Null, &[ok(found.clone())]);
        assert_eq!(reply["data"]["data"].get("vendors"), None);
        found["vendors"] = json!(["v1"]);
        let (reply, _) = ask(request, Value::Null, &[ok(found)]);
        assert_eq!(
            reply["data"]["data"]["vendors"],
            json!([record("vendor", "v1")])
        );
    }
}
