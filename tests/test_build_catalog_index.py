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

    def plugin(self, version, name="Vendor", floor="2.8.0"):
        path = self.root / "plugins" / "vendor.json"
        path.write_text(json.dumps(
            {"id": "vendor", "name": name, "version": version, "minBillCraftVersion": floor}
        ))
        return path

    def test_retains_older_releases_and_is_idempotent(self):
        path = self.plugin("1.0.0")
        one = catalog.build_index(self.root)
        release = one["plugins"][0]["releases"][0]
        self.assertEqual(release["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(release["minBillCraftVersion"], "2.8.0")
        self.assertTrue(release["downloadUrl"].endswith("/vendor-v1.0.0/vendor.json"))
        self.plugin("1.1.0")
        two = catalog.build_index(self.root, one)
        self.assertEqual(two["generation"], 2)
        self.assertEqual([r["version"] for r in two["plugins"][0]["releases"]], ["1.1.0", "1.0.0"])
        self.assertEqual(catalog.build_index(self.root, two), two)
        path.unlink()
        self.assertEqual(catalog.build_index(self.root, two), two)

    def test_only_an_explicit_removal_drops_a_listed_plugin(self):
        path = self.plugin("1.0.0")
        other = self.root / "plugins" / "other.json"
        other.write_text(json.dumps(
            {"id": "other", "name": "Other", "version": "1.0.0", "minBillCraftVersion": "2.8.0"}
        ))
        one = catalog.build_index(self.root)
        removed = frozenset({"vendor"})
        with self.assertRaisesRegex(ValueError, "still has a package"):
            catalog.build_index(self.root, one, removed=removed)
        path.unlink()
        # A package that is missing by accident stays listed.
        self.assertEqual(catalog.build_index(self.root, one), one)
        two = catalog.build_index(self.root, one, removed=removed)
        self.assertEqual(two["generation"], 2)
        self.assertEqual(two["plugins"], [p for p in one["plugins"] if p["id"] == "other"])
        self.assertEqual(catalog.build_index(self.root, two, removed=removed), two)

    def test_a_removed_release_is_dropped_and_its_version_stays_reserved(self):
        self.plugin("1.0.0")
        one = catalog.build_index(self.root)
        self.plugin("1.1.0")
        two = catalog.build_index(self.root, one)
        removed = frozenset({"vendor@1.0.0", "vendor@1.1.0"})
        with self.assertRaisesRegex(ValueError, "vendor 1.1.0 is listed in catalog-removed.json"):
            catalog.build_index(self.root, two, removed=removed)
        path = self.plugin("1.2.0", floor="2.9.0")
        three = catalog.build_index(self.root, two, removed=removed)
        self.assertEqual(three["generation"], 3)
        self.assertEqual([r["version"] for r in three["plugins"][0]["releases"]], ["1.2.0"])
        self.assertEqual(catalog.build_index(self.root, three, removed=removed), three)
        path.unlink()
        self.assertEqual(catalog.build_index(self.root, three, removed=removed), three)

    def test_a_removed_release_still_prevents_a_downgrade(self):
        self.plugin("1.0.0")
        one = catalog.build_index(self.root)
        with self.assertRaisesRegex(ValueError, "downgrade"):
            catalog.build_index(self.root, one, removed=frozenset({"vendor@1.1.0"}))

    def test_removing_every_release_requires_removing_the_plugin(self):
        path = self.plugin("1.0.0")
        one = catalog.build_index(self.root)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "vendor has no releases left"):
            catalog.build_index(self.root, one, removed=frozenset({"vendor@1.0.0"}))

    def test_the_removal_list_must_contain_plugin_ids_or_releases(self):
        path = self.root / "removed.json"
        path.write_text('["vendor", "other@1.0.0"]')
        self.assertEqual(catalog.read_removed(path), {"vendor", "other@1.0.0"})
        for value in ('"vendor"', '{"vendor": true}', "[1]", '["vendor@"]', '["vendor@1.0"]', '["vendor 1.0.0"]'):
            path.write_text(value)
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "list of plugin IDs"):
                catalog.read_removed(path)

    def test_rejects_reuse_downgrade_and_changed_compatibility(self):
        self.plugin("1.1.0")
        previous = catalog.build_index(self.root)
        self.plugin("1.1.0", "A different name")
        with self.assertRaisesRegex(ValueError, "version bump"):
            catalog.build_index(self.root, previous)
        self.plugin("1.0.0")
        with self.assertRaisesRegex(ValueError, "downgrade"):
            catalog.build_index(self.root, previous)
        self.plugin("1.1.0", floor="2.9.0")
        with self.assertRaisesRegex(ValueError, "version bump"):
            catalog.build_index(self.root, previous)

    def test_every_plugin_must_declare_its_minimum_billcraft_version(self):
        path = self.plugin("1.0.0")
        manifest = json.loads(path.read_text())
        missing = {key: value for key, value in manifest.items() if key != "minBillCraftVersion"}
        for candidate in (missing, {**manifest, "minBillCraftVersion": None},
                          {**manifest, "minBillCraftVersion": ""}):
            with self.subTest(manifest=candidate):
                path.write_text(json.dumps(candidate))
                with self.assertRaisesRegex(ValueError, "vendor needs minBillCraftVersion"):
                    catalog.build_index(self.root)

    def test_legacy_same_version_bytes_are_immutable(self):
        import shutil

        self.plugin("1.1.0")
        legacy = self.root / "legacy"
        shutil.copytree(self.root / "plugins", legacy / "plugins")
        self.plugin("1.1.0", "A different name")
        with self.assertRaisesRegex(ValueError, "version bump"):
            catalog.build_index(self.root, legacy=legacy)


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
