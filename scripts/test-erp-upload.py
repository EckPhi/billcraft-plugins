#!/usr/bin/env python3
"""Upload supplier invoices and send notifications to a disposable BillCraft server with the client of the ERP modules.

The tests of the modules use a stand-in for BillCraft. This one shows that the real server behaves like it.
"""
import argparse
import importlib.util
from pathlib import Path
import tempfile

import billcraft_server

CLIENT = Path(__file__).resolve().parents[1] / "server/erpnext/billcraft_connector/client.py"
PDF = b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj 2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n%%EOF\n"


def load_client():
    spec = importlib.util.spec_from_file_location("erp_upload_client", CLIENT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def expect(found, expected):
    if found != expected:
        raise SystemExit(f"error: expected {expected!r}, found {found!r}")


def credential(server, organization, scopes):
    status, secret = server.request("POST", "/api/credentials", {"label": "ERP", "org_id": organization, "scopes": scopes})
    expect((status, isinstance(secret, str)), (200, True))
    return secret


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("billcraft", type=Path, help="BillCraft binary")
    args = parser.parse_args()
    client = load_client()
    with tempfile.TemporaryDirectory() as data, billcraft_server.run(args.billcraft.resolve(), data) as server:
        server.headers["X-BillCraft-Admin"] = "1"
        organization = server.request("GET", "/api/orgs")[1][0]["id"]
        upload = credential(server, organization, ["upload"])

        expect(client.check(server.base, upload), None)
        state, reason, document = client.send(server.base, upload, PDF)
        expect((state, reason), ("accepted", None))
        expect(client.send(server.base, upload, PDF), ("duplicate", "pending", document))
        # The invoice waits for its review. An accepted one could reach the ERP without anybody seeing it.
        documents = server.for_organization(organization).request("GET", "/api/documents")[1]
        expect([(found["id"], found["status"]) for found in documents], [(document, "pending")])
        for status in ("ignored", "accepted"):
            expect(server.request("POST", "/api/documents/status", {"ids": [document], "status": status, "incomplete": True})[0], 200)
            expect(client.send(server.base, upload, PDF), ("duplicate", status, document))
        expect(server.request("POST", "/api/documents/delete", {"ids": [document]})[0], 200)
        expect(client.send(server.base, upload, PDF), ("duplicate", "deleted", document))
        largest = PDF + bytes(client.MAX_SIZE - len(PDF))
        expect(client.send(server.base, upload, largest)[:2], ("accepted", None))

        # One credential can serve both. Unknown records get the same answer, so that nothing is revealed.
        both = credential(server, organization, ["upload", "notify"])
        expect((client.check(server.base, both), client.notify(server.base, both, "1")), (None, None))
        period = {"bank_account": "7", "from": "2026-12-01", "through": "2026-12-31"}
        expect(client.notify(server.base, both, "1", [period], ["17"]), None)
        expect(client.notify(server.base, both, "1", [{**period, "through": "2026-11-30"}]), "rejected")
        expect(client.notify(server.base, upload, "1"), "permission")

        read = credential(server, organization, ["read"])
        expect(client.check(server.base, read), "permission")
        for found in server.request("GET", "/api/credentials")[1]:
            expect(server.request("DELETE", f"/api/credentials/{found['id']}")[0], 200)
        expect(client.check(server.base, upload), "credential")
        expect(client.send(server.base, upload, PDF), ("failed", "credential", None))
        expect(client.notify(server.base, both, "1"), "credential")
        address = server.base
    expect(client.send(address, upload, PDF), ("failed", "unreachable", None))
    print("BillCraft accepts, recognises and refuses uploads and notifications as the ERP modules expect.")


if __name__ == "__main__":
    main()
