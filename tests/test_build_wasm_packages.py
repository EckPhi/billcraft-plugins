import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from zipfile import ZipFile

BUILDER = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/build-wasm-packages.py"))
EMPTY_WASM = b"\0asm\x01\0\0\0"


class PackageTests(unittest.TestCase):
    def test_archive_has_readable_manifest_and_raw_module(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "provider.zip"
            BUILDER["write_package"](output, {"version": "1.0.0"}, EMPTY_WASM)
            with ZipFile(output) as archive:
                self.assertEqual(archive.namelist(), ["manifest.json", "plugin.wasm"])
                manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual(manifest["wasm"], {"sha256": hashlib.sha256(EMPTY_WASM).hexdigest()})
                self.assertEqual(archive.read("plugin.wasm"), EMPTY_WASM)

    def test_version_bump_required_for_changed_module_or_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            previous = Path(directory) / "previous.zip"
            candidate = Path(directory) / "candidate.zip"
            manifest = {"version": "1.0.0"}
            BUILDER["write_package"](previous, manifest, EMPTY_WASM)
            BUILDER["write_package"](candidate, manifest, EMPTY_WASM)
            self.assertEqual(previous.read_bytes(), candidate.read_bytes())
            BUILDER["check_version"](previous, candidate)
            for changed, module in [(manifest, EMPTY_WASM + b"\0\x02\x01x"),
                                    ({**manifest, "hostCapability": {"kind": "local"}}, EMPTY_WASM)]:
                BUILDER["write_package"](candidate, changed, module)
                with self.assertRaisesRegex(ValueError, "Bump version"):
                    BUILDER["check_version"](previous, candidate)
                BUILDER["write_package"](candidate, {**changed, "version": "1.0.1"}, module)
                BUILDER["check_version"](previous, candidate)
