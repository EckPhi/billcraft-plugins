#!/usr/bin/env python3
"""Does in the disposable Odoo what an accountant would do there.

Usage: admin.py <base_url> <password> post <invoice>
       admin.py <base_url> <password> edit <invoice> <due date>
       admin.py <base_url> <password> cancel <invoice>
       admin.py <base_url> <password> delete <invoice>
       admin.py <base_url> <password> rename_vendor <vendor> <name>
       admin.py <base_url> <password> upload <company> <file name> <base64>
       admin.py <base_url> <password> upload_state <upload>
"""
import json
import sys
from http.cookiejar import CookieJar
from urllib.request import HTTPCookieProcessor, Request, build_opener
from xmlrpc.client import Fault, ServerProxy

base_url, password, action, record, *values = sys.argv[1:]
user = ServerProxy(f"{base_url}/xmlrpc/2/common").authenticate("billcraft", "admin", password, {})
call = ServerProxy(f"{base_url}/xmlrpc/2/object", allow_none=True).execute_kw
def rpc(model, method, *args, **kwargs):
    return call("billcraft", user, password, model, method, args, kwargs)


def browser():
    """Calls Odoo like a browser with a session of its own."""
    opener = build_opener(HTTPCookieProcessor(CookieJar()))

    def ask(path, **params):
        body = json.dumps({"jsonrpc": "2.0", "params": params}).encode()
        with opener.open(Request(base_url + path, body, {"Content-Type": "application/json"}), timeout=60) as response:
            reply = json.load(response)
        if "error" in reply:
            sys.exit(f"{path}: {reply['error']['data']['message']}")
        return reply["result"]

    ask("/web/session/authenticate", db="billcraft", login="admin", password=password)
    return ask


if action == "bank_payment":
    # Matches a booking on the BillCraft page.
    bill, = rpc("account.move", "read", [int(record)], ["company_id", "amount_residual"])
    company = bill["company_id"][0]
    journal, = rpc("account.journal", "search", [("type", "=", "bank"), ("company_id", "=", company)], limit=1)
    booking = rpc("account.bank.statement.line", "create", {
        "date": values[0], "journal_id": journal, "amount": -bill["amount_residual"], "payment_ref": "BillCraft test payment"})
    page = {"company_ids": [company], "company_id": company, "booking": str(booking), "invoices": [record]}
    ask = browser()
    plan = ask("/billcraft/page/bank/prepare", **page)
    ask("/billcraft/page/bank/match", **page, token=plan["token"])
    print(json.dumps({"account": str(journal), "booking": str(booking)}))
elif action == "bank_undo":
    line, = rpc("account.bank.statement.line", "read", [int(record)], ["company_id"])
    company = line["company_id"][0]
    browser()("/billcraft/page/bank/undo", company_ids=[company], company_id=company, match=record)
elif action == "post":
    call("billcraft", user, password, "account.move", "action_post", [[int(record)]])
elif action == "edit":
    call("billcraft", user, password, "account.move", "write", [[int(record)], {"invoice_date_due": values[0]}])
elif action == "cancel":
    try:
        call("billcraft", user, password, "account.move", "button_cancel", [[int(record)]])
    except Fault as fault:
        # Odoo has cancelled the bill, but it cannot send the method's empty result.
        if "cannot marshal None" not in fault.faultString:
            raise
elif action == "delete":
    call("billcraft", user, password, "account.move", "unlink", [[int(record)]])
elif action == "rename_vendor":
    call("billcraft", user, password, "res.partner", "write", [[int(record)], {"name": values[0]}])
elif action == "upload":
    # Without an address, BillCraft fetches the file.
    company = int(record)
    if not rpc("billcraft.routing", "search", [("company_id", "=", company)]):
        rpc("billcraft.routing", "create", {"company_id": company, "enabled": True})
    file = rpc("ir.attachment", "create", {
        "name": values[0], "raw": values[1]})
    opened = call("billcraft", user, password, "account.journal", "create_document_from_attachment", [[], [file]],
                  {"context": {"default_move_type": "in_invoice", "allowed_company_ids": [company]}})
    print(json.dumps({"upload": str(opened["res_id"])}))
elif action == "upload_state":
    [upload] = rpc("billcraft.upload", "read", [int(record)], ["state", "document"])
    print(json.dumps({"accepted": upload["state"] == "accepted", "document": upload["document"] or None}))
else:
    sys.exit(f"Unknown action {action}")
