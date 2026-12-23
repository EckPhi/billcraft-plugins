#!/usr/bin/env python3
"""Publish new versioned packages before installing the new catalog pointer."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.error import URLError
from urllib.request import urlopen

REPO = "EckPhi/billcraft-plugins"
ISSUER = "https://token.actions.githubusercontent.com"
SIGNER = f"https://github.com/{REPO}/.github/workflows/wasm-catalog.yml@refs/heads/main"


def command(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def verify(path, bundle):
    command(
        "cosign", "verify-blob", "--bundle", str(bundle), "--certificate-identity", SIGNER,
        "--certificate-oidc-issuer", ISSUER, "--certificate-github-workflow-repository", REPO,
        str(path),
    )


def sign(path, bundle):
    command("cosign", "sign-blob", "--yes", "--bundle", str(bundle), str(path))
    verify(path, bundle)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def release_info(tag):
    result = subprocess.run(
        ["gh", "release", "view", tag, "--repo", REPO, "--json", "isDraft,assets"],
        text=True, capture_output=True,
    )
    if result.returncode:
        # gh's release view maps HTTP 404 to this error. Other errors abort publication.
        if result.stderr.strip().lower() == "release not found":
            return None
        result.check_returncode()
    return json.loads(result.stdout)


def get_public(url, path, limit):
    for attempt in range(5):
        try:
            with urlopen(url, timeout=20) as response:
                data = response.read(limit + 1)
            if len(data) > limit:
                raise ValueError(f"Asset exceeds size limit: {url}")
            path.write_bytes(data)
            return
        except (URLError, TimeoutError):
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)


def download_asset(tag, path):
    command("gh", "release", "download", tag, "--repo", REPO, "--pattern", path.name,
            "--dir", str(path.parent))


def publish_asset(source, release, tag, scratch):
    name = source.name
    bundle_name = f"{name}.sigstore.json"
    artifact = scratch / name
    bundle = scratch / bundle_name
    existing = release_info(tag)
    if existing is None:
        command("gh", "release", "create", tag, "--repo", REPO, "--target", os.environ["GITHUB_SHA"],
                "--draft", "--latest=false", "--title", tag, "--notes", "BillCraft plugin package")
        existing = release_info(tag)
        if existing is None:
            raise ValueError(f"Could not read the draft release {tag}")
    assets = {asset["name"]: asset["state"] for asset in existing["assets"]}
    for path in (artifact, bundle):
        if assets.get(path.name) == "starter" and existing["isDraft"]:
            command("gh", "release", "delete-asset", tag, path.name, "--yes", "--repo", REPO)
            del assets[path.name]
    if not existing["isDraft"] and not all(assets.get(path) == "uploaded" for path in (name, bundle_name)):
        raise ValueError(f"Published release {tag} is missing required assets")
    for path in (artifact, bundle):
        if path.name in assets:
            if assets[path.name] != "uploaded":
                raise ValueError(f"Unexpected upload state for {path.name} in {tag}")
            download_asset(tag, path)
    if artifact.is_file() and digest(artifact) != release["sha256"]:
        raise ValueError(f"Existing release {tag} differs from the indexed digest")
    if bundle.is_file():
        verify(source, bundle)
    else:
        sign(source, bundle)
    for path in (source, bundle):
        if path.name not in assets:
            command("gh", "release", "upload", tag, str(path), "--repo", REPO)
    if existing["isDraft"]:
        draft = scratch / "draft"
        draft.mkdir()
        download_asset(tag, draft / name)
        download_asset(tag, draft / bundle_name)
        if digest(draft / name) != release["sha256"]:
            raise ValueError(f"Draft release {tag} differs from the indexed digest")
        verify(draft / name, draft / bundle_name)
        command("gh", "release", "edit", tag, "--draft=false", "--latest=false", "--repo", REPO)

    get_public(release["downloadUrl"], artifact, 2 * 1024 * 1024)
    if digest(artifact) != release["sha256"]:
        raise ValueError(f"Public release {tag} differs from the indexed digest")
    get_public(f'{release["downloadUrl"]}.sigstore.json', bundle, 256 * 1024)
    verify(artifact, bundle)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--index", type=Path, required=True)
    parser.add_argument("--prepare", action="store_true", help="sign the index before staging the candidate")
    args = parser.parse_args()

    previous = args.previous / "catalog.json"
    old = set()
    if previous.is_file():
        verify(previous, previous.with_suffix(".json.sigstore.json"))
        for plugin in json.loads(previous.read_bytes())["plugins"]:
            old.update(release["downloadUrl"] for release in plugin["releases"])
    bundle = args.index.with_suffix(".json.sigstore.json")
    if args.prepare:
        if previous.is_file() and previous.read_bytes() == args.index.read_bytes():
            bundle.write_bytes(previous.with_suffix(".json.sigstore.json").read_bytes())
        else:
            sign(args.index, bundle)
        return
    verify(args.index, bundle)
    for plugin in json.loads(args.index.read_bytes())["plugins"]:
        directory, suffix = ("plugins", ".json") if plugin["kind"] == "invoice-collector" else ("plugins-v2", ".zip")
        name = f'{plugin["id"]}{suffix}'
        for release in plugin["releases"]:
            if release["downloadUrl"] in old:
                continue
            candidates = [root / directory / name for root in (args.dist, args.previous)]
            source = next((path for path in candidates if path.is_file() and digest(path) == release["sha256"]), None)
            if source is None:
                raise ValueError(f"Missing package for {plugin['id']} {release['version']}")
            tag = f'{plugin["id"]}-v{release["version"]}'
            with tempfile.TemporaryDirectory() as scratch:
                publish_asset(source, release, tag, Path(scratch))


if __name__ == "__main__":
    main()
