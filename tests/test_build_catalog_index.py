import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    "catalog", Path(__file__).resolve().parents[1] / "scripts" / "build-catalog-index.py"
)
catalog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(catalog)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "plugins").mkdir()
        self.floors = {"vendor": "2.8.0"}

    def plugin(self, version, name="Vendor"):
        path = self.root / "plugins" / "vendor.json"
        path.write_text(json.dumps({"id": "vendor", "name": name, "version": version}))
        return path

    def test_retains_older_releases_and_is_idempotent(self):
        path = self.plugin("1.0.0")
        one = catalog.build_index(self.root, self.floors)
        release = one["plugins"][0]["releases"][0]
        self.assertEqual(release["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(release["minBillCraftVersion"], "2.8.0")
        self.assertTrue(release["downloadUrl"].endswith("/vendor-v1.0.0/vendor.json"))
        self.plugin("1.1.0")
        two = catalog.build_index(self.root, self.floors, one)
        self.assertEqual(two["generation"], 2)
        self.assertEqual([r["version"] for r in two["plugins"][0]["releases"]], ["1.1.0", "1.0.0"])
        self.assertEqual(catalog.build_index(self.root, self.floors, two), two)
        path.unlink()
        self.assertEqual(catalog.build_index(self.root, self.floors, two), two)

    def test_rejects_reuse_downgrade_and_changed_compatibility(self):
        self.plugin("1.1.0")
        previous = catalog.build_index(self.root, self.floors)
        self.plugin("1.1.0", "A different name")
        with self.assertRaisesRegex(ValueError, "version bump"):
            catalog.build_index(self.root, self.floors, previous)
        self.plugin("1.0.0")
        with self.assertRaisesRegex(ValueError, "downgrade"):
            catalog.build_index(self.root, self.floors, previous)
        self.plugin("1.1.0")
        with self.assertRaisesRegex(ValueError, "version bump"):
            catalog.build_index(self.root, {"vendor": "2.9.0"}, previous)

    def test_legacy_same_version_bytes_are_immutable(self):
        import shutil

        self.plugin("1.1.0")
        legacy = self.root / "legacy"
        shutil.copytree(self.root / "plugins", legacy / "plugins")
        self.plugin("1.1.0", "A different name")
        with self.assertRaisesRegex(ValueError, "version bump"):
            catalog.build_index(self.root, self.floors, legacy=legacy)
