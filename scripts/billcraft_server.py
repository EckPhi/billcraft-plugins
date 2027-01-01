"""Run a disposable BillCraft server on a loopback address, for the scripts that test plugins."""
import base64
import contextlib
import copy
import hashlib
import hmac
import http.cookiejar
import json
import os
import queue
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

PASSWORD = "disposable-plugin-validation"
JSON_TYPE = "application/json"


class ServerError(Exception):
    """The server did not start."""


class Client:
    """A signed-in API client."""

    def __init__(self, base):
        self.base = base
        self.headers = {}
        # The server is on this computer, so never use a configured proxy.
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        status, reply = self.request("POST", "/api/login", {"password": PASSWORD})
        if status != 200:
            raise ServerError(f"Could not sign in to the disposable BillCraft server: {reply}")
        if self.request("GET", "/api/auth")[1].get("needsAdministrator"):
            self.become_administrator()

    def become_administrator(self):
        """Since 2.16.0, the server password only creates an administrator, who needs a second step."""
        def post(path, body):
            status, reply = self.request("POST", path, body)
            if status != 200:
                raise ServerError(f"Could not create an administrator of the disposable BillCraft server: {reply}")
            return reply

        # A server that starts again with the same data gets another one.
        post("/api/administrator", {"name": f"validation-{uuid.uuid4().hex[:12]}", "password": PASSWORD})
        secret = post("/api/account/codes/start", {})["secret"]
        post("/api/account/codes", {"password": PASSWORD, "secret": secret, "code": one_time_code(secret)})

    def for_organization(self, organization):
        """Return a client with the same login whose requests apply to `organization`."""
        client = copy.copy(self)
        client.headers = {**self.headers, "X-Org": organization}
        return client

    def request(self, method, path, body=None, content_type=JSON_TYPE):
        """Return the status and the parsed reply. An error status does not raise."""
        if body is not None and content_type == JSON_TYPE:
            body = json.dumps(body).encode()
        request = urllib.request.Request(
            self.base + path, data=body, method=method,
            headers={**self.headers, "Content-Type": content_type})
        try:
            with self.opener.open(request, timeout=60) as response:
                status, data = response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                status, data = error.code, error.read()
        try:
            return status, json.loads(data)
        except ValueError:
            return status, data.decode(errors="replace")


def one_time_code(secret):
    """The code that an authenticator app shows now (RFC 6238)."""
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.digest(key, (int(time.time()) // 30).to_bytes(8, "big"), hashlib.sha1)
    start = digest[-1] & 15
    return f"{(int.from_bytes(digest[start:start + 4], 'big') & 0x7fffffff) % 1_000_000:06}"


@contextlib.contextmanager
def run(binary, data, extra_env=None):
    """Start `binary` with the data folder `data`, yield a client, and stop the server."""
    # Settings of a real installation must not reach the disposable one.
    env = {key: value for key, value in os.environ.items() if not key.startswith(("BC_", "BILLCRAFT_"))}
    # The rescue lets the password create an administrator again after a restart. Older versions ignore it.
    env.update(BC_PASSWORD=PASSWORD, BC_PASSWORD_RESCUE="1", BC_VNC="0", BC_DATA_DIR=str(data), **(extra_env or {}))
    with tempfile.TemporaryFile(mode="w+", errors="replace") as errors:
        process = subprocess.Popen([str(binary), "serve", "--host", "127.0.0.1", "--port", "0"],
                                   env=env, stdout=subprocess.PIPE, stderr=errors, text=True)
        address = queue.Queue()

        def read_output():
            # Keep reading after the address, because a full pipe would block the server.
            for line in process.stdout:
                if "Web interface: " in line:
                    address.put(line.split("Web interface: ", 1)[1].split()[0])
            address.put(None)

        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()
        try:
            try:
                base = address.get(timeout=30)
            except queue.Empty:
                base = None
            if base is None:
                errors.seek(0)
                raise ServerError("Disposable BillCraft server did not start: " + errors.read())
            yield Client(base)
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            reader.join(timeout=5)
            process.stdout.close()
