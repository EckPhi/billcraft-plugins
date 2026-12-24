#!/usr/bin/env python3
"""Import plugin definitions into a disposable local BillCraft server.

Usage: python3 scripts/validate-billcraft.py /path/to/billcraft
Does not sign in to providers or modify an existing BillCraft installation.
"""
import json
from pathlib import Path
import sys
import tempfile

import billcraft_server


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    binary = Path(sys.argv[1]).resolve(strict=True)
    plugins = sorted((Path(__file__).resolve().parents[1] / 'plugins').glob('*.json'))
    if not plugins:
        raise SystemExit('No plugin definitions found.')
    with tempfile.TemporaryDirectory(prefix='billcraft-plugin-validation-') as data:
        try:
            with billcraft_server.run(binary, data) as client:
                for file in plugins:
                    status, reply = client.request('POST', '/api/plugins', {'definition': json.loads(file.read_text())})
                    if status != 200:
                        raise SystemExit(f'{file.name}: rejected: {reply}')
                    print(f'{file.name}: accepted by BillCraft')
        except billcraft_server.ServerError as error:
            raise SystemExit(str(error)) from error


if __name__ == '__main__':
    main()
