import base64
import hashlib
import json
import re
from datetime import datetime, timezone

from werkzeug.exceptions import BadRequest, Conflict, Forbidden, Unauthorized

from odoo import http, release
from odoo.addons.base.models.res_users import INDEX_SIZE, KEY_CRYPT_CONTEXT
from odoo.http import request
from odoo.tools.sql import escape_psql

from .. import bank, draft, records, vendors
from ..client import UPLOAD_REQUEST
from ..models.billcraft_connection import MAX_WAIT, ROWS
from ..routing import as_billcraft

MAX_ORIGINAL = 25 * 1024 * 1024
MAX_MATCHES = 50
PAGE = 25
# BillCraft reads four pages, so this many records are ranked.
RANKED = 4 * PAGE
# What BillCraft accepts. The longest cursor has 101 IDs of ten digits, so 1110 characters.
MAX_CURSOR = 2048
# BillCraft asks for up to 50 suppliers, and reads up to 100 pages of all of them.
MAX_VENDORS, VENDOR_PAGE = 50, 100


def route(name, method, max_content_length=1024 * 1024):
    # Reads use the primary database as well (no `readonly`), because a replica can lag behind a write
    # that BillCraft is checking. `max_content_length` takes precedence over web.max_file_upload_size.
    return http.route(
        f"/billcraft/v1/{name}", type="http", auth="bearer", methods=[method], csrf=False, save_session=False,
        max_content_length=max_content_length, bearer_scope="rpc")


class UnusableCompany(Forbidden):
    """Tells BillCraft the reason, see ir_http.py."""
    billcraft_code = "company"


def signed_in():
    # A repeated attempt starts again.
    request.billcraft_done = False
    # Without this header, auth="bearer" falls back to a browser session.
    if not request.httprequest.headers.get("Authorization", "").lower().startswith("bearer "):
        raise Unauthorized("The API key is missing.")


def key_expiry():
    """When the API key of this request expires, or None if it never does."""
    key = request.httprequest.headers["Authorization"].split(None, 1)[1].strip()
    # Odoo's model has no field for the hash of a key, which tells several keys of the account apart.
    request.env.cr.execute(
        "SELECT key, expiration_date FROM res_users_apikeys WHERE user_id = %s AND index = %s",
        [request.env.uid, key[:INDEX_SIZE]])
    expires = next((expires for saved, expires in request.env.cr.fetchall()
                    if KEY_CRYPT_CONTEXT.verify(key, saved)), None)
    return expires and expires.strftime("%Y-%m-%dT%H:%M:%SZ")


def env_for(company):
    """The environment of the service account, limited to one company."""
    signed_in()
    allowed = {str(found): found for found in request.env.user.company_ids.ids}
    if not isinstance(company, str) or company not in allowed:
        raise UnusableCompany("The account cannot use this company.")
    request.update_context(allowed_company_ids=[allowed[company]])
    return request.env


def query(name, limit=draft.MAX_ID):
    return clean(draft.text(request.httprequest.args.get(name), name, limit))


def idempotency_key():
    return draft.text(request.httprequest.headers.get("Idempotency-Key"), "Idempotency-Key")


def clean(value):
    # PostgreSQL cannot store this character.
    if "\0" in value:
        raise BadRequest("The request contains a null character.")
    return value


def body():
    """The JSON object in the request. Odoo keeps the raw data, so a repeated attempt can read it again."""
    if request.httprequest.mimetype != "application/json":
        raise BadRequest("The body must be JSON.")
    try:
        data = json.loads(request.httprequest.get_data())
        # Also refuses half of a surrogate pair, which has no UTF-8 encoding.
        json.dumps(data, ensure_ascii=False).encode()
    except (ValueError, RecursionError):
        raise BadRequest("The body is not valid JSON.")
    if not isinstance(data, dict):
        raise BadRequest("The body must be a JSON object.")
    if "\\u0000" in json.dumps(data):
        raise BadRequest("The request contains a null character.")
    return data


def codes(value, name, limit=20):
    """A list of short words, such as the kinds of requests."""
    if not isinstance(value, list) or len(value) > limit or not all(
            isinstance(item, str) and re.fullmatch(r"[a-z_]{1,40}", item) for item in value):
        raise BadRequest(f"{name} is invalid.")
    return value


def digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def reply(data):
    # Errors after this point must not look like a refused request, see ir_http.py.
    request.billcraft_done = True
    return request.make_json_response(data)


class BillcraftController(http.Controller):
    @route("health", "GET")
    def health(self, **_query):
        env = env_for(query("company"))
        Journal = env["account.journal"]
        ready = (env["account.move"].has_access("create") and Journal.has_access("read")
                 and Journal.search_count([*Journal._check_company_domain(env.company), ("type", "=", "purchase")]))
        return reply({
            "state": "ready" if ready else "degraded",
            "provider_version": f"Odoo {release.version}",
            "observed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "credential_expires_at": key_expiry(),
        })

    @route("companies", "GET")
    def companies(self, **_query):
        """For the setup in BillCraft, before it knows the company."""
        signed_in()
        return reply({"companies": [
            {"id": str(company.id), "name": company.name} for company in request.env.user.company_ids[:500]]})

    @route("draft", "POST")
    def draft(self, **_query):
        return self._save("invoice")

    @route("credit_note", "POST")
    def credit_note(self, **_query):
        return self._save("credit_note")

    @route("divided_invoice", "POST")
    def divided_invoice(self, **_query):
        """A bill or a credit note that is divided among analytic accounts."""
        return self._save(None)

    def _save(self, kind):
        data = body()
        env = env_for(data.get("company"))
        # Checked first, because a saved reply needs the same rights as the write.
        env["account.move"].check_access("create")
        operation = kind or "divided"
        try:
            if kind is None:
                kind = data["kind"]
                shares = data["shares"]
                if kind not in ("invoice", "credit_note") or not shares:
                    raise BadRequest("kind or shares is invalid.")
            else:
                # Only its own endpoint divides a bill.
                shares = []
            values = draft.parse(data, kind, shares)
        except (KeyError, TypeError, ValueError):
            raise BadRequest("A field of the draft is missing or invalid.")

        def save():
            bill = env["account.move"]._billcraft_save(values, kind)
            return {"id": str(bill.id), "revision": bill._billcraft_snapshot()["revision"]}

        # The key belongs to the operation too. Requests for bills keep the digest that older versions have stored.
        content = digest(data) if operation == "invoice" else digest(operation, data)
        return reply({"invoice": env["billcraft.request"]._once(
            "draft", idempotency_key(), values["document"], content, save)})

    @route("draft_result", "GET")
    def draft_result(self, **_query):
        env = env_for(query("company"))
        env["account.move"].check_access("read")
        return reply({"invoice": env["billcraft.request"]._saved_reply(
            "draft", idempotency_key(), query("document"))})

    # Slightly more than the limit, so that Odoo reads a file that is too large and can answer.
    @route("original", "POST", max_content_length=MAX_ORIGINAL + 1024 * 1024)
    def original(self, **_query):
        env = env_for(query("company"))
        env["account.move"].check_access("write")
        document, invoice, file_name = query("document"), query("invoice"), query("file_name")
        if request.httprequest.mimetype != "application/pdf":
            raise BadRequest("The body must be a PDF.")
        content = request.httprequest.get_data()
        if len(content) > MAX_ORIGINAL:
            raise BadRequest("The file is larger than 25 MiB.")
        sha256 = hashlib.sha256(content)
        expected = f"sha-256=:{base64.b64encode(sha256.digest()).decode()}:"
        if request.httprequest.headers.get("Content-Digest") != expected:
            raise BadRequest("Content-Digest does not match the body.")
        sha256 = sha256.hexdigest()

        def attach():
            bill = env["account.move"]._billcraft_editable(invoice, document)
            return {"id": str(bill._billcraft_attach(file_name, content, sha256).id), "sha256": sha256}

        return reply({"attachment": env["billcraft.request"]._once(
            "original", idempotency_key(), document, digest(document, invoice, file_name, sha256), attach)})

    @route("invoice", "GET")
    def invoice(self, **_query):
        env = env_for(query("company"))
        bill = env["account.move"]._billcraft_find([("id", "=", records.number(query("id")))])
        credit_notes = request.httprequest.args.get("credit_notes") == "1"
        return reply({"invoice": bill._billcraft_snapshot(credit_notes) if bill else None})

    @route("invoices", "GET")
    def invoices(self, **_query):
        env = env_for(query("company"))
        document, invoice_number = query("document"), query("invoice_number").strip()
        Move = env["account.move"]
        # Older adapters would take a credit note for a bill.
        kinds = [] if request.httprequest.args.get("credit_notes") == "1" else [("move_type", "=", "in_invoice")]
        same_document = Move._billcraft_find([("billcraft_document", "=", document), *kinds])
        # The database finds a few too many. BillCraft ignores case and surrounding spaces in the same way.
        domain = [("id", "not in", same_document.ids), ("ref", "ilike", escape_psql(invoice_number)), *kinds]
        if "vendor" in request.httprequest.args:
            domain.append(("commercial_partner_id", "=", records.number(query("vendor"))))
        same_number = Move._billcraft_find(
            domain, lambda bill: bill.ref.strip().lower() == invoice_number.lower())
        matches = [*(("document", bill) for bill in same_document), *(("invoice_number", bill) for bill in same_number)]
        return reply({"matches": [
            {"basis": basis, "invoice": bill._billcraft_snapshot()} for basis, bill in matches[:MAX_MATCHES]]})

    @route("search", "GET")
    def search(self, **_query):
        env = env_for(query("company"))
        kind = query("kind")
        domain = records.domain(env, kind)
        # The best matches come first. After the ranked pages, the others follow by ID. The cursor holds the
        # last ID, or 0 while the pages are ranked, and the IDs of all ranked pages. So a rename between two
        # pages neither hides nor repeats a record.
        after, shown = 0, []
        if text := clean(request.httprequest.args.get("text", "")).strip():
            pattern = escape_psql(text)
            if kind == "vendor":
                domain += ["|", ("vat", "ilike", pattern)]
            domain.append(("name", "ilike", pattern))
        Model = env[records.MODELS[kind]]
        if "cursor" in request.httprequest.args:
            last, *shown = query("cursor", MAX_CURSOR).split(",")
            after, shown = records.number(last), [records.number(found) for found in shown]
            if (0 in shown or len(shown) not in range(PAGE, RANKED + 1, PAGE)
                    or (last != "0" and not (after and len(shown) == RANKED))):
                raise BadRequest("Invalid cursor.")
            domain += [("id", ">", after), ("id", "not in", shown)]
        if len(shown) < RANKED:
            found = Model.search(domain, order="id").sorted(lambda record: records.closeness(text, record))
            page = found[:PAGE]
            shown += page.ids
        else:
            found = Model.search(domain, order="id", limit=PAGE + 1)
            page = found[:PAGE]
            after = page[-1:].id or after
        return reply({"items": [records.describe(record) for record in page],
                      "next_cursor": ",".join(map(str, [after, *shown])) if len(found) > PAGE else None})

    def _bank_window(self):
        env = env_for(query("company"))
        if not env.user.has_group("billcraft_connector.group_connector"):
            raise Forbidden("Bank evidence access is not enabled for this account.")
        journal = bank.journal_for(env, query("account"))
        return env, journal, *bank.window(query("from", 10), query("through", 10))

    @route("booked_transactions", "GET")
    def booked_transactions(self, **_query):
        return reply(bank.page(*self._bank_window(), request.httprequest.args.get("cursor"), allocations=False))

    @route("confirmed_allocations", "GET")
    def confirmed_allocations(self, **_query):
        args = request.httprequest.args
        return reply(bank.page(*self._bank_window(), args.get("cursor"), allocations=True,
                               credit_notes=args.get("credit_notes") == "1"))

    @route("coverage", "GET")
    def coverage(self, **_query):
        self._bank_window()
        return reply({"state": "unknown", "intervals": [], "source": None, "last_successful_at": None})

    def _live_env(self, company):
        env = env_for(company)
        # People with rights for bills could otherwise take changes away from BillCraft, or answer for it.
        if not env.user.has_group("billcraft_connector.group_connector"):
            raise Forbidden("This account is not the one of BillCraft.")
        # The same rights as for the drafts, because the list also contains uploaded bills.
        for right in ("read", "create"):
            env["account.move"].check_access(right)
        return env

    @route("changes", "POST")
    def changes(self, **_query):
        data = body()
        env = self._live_env(data.get("company"))
        reader, position, wait = data.get("reader"), data.get("position"), data.get("wait")
        if not isinstance(reader, str) or not re.fullmatch(r"[\w-]{1,100}", reader, re.ASCII):
            raise BadRequest("reader is invalid.")
        if position is not None and (not isinstance(position, str) or len(position) > 100):
            raise BadRequest("position is invalid.")
        if type(wait) is not int or wait < 0:
            raise BadRequest("wait is invalid.")
        accepts = codes(data.get("accepts"), "accepts")
        return reply(env["billcraft.connection"]._billcraft_read(
            reader, position, min(wait, MAX_WAIT), accepts))

    @route("results", "POST")
    def results(self, **_query):
        data = body()
        env = self._live_env(data.get("company"))
        results = data.get("results")
        if not isinstance(results, list) or len(results) > ROWS:
            raise BadRequest("results is invalid.")
        for result in results:
            if not isinstance(result, dict) or not isinstance(result.get("request"), str):
                raise BadRequest("results is invalid.")
            codes([result.get("outcome")], "outcome")
            if not all(result.get(name) is None or isinstance(result[name], str) for name in ("document", "reason")):
                raise BadRequest("results is invalid.")
        env["billcraft.connection"]._billcraft_finish(results)
        return reply({})

    @route("overview", "POST")
    def overview(self, **_query):
        data = body()
        env = self._live_env(data.get("company"))
        reader, found = data.get("reader"), data.get("overview")
        if not isinstance(reader, str) or "overview" not in data or not (found is None or isinstance(found, dict)):
            raise BadRequest("reader or overview is invalid.")
        env["billcraft.connection"]._billcraft_store_overview(reader, found)
        return reply({})

    @route("upload", "GET")
    def upload(self, **_query):
        env = self._live_env(query("company"))
        row = env["billcraft.change"].sudo().search(
            [("company_id", "=", env.company.id), ("token", "=", query("request")), ("kind", "=", UPLOAD_REQUEST)])
        content = row.upload_id.attachment_id.raw
        if not content:
            # Not a 404, because that would mean that this module is missing.
            raise Conflict("The file is no longer there.")
        return request.make_response(bytes(content), [("Content-Type", "application/pdf")])

    @route("read_vendors", "POST")
    def read_vendors(self, **_query):
        data = body()
        env = self._live_env(data.get("company"))
        ids = data.get("ids")
        if not isinstance(ids, list) or len(ids) > MAX_VENDORS or not all(isinstance(id, str) for id in ids):
            raise BadRequest("ids is invalid.")
        found = {id: env["res.partner"]._billcraft_vendor(id) for id in ids}
        return reply({"vendors": [
            {"requested": id, "vendor": vendors.reply(partner._billcraft_vendor_snapshot()) if partner else None} for id, partner in found.items()]})

    @route("list_vendors", "GET")
    def list_vendors(self, **_query):
        env = self._live_env(query("company"))
        after = records.number(query("cursor")) if "cursor" in request.httprequest.args else 0
        partners = env["res.partner"]
        found = partners.search([*partners._billcraft_vendor_domain(), ("id", ">", after)], order="id", limit=VENDOR_PAGE + 1)
        page = found[:VENDOR_PAGE]
        return reply({"items": [vendors.reply(partner._billcraft_vendor_snapshot()) for partner in page],
                      "next_cursor": str(page[-1].id) if len(found) > VENDOR_PAGE else None})

    @route("update_vendor", "POST")
    def update_vendor(self, **_query):
        data = body()
        env = self._live_env(data.get("company"))
        values, expected = vendors.checked_update(data.get("values")), data.get("expected")
        if values is None or not isinstance(expected, dict) or not isinstance(expected.get("id"), str):
            raise BadRequest("expected or values is invalid. Only the synced details can be changed.")
        if not env["billcraft.connection"]._billcraft_of(env.company)._billcraft_accepts(vendors.FIND):
            raise Forbidden("The vendor sync is not turned on in BillCraft.")
        partner = env["res.partner"]._billcraft_vendor(expected["id"])
        if not partner:
            raise Conflict("The supplier no longer exists.")
        partner.check_access("write")
        if partner._billcraft_vendor_snapshot()["revision"] != expected.get("revision"):
            raise Conflict("The supplier has changed.")
        # If somebody else changes the supplier now, PostgreSQL refuses this change, and Odoo repeats the request.
        as_billcraft(partner)._billcraft_vendor_save(values)
        env.cr.flush()
        return reply({"vendor": vendors.reply(partner._billcraft_vendor_snapshot())})

    @route("records", "POST")
    def records(self, **_query):
        data = body()
        env = env_for(data.get("company"))
        kind, ids = data.get("kind"), data.get("ids")
        if not isinstance(kind, str) or not isinstance(ids, list):
            raise BadRequest("kind or ids is invalid.")
        records.domain(env, kind)
        return reply({"records": [records.describe(record) for record in records.find(env, kind, ids)]})
