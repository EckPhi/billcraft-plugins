import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PUBLISHER = """
import argparse
import json
import os
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--dist", type=Path)
parser.add_argument("--previous", type=Path)
parser.add_argument("--index", type=Path)
parser.add_argument("--prepare", action="store_true")
args = parser.parse_args()
bundle = args.index.with_suffix(".json.sigstore.json")
if args.prepare:
    bundle.write_text("test signature")
else:
    assert bundle.read_text() == "test signature"
    version = json.loads(args.index.read_text())["plugins"][0]["releases"][0]["version"]
    with Path(os.environ["PUBLIC_ATTEMPTS"]).open("a") as log:
        log.write(version + "\\n")
    if os.environ.get("INTERRUPT_PUBLICATION"):
        raise SystemExit("test interruption after asset publication")
"""


def run(cwd, *args, env=None, check=True):
    result = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True)
    if check and result.returncode:
        raise AssertionError(f"{args} failed:\n{result.stdout}{result.stderr}")
    return result


def plugin(directory, version, floor="2.8.0"):
    (directory / "plugins").mkdir(parents=True, exist_ok=True)
    (directory / "plugins-v2").mkdir(exist_ok=True)
    (directory / "plugins-v2/.keep").touch()
    (directory / "plugins/vendor.json").write_text(json.dumps({
        "id": "vendor", "name": "Vendor", "version": version, "minBillCraftVersion": floor,
    }))


class PublicationRecoveryTests(unittest.TestCase):
    def test_next_run_completes_the_interrupted_candidate_before_a_new_release(self):
        with tempfile.TemporaryDirectory() as directory:
            self.exercise_recovery(Path(directory))

    def exercise_recovery(self, root):
        remote = root / "remote.git"
        repo = root / "repo"
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Catalog test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Catalog test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "PUBLIC_ATTEMPTS": str(root / "public-attempts"),
            "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
        }
        run(root, "git", "init", "--bare", str(remote))
        run(root, "git", "init", str(repo))
        run(repo, "git", "remote", "add", "origin", str(remote))
        scripts = repo / "scripts"
        scripts.mkdir()
        for name in ("build-catalog-index.py", "read-catalog-history.sh", "publish-catalog.sh"):
            shutil.copyfile(ROOT / "scripts" / name, scripts / name)
        (scripts / "publish-catalog-releases.py").write_text(PUBLISHER)
        (repo / "catalog-compatibility.json").write_text('{"vendor":"2.8.0"}')
        (repo / "catalog-removed.json").write_text("[]")
        (root / "bin").mkdir()
        cosign = root / "bin/cosign"
        cosign.write_text("#!/bin/sh\nexit 0\n")
        cosign.chmod(0o755)
        run(repo, "git", "add", "scripts", "catalog-compatibility.json", "catalog-removed.json")
        run(repo, "git", "commit", "-m", "Publisher source", env=env)
        env["GITHUB_SHA"] = run(repo, "git", "rev-parse", "HEAD").stdout.strip()

        baseline = root / "baseline"
        plugin(baseline, "1.0.0")
        empty = root / "empty"
        empty.mkdir()
        run(repo, "python3", "scripts/build-catalog-index.py", "--dist", str(baseline),
            "--previous", str(empty), "--output", str(baseline / "catalog.json"))
        (baseline / "catalog.json.sigstore.json").write_text("test signature")
        run(baseline, "git", "init")
        run(baseline, "git", "add", ".")
        run(baseline, "git", "commit", "-m", "Published baseline", env=env)
        run(baseline, "git", "push", str(remote), "HEAD:refs/heads/catalog")

        def versions(ref):
            raw = run(root, "git", f"--git-dir={remote}", "show", f"{ref}:catalog.json").stdout
            return [r["version"] for r in json.loads(raw)["plugins"][0]["releases"]]

        output = root / "dist"
        plugin(output, "1.1.0")
        failed = run(repo, "bash", "scripts/publish-catalog.sh", str(output),
                     env={**env, "INTERRUPT_PUBLICATION": "1"}, check=False)
        self.assertIn("test interruption after asset publication", failed.stderr)
        self.assertEqual(versions("catalog"), ["1.0.0"])
        self.assertEqual(versions("catalog-pending"), ["1.1.0", "1.0.0"])

        plugin(output, "2.0.0", floor="2.9.0")
        run(repo, "bash", "scripts/publish-catalog.sh", str(output), env=env)
        self.assertEqual(versions("catalog"), ["2.0.0", "1.1.0", "1.0.0"])
        self.assertEqual(versions("catalog-pending"), versions("catalog"))
        self.assertEqual((root / "public-attempts").read_text().splitlines(),
                         ["1.1.0", "1.1.0", "2.0.0"])

        run(repo, "bash", "scripts/publish-catalog.sh", str(output), env=env)
        self.assertEqual((root / "public-attempts").read_text().splitlines(),
                         ["1.1.0", "1.1.0", "2.0.0"])
