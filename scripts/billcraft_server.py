"""Run a disposable BillCraft server on a loopback address, for the scripts that test plugins."""
import contextlib
import copy
import http.cookiejar
import json
import os
import queue
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request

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


@contextlib.contextmanager
def run(binary, data, extra_env=None):
    """Start `binary` with the data folder `data`, yield a client, and stop the server."""
    # Settings of a real installation must not reach the disposable one.
    env = {key: value for key, value in os.environ.items() if not key.startswith(("BC_", "BILLCRAFT_"))}
    env.update(BC_PASSWORD=PASSWORD, BC_VNC="0", BC_DATA_DIR=str(data), **(extra_env or {}))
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
