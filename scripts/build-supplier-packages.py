"""Build the checked-in supplier manifests with Rust 1.93.0 and its Wasm target."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TARGET = "wasm32-unknown-unknown"
PROVIDERS = {"gisa-v1": "local_gisa_v1", "firmenbuch-hvd": "firmenbuch_hvd"}


def check_version(destination, manifest):
    if not destination.exists():
        return
    previous = json.loads(destination.read_text())
    if previous["version"] == manifest["version"] and previous != manifest:
        raise ValueError(f"{destination.name} changed. Bump version in its source manifest before rebuilding.")


def main():
    packages = []
    with tempfile.TemporaryDirectory(prefix="billcraft-supplier-build-") as target:
        for name, crate in PROVIDERS.items():
            source = ROOT / "providers" / name
            manifest = json.loads((source / "manifest.json").read_text())
            capabilities = json.loads((source / "capabilities.json").read_text())
            if manifest["capabilities"] != capabilities:
                raise ValueError(f"{name} capabilities differ from the manifest")
            subprocess.run(
                [os.environ.get("CARGO", "cargo"), "build", "--locked", "--release",
                 "--target", TARGET, "--manifest-path", str(source / "Cargo.toml")],
                env={**os.environ, "CARGO_TARGET_DIR": target},
                check=True,
            )
            artifact = (Path(target) / TARGET / "release" / f"{crate}.wasm").read_bytes()
            if len(artifact) > 1024 * 1024:
                raise ValueError(f"{name} exceeds the BillCraft Wasm package limit")
            manifest["wasm"] = {
                "sha256": hashlib.sha256(artifact).hexdigest(),
                "base64": base64.b64encode(artifact).decode("ascii"),
            }
            destination = ROOT / "plugins-v2" / f"{name}.json"
            check_version(destination, manifest)
            packages.append((destination, manifest))
    for destination, manifest in packages:
        destination.write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    main()
