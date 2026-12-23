import json
from pathlib import Path
import runpy
import tempfile
import unittest

CHECK_VERSION = runpy.run_path(str(Path(__file__).resolve().parents[1]
                                   / "scripts/build-supplier-packages.py"))["check_version"]


class PackageVersionTests(unittest.TestCase):
    def test_requires_new_version_for_changed_package(self):
        with tempfile.TemporaryDirectory() as folder:
            package = Path(folder) / "provider.json"
            original = {"version": "0.1.0", "wasm": {"sha256": "old"}}
            artifact_change = {"version": "0.1.0", "wasm": {"sha256": "new"}}
            CHECK_VERSION(package, original)
            package.write_text(json.dumps(original))
            CHECK_VERSION(package, original)
            with self.assertRaisesRegex(ValueError, "Bump version"):
                CHECK_VERSION(package, artifact_change)
            with self.assertRaisesRegex(ValueError, "Bump version"):
                CHECK_VERSION(package, {**original, "hostCapability": {"kind": "local"}})
            CHECK_VERSION(package, {**artifact_change, "version": "0.1.1"})


if __name__ == "__main__":
    unittest.main()
