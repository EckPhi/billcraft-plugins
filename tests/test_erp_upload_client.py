"""The upload client that both ERP modules contain."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

SERVER = Path(__file__).resolve().parents[1] / "server"
COPIES = [SERVER / name / "billcraft_connector/client.py" for name in ("erpnext", "odoo-community")]
spec = importlib.util.spec_from_file_location("erp_upload_client", COPIES[0])
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)

PDF = b"%PDF-1.7 example"


class UploadClientTests(unittest.TestCase):
    def setUp(self):
        test = self
        self.requests, self.answer = [], (200, {"id": "doc-1", "duplicate": False})

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                test.requests.append((self.path, dict(self.headers), body))
                if test.answer is None:
                    return
                status, reply = test.answer
                content = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            do_GET = do_POST

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.address = f"http://127.0.0.1:{self.server.server_port}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_both_modules_have_the_same_client(self):
        self.assertEqual(*(path.read_bytes() for path in COPIES))

    def test_sends_the_file_to_the_inbox_without_export(self):
        self.assertEqual(client.send(self.address, "bc_secret", PDF), ("accepted", None, "doc-1"))
        path, headers, body = self.requests[0]
        self.assertEqual(path, "/api/documents/upload?mode=scan")
        self.assertEqual(headers["Authorization"], "Bearer bc_secret")
        self.assertIn(PDF, body)
        self.assertEqual(body.count(b"Content-Disposition"), 1)

    def test_reports_a_file_that_billcraft_already_has(self):
        self.answer = 200, {"id": "doc-1", "duplicate": True}
        self.assertEqual(client.send(self.address, "x", PDF), ("duplicate", None, "doc-1"))
        for status, place in [("pending", "pending"), ("accepted", "accepted"), ("ignored", "ignored"),
                              ("something new", None), (["pending"], None)]:
            with self.subTest(status=status):
                self.answer = 200, {"id": "doc-1", "duplicate": True, "status": status}
                self.assertEqual(client.send(self.address, "x", PDF), ("duplicate", place, "doc-1"))

    def test_failures_have_a_reason(self):
        for answer, reason in [
            ((401, {}), "credential"), ((403, {}), "permission"), ((404, {}), "address"), ((302, {}), "address"),
            ((413, {}), "too_large"), ((415, {}), "rejected"), ((429, {}), "busy"), ((500, {}), "busy"),
            ((200, b"<html>"), "address"), ((200, []), "address"), ((200, {"id": "x"}), "address"),
            (None, "unconfirmed"),
        ]:
            with self.subTest(answer=answer):
                self.requests.clear()
                self.answer = answer
                self.assertEqual(client.send(self.address, "x", PDF), ("failed", reason, None))
                # A redirect is not followed.
                self.assertEqual(len(self.requests), 1)

    def test_a_missing_server_and_a_slow_one(self):
        with patch.object(client, "TIMEOUT", 0.2):
            stop = threading.Event()
            self.addCleanup(stop.set)
            with patch.object(self.server.RequestHandlerClass, "do_POST", lambda handler: stop.wait(5)):
                self.assertEqual(client.send(self.address, "x", PDF)[1], "unconfirmed")
        self.assertEqual(client.send("http://127.0.0.1:1", "x", PDF)[1], "unreachable")

    def test_unsuitable_files_are_not_sent(self):
        for content, reason in [
            (b"", "rejected"), (b"<Invoice/>", "rejected"), (b"%PDF-" + bytes(client.MAX_SIZE), "too_large"),
        ]:
            self.assertEqual(client.send(self.address, "x", content), ("failed", reason, None))
        self.assertEqual(self.requests, [])

    def test_the_check_sends_no_file(self):
        for status, reason in [(400, None), (401, "credential"), (403, "permission"), (200, "address")]:
            self.answer = status, {}
            self.assertEqual(client.check(self.address, "x"), reason)
        self.assertEqual({body for _, _, body in self.requests}, {b""})
        self.assertEqual(client.check("http://127.0.0.1:1", "x"), "unreachable")

    def test_addresses_need_https_except_on_this_computer(self):
        for given, address in [
            (" https://billcraft.example.com/ ", "https://billcraft.example.com"),
            ("https://example.com/billcraft", "https://example.com/billcraft"),
            ("http://localhost:8787", "http://localhost:8787"), ("http://[::1]:80", "http://[::1]:80"),
        ]:
            self.assertEqual(client.clean_address(given), address)
        for given in [None, "", "billcraft", "http://example.com", "http://127.0.0.1.example.com", "ftp://localhost",
                      "https://user:x@example.com", "https://example.com?x=1", "https://example.com/#/inbox",
                      "https://exam ple.com", "https://example.com:port", "https://example.com/a\nb"]:
            with self.subTest(given=given), self.assertRaises(ValueError):
                client.clean_address(given)

    def test_credentials_cannot_add_headers(self):
        self.assertEqual(client.clean_credential("bc_1\r\n"), "bc_1")
        for given in [None, " ", "a\r\nX: y", "ä", "x" * 5000]:
            with self.subTest(given=given), self.assertRaises(ValueError):
                client.clean_credential(given)


if __name__ == "__main__":
    unittest.main()
