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

    def test_only_an_explicit_removal_drops_a_listed_plugin(self):
        path = self.plugin("1.0.0")
        other = self.root / "plugins" / "other.json"
        other.write_text(json.dumps({"id": "other", "name": "Other", "version": "1.0.0"}))
        floors = {**self.floors, "other": "2.8.0"}
        one = catalog.build_index(self.root, floors)
        removed = frozenset({"vendor"})
        with self.assertRaisesRegex(ValueError, "still has a package"):
            catalog.build_index(self.root, floors, one, removed=removed)
        path.unlink()
        # A package that is missing by accident stays listed.
        self.assertEqual(catalog.build_index(self.root, floors, one), one)
        two = catalog.build_index(self.root, floors, one, removed=removed)
        self.assertEqual(two["generation"], 2)
        self.assertEqual(two["plugins"], [p for p in one["plugins"] if p["id"] == "other"])
        self.assertEqual(catalog.build_index(self.root, floors, two, removed=removed), two)

    def test_the_removal_list_must_contain_plugin_ids(self):
        path = self.root / "removed.json"
        path.write_text('["vendor"]')
        self.assertEqual(catalog.read_removed(path), {"vendor"})
        for value in ('"vendor"', '{"vendor": true}', "[1]"):
            path.write_text(value)
            with self.assertRaisesRegex(ValueError, "list of plugin IDs"):
                catalog.read_removed(path)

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

    def test_rejects_an_explicit_null_or_empty_compatibility_floor(self):
        path = self.plugin("1.0.0")
        for floor in (None, ""):
            with self.subTest(floor=floor):
                manifest = json.loads(path.read_text())
                manifest["minBillCraftVersion"] = floor
                path.write_text(json.dumps(manifest))
                with self.assertRaisesRegex(ValueError, "Expected a stable version"):
                    catalog.build_index(self.root, self.floors)

    def test_legacy_same_version_bytes_are_immutable(self):
        import shutil

        self.plugin("1.1.0")
        legacy = self.root / "legacy"
        shutil.copytree(self.root / "plugins", legacy / "plugins")
        self.plugin("1.1.0", "A different name")
        with self.assertRaisesRegex(ValueError, "version bump"):
            catalog.build_index(self.root, self.floors, legacy=legacy)


class PublicationTests(unittest.TestCase):
    def test_publication_reuses_a_partial_draft_and_checks_public_bytes(self):
        from unittest.mock import patch

        publisher_spec = importlib.util.spec_from_file_location(
            "publisher", Path(__file__).resolve().parents[1] / "scripts" / "publish-catalog-releases.py"
        )
        publisher = importlib.util.module_from_spec(publisher_spec)
        publisher_spec.loader.exec_module(publisher)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = root / "vendor.json"
            artifact.write_bytes(b"released plugin")
            scratch = root / "scratch"
            scratch.mkdir()
            release = {
                "downloadUrl": "https://github.com/EckPhi/billcraft-plugins/releases/download/vendor-v1.0.0/vendor.json",
                "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
            }
            events = []

            def command(*args):
                operation = args[2]
                events.append(operation)
                if operation == "download":
                    name, output = args[7], Path(args[9])
                    (output / name).write_bytes(b"bundle" if name.endswith(".sigstore.json") else artifact.read_bytes())
                elif operation == "upload":
                    self.assertTrue(args[4].endswith(".sigstore.json"))

            def sign(_, path):
                events.append("sign")
                path.write_bytes(b"bundle")

            def download(url, path, _):
                events.append("public")
                path.write_bytes(b"bundle" if url.endswith(".sigstore.json") else artifact.read_bytes())

            def verify(path, signature):
                events.append("verify")
                self.assertEqual(path.read_bytes(), artifact.read_bytes())
                self.assertEqual(signature.read_bytes(), b"bundle")

            with (
                patch.object(publisher, "release_info", return_value={"isDraft": True, "assets": [
                    {"name": "vendor.json", "state": "uploaded"},
                    {"name": "vendor.json.sigstore.json", "state": "starter"},
                ]}),
                patch.object(publisher, "command", side_effect=command),
                patch.object(publisher, "sign", side_effect=sign),
                patch.object(publisher, "get_public", side_effect=download),
                patch.object(publisher, "verify", side_effect=verify),
            ):
                publisher.publish_asset(artifact, release, "vendor-v1.0.0", scratch)
            self.assertEqual(events, [
                "delete-asset", "download", "sign", "upload", "download", "download",
                "verify", "edit", "public", "public", "verify",
            ])
