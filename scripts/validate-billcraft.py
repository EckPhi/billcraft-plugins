#!/usr/bin/env python3
"""Import plugin definitions into a disposable local BillCraft server.

Usage: python3 scripts/validate-billcraft.py /path/to/billcraft
Does not sign in to providers or modify an existing BillCraft installation.
"""
import http.cookiejar
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    binary = str(Path(sys.argv[1]).resolve(strict=True))
    plugins = sorted((Path(__file__).resolve().parents[1] / 'plugins').glob('*.json'))
    if not plugins:
        raise SystemExit('No plugin definitions found.')
    env = {key: value for key, value in os.environ.items() if not key.startswith('BC_')}
    env.update(BC_PASSWORD='disposable-plugin-validation', BC_VNC='0')
    with tempfile.TemporaryDirectory(prefix='billcraft-plugin-validation-') as data:
        env['BC_DATA_DIR'] = data
        with tempfile.TemporaryFile(mode='w+') as errors:
            process = subprocess.Popen([binary, 'serve', '--host', '127.0.0.1', '--port', '0'], env=env, stdout=subprocess.PIPE, stderr=errors, text=True)
            address = queue.Queue()

            def read_output():
                for line in process.stdout:
                    if 'Web interface: ' in line:
                        address.put(line.split('Web interface: ', 1)[1].split()[0])

            threading.Thread(target=read_output, daemon=True).start()
            try:
                base = address.get(timeout=15)
                client = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

                def post(path, body):
                    request = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
                    with client.open(request, timeout=15) as response:
                        return json.load(response)

                post('/api/login', {'password': env['BC_PASSWORD']})
                for file in plugins:
                    try:
                        post('/api/plugins', {'definition': json.loads(file.read_text())})
                    except urllib.error.HTTPError as error:
                        raise SystemExit(f'{file.name}: rejected: {error.read().decode()}') from error
                    print(f'{file.name}: accepted by BillCraft')
            except queue.Empty:
                errors.seek(0)
                raise SystemExit('Disposable BillCraft server did not start: ' + errors.read())
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                process.stdout.close()


if __name__ == '__main__':
    main()
