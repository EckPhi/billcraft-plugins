from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
from pathlib import Path
import sys
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
transfer = importlib.import_module("test-erp-transfer")


class ProxyTests(unittest.TestCase):
    def test_only_a_successful_reply_is_lost(self):
        statuses = [503, 200, 200]

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(statuses.pop(0))
                self.end_headers()
                self.wfile.write(b'{"id": "1"}')

            def log_message(self, *args):
                pass

        erp = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=erp.serve_forever, daemon=True).start()
        proxy = transfer.Proxy(f"http://127.0.0.1:{erp.server_port}")
        for server in (erp, proxy.server):
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        proxy.lose = {"/draft": 0}
        client = build_opener(ProxyHandler({}))

        with self.assertRaises(HTTPError) as error:
            client.open(proxy.origin + "/draft")
        error.exception.close()
        self.assertEqual((error.exception.code, proxy.lost), (503, {}))
        with self.assertRaises(ConnectionError):
            client.open(proxy.origin + "/draft")
        self.assertEqual(proxy.lost, {"/draft": {"id": "1"}})
        with client.open(proxy.origin + "/draft") as response:
            self.assertEqual(response.status, 200)


if __name__ == "__main__":
    unittest.main()
