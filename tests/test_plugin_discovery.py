"""Build generated example plugins the way a new plugin folder is built."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder = load("build-wasm-packages")
catalog = load("build-catalog-index")

CARGO_TOML = """[package]
name = "{crate}"
version = "0.1.0"
edition = "2021"

[lib]
crate-type = ["cdylib"]

[dependencies]
billcraft-guest = {{ path = "../../shared/billcraft-guest" }}
serde_json = "1"
"""
EXPORTER = """
billcraft_guest::exporter!(|| Ok("Connected".into()), |_| Ok("Delivered".into()));
"""
SUPPLIER = """
use billcraft_guest::supplier::outcome;

billcraft_guest::supplier!(include_str!("../manifest.json"), |_| outcome("no_result", vec![]));
"""


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "src"
        self.source.mkdir()

    def example(self, plugin_id, kind, code, **fields):
        folder = self.source / plugin_id
        (folder / "src").mkdir(parents=True)
        manifest = {
            "id": plugin_id, "name": "Example", "version": "1.0.0", "minBillCraftVersion": "2.8.0",
            "kind": kind, "schemaVersion": 1, "contractVersion": 1, "wasmAbiVersion": 1, **fields,
        }
        (folder / "manifest.json").write_text(json.dumps(manifest))
        # The crate name differs from the plugin ID, so it has to come from Cargo.
        (folder / "Cargo.toml").write_text(CARGO_TOML.format(crate=f"{plugin_id}-guest"))
        (folder / "Cargo.lock").write_text("version = 4\n")
        (folder / "src/lib.rs").write_text(code)
        return folder

    def test_builds_and_indexes_an_example_of_each_kind(self):
        shutil.copytree(ROOT / "shared", self.root / "shared", ignore=shutil.ignore_patterns("target"))
        folders = [
            self.example("example-exporter", "exporter", EXPORTER),
            self.example("example-supplier", "supplier-data-provider", SUPPLIER,
                         schemaVersion=2, capabilities={"jurisdiction": "AT"}),
        ]
        for folder in folders:
            subprocess.run(["cargo", "generate-lockfile", "--manifest-path", str(folder / "Cargo.toml")],
                           check=True, capture_output=True)
        dist = self.root / "dist"
        builder.build_packages(self.source, self.root / "shared", dist / "plugins-v2")
        for folder in folders:
            with ZipFile(dist / "plugins-v2" / f"{folder.name}.zip") as archive:
                module = archive.read("plugin.wasm")
                for name in (b"memory", b"alloc", b"invoke"):
                    self.assertIn(name, module)
        # The packages must not depend on the location of the sources.
        moved = self.root / "moved"
        for name in ("src", "shared"):
            shutil.copytree(self.root / name, moved / name)
        builder.build_packages(moved / "src", moved / "shared", self.root / "rebuilt")
        for path in (dist / "plugins-v2").iterdir():
            self.assertEqual(path.read_bytes(), (self.root / "rebuilt" / path.name).read_bytes())
        index = catalog.build_index(dist)
        self.assertEqual([(p["id"], p["kind"]) for p in index["plugins"]], [
            ("example-exporter", "exporter"), ("example-supplier", "supplier-data-provider"),
        ])

    def test_rejects_an_incomplete_folder(self):
        for name in builder.PLUGIN_FILES:
            with self.subTest(missing=name):
                folder = self.example("example", "exporter", EXPORTER)
                (folder / name).unlink()
                with self.assertRaisesRegex(ValueError, f"example is incomplete. Missing: {name}"):
                    builder.discover(self.source)
                shutil.rmtree(folder)

    def test_rejects_a_mismatched_id(self):
        self.example("example", "exporter", EXPORTER, id="another")
        with self.assertRaisesRegex(ValueError, "example does not match its manifest ID 'another'"):
            builder.discover(self.source)

    def test_rejects_a_source_without_plugins(self):
        with self.assertRaisesRegex(ValueError, "No plugin folders"):
            builder.discover(self.source)

    def test_rejects_a_crate_without_a_module(self):
        folder = self.example("example", "exporter", EXPORTER)
        cargo_toml = folder / "Cargo.toml"
        cargo_toml.write_text(cargo_toml.read_text().replace('"cdylib"', '"rlib"'))
        with self.assertRaisesRegex(ValueError, "exactly one cdylib target, found 0"):
            builder.crate_name(folder)

    def test_repository_plugins_are_complete(self):
        builder.discover(ROOT / "src")


if __name__ == "__main__":
    unittest.main()
