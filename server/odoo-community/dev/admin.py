#!/usr/bin/env python3
"""Does in the disposable Odoo what an accountant would do there.

Usage: admin.py <base_url> <password> post <invoice>
       admin.py <base_url> <password> edit <invoice> <due date>
       admin.py <base_url> <password> cancel <invoice>
       admin.py <base_url> <password> delete <invoice>
       admin.py <base_url> <password> rename_vendor <vendor> <name>
"""
import sys
from xmlrpc.client import Fault, ServerProxy

base_url, password, action, record, *values = sys.argv[1:]
user = ServerProxy(f"{base_url}/xmlrpc/2/common").authenticate("billcraft", "admin", password, {})
call = ServerProxy(f"{base_url}/xmlrpc/2/object", allow_none=True).execute_kw
if action == "post":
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
else:
    sys.exit(f"Unknown action {action}")
