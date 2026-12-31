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
from xmlrpc.client import Fault, ServerProxy

base_url, password, action, record, *values = sys.argv[1:]
user = ServerProxy(f"{base_url}/xmlrpc/2/common").authenticate("billcraft", "admin", password, {})
call = ServerProxy(f"{base_url}/xmlrpc/2/object", allow_none=True).execute_kw
def rpc(model, method, *args, **kwargs):
    return call("billcraft", user, password, model, method, args, kwargs)


if action == "bank_payment":
    bill, = rpc("account.move", "read", [int(record)], ["company_id", "amount_residual", "partner_id", "move_type"])
    company = bill["company_id"][0]
    journal, = rpc("account.journal", "search_read", [("type", "=", "bank"), ("company_id", "=", company)],
                   fields=["id", "suspense_account_id"], limit=1)
    # The supplier pays a credit note back.
    sign = 1 if bill["move_type"] == "in_refund" else -1
    booking = rpc("account.bank.statement.line", "create", {
        "date": values[0], "journal_id": journal["id"], "amount": sign * bill["amount_residual"],
        "partner_id": bill["partner_id"][0], "payment_ref": "BillCraft test payment"})
    statement, = rpc("account.bank.statement.line", "read", [booking], ["move_id"])
    payable, = rpc("account.move.line", "search_read",
                   [("move_id", "=", int(record)), ("account_id.account_type", "=", "liability_payable")],
                   fields=["id", "account_id"])
    suspense, = rpc("account.move.line", "search", [
        ("move_id", "=", statement["move_id"][0]), ("account_id", "=", journal["suspense_account_id"][0])])
    rpc("account.move.line", "write", [suspense], {"account_id": payable["account_id"][0]})
    try:
        rpc("account.move.line", "reconcile", [suspense, payable["id"]])
    except Fault as fault:
        if "cannot marshal None" not in fault.faultString:
            raise
    print(json.dumps({"account": str(journal["id"]), "booking": str(booking)}))
elif action == "bank_undo":
    try:
        rpc("account.bank.statement.line", "action_undo_reconciliation", [int(record)])
    except Fault as fault:
        if "cannot marshal None" not in fault.faultString:
            raise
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
