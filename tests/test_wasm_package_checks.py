import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from urllib.request import Request, urlopen
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


versions = load("select-billcraft-versions")
checks = load("test-wasm-packages")
releases = load("check-billcraft-releases")


def write_packages(folder, minimums):
    for name, minimum in minimums.items():
        with ZipFile(folder / f"{name}.zip", "w") as archive:
            archive.writestr("manifest.json", json.dumps({"id": name, "minBillCraftVersion": minimum}))


class VersionTests(unittest.TestCase):
    MAIN = {"name": "main", "ref": "abc", "release_tag": "", "minimum": ""}

    def test_minimum_versions_are_unique_and_in_order(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            with self.assertRaisesRegex(ValueError, "No packages"):
                versions.minimum_versions(folder)
            write_packages(folder, {"a": "2.10.0", "b": "2.8.0", "c": "2.8.0"})
            self.assertEqual(versions.minimum_versions(folder), ["2.8.0", "2.10.0"])

    def test_tagged_versions_are_built_as_releases(self):
        tagged = {"name": "2.8.0", "ref": "refs/tags/v2.8.0", "release_tag": "v2.8.0", "minimum": "2.8.0"}
        for main_version in ["2.8.0", "2.9.0"]:
            self.assertEqual(versions.select(["2.8.0"], {"v2.8.0"}, "abc", main_version), [tagged, self.MAIN])

    def test_main_replaces_an_untagged_minimum_only_while_it_has_that_version(self):
        self.assertEqual(versions.select(["2.8.0"], {"v2.7.1"}, "abc", "2.8.0"), [self.MAIN])
        with self.assertRaisesRegex(ValueError, "no tag v2.8.0"):
            versions.select(["2.8.0"], {"v2.7.1"}, "abc", "2.9.0")

    def test_main_is_built_as_the_newest_stable_release_that_is_newer_than_its_own_version(self):
        def main_tag(tags, main_version):
            return versions.select(["2.8.1"], {"v2.8.1", *tags}, "abc", main_version)[-1]["release_tag"]

        self.assertEqual(main_tag([], "2.8.0"), "v2.8.1")
        self.assertEqual(main_tag(["v2.9.0", "v2.10.0", "v2.11.0-rc.1", "nightly"], "2.8.0"), "v2.10.0")
        for main_version in ["2.8.1", "2.9.0"]:
            self.assertEqual(main_tag([], main_version), "")
        with self.assertRaisesRegex(ValueError, "no tag v2.8.2"):
            versions.select(["2.8.2"], {"v2.8.1"}, "abc", "2.8.0")


class ReleaseTests(unittest.TestCase):
    PUBLISHED = {"tag_name": "v2.9.0", "draft": False, "prerelease": False}

    def test_only_public_stable_releases_count(self):
        others = [{"tag_name": "v2.10.0", "draft": True, "prerelease": False},
                  {"tag_name": "v2.11.0", "draft": False, "prerelease": True}]
        self.assertEqual(
            releases.unreleased(["2.9.0", "2.10.0", "2.11.0", "2.12.0"], [self.PUBLISHED, *others]),
            ["2.10.0", "2.11.0", "2.12.0"])
        self.assertEqual(releases.unreleased(["2.9.0"], [self.PUBLISHED]), [])


class ScenarioTests(unittest.TestCase):
    def test_every_plugin_has_a_scenario(self):
        plugins = [path.parent.name for path in (ROOT / "src").glob("*/manifest.json")]
        self.assertTrue(plugins)
        self.assertEqual(checks.missing_scenarios(plugins), [])
        self.assertEqual(checks.missing_scenarios([*plugins, "new-plugin"]), ["new-plugin"])

    def test_a_minimum_selects_the_packages_that_declare_it(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            write_packages(folder, {"a": "2.8.0", "b": "2.9.0"})
            self.assertEqual([path.stem for path in checks.read_packages(folder)], ["a", "b"])
            self.assertEqual([path.stem for path in checks.read_packages(folder, "2.8.0")], ["a"])
            with self.assertRaisesRegex(ValueError, "No packages"):
                checks.read_packages(folder, "3.0.0")

    def test_terms_review_version_boundary(self):
        for version in ["2.8.0", "2.9.9", "2.10.0-rc.1"]:
            self.assertFalse(checks.requires_terms_review(version), version)
        for version in ["2.10.0", "2.10.0+build", "2.10.1", "3.0.0"]:
            self.assertTrue(checks.requires_terms_review(version), version)

    def test_install_checks_for_terms_review_on_supported_hosts(self):
        manifest = {"terms": {"notice": "Needs an account."}, "hostCapability": {"kind": "local"}}
        review = {"terms": manifest["terms"], "host_capability": manifest["hostCapability"], "package_revision": "r1"}
        asked = (409, {"error": "Confirm the terms", "terms_review": review})
        first = {"source": "s", "file": "a.zip"}
        confirmed = {**first, "accept_terms": True, "package_revision": "r1"}

        def install(*replies, version="2.10.0", package=manifest):
            replies, requests = list(replies), []

            class Client:
                def request(self, method, path, body):
                    requests.append(dict(body))
                    return replies.pop(0)

            try:
                return checks.install(Client(), "s", "a.zip", package, checks.requires_terms_review(version)), requests
            except checks.CheckFailed as error:
                return str(error), requests

        installed = (200, {"id": "a"})
        self.assertEqual(install(installed, version="2.9.0"), ({"id": "a"}, [first]))
        self.assertEqual(install(installed, package={}), ({"id": "a"}, [first]))
        self.assertEqual(install(asked, installed), ({"id": "a"}, [first, confirmed]))
        other = (409, {"terms_review": {**review, "terms": {"notice": "Other"}}})
        for replies, error, requests in [
            ([installed], "without requesting confirmation", [first]),
            ([(409, {"error": "busy"})], "status 409", [first]),
            ([other], "reviewed terms", [first]),
            ([asked, (400, {"error": "changed"})], "status 400", [first, confirmed]),
        ]:
            message, sent = install(*replies)
            self.assertIn(error, message)
            self.assertEqual(sent, requests)

    def test_requests_must_match(self):
        service = checks.Service()
        self.addCleanup(service.close)
        expected = {"request": "POST /a", "headers": {"X-Api-Key": "k"}, "json": {"b": 1}}

        def send(key="k", body=b'{"b": 1}'):
            service.prepare((200, "ok"))
            headers = {"Content-Type": "application/json", "X-Api-Key": key}
            with urlopen(Request(f"{service.origin}/a", data=body, headers=headers), timeout=5) as response:
                self.assertEqual(response.read(), b"ok")

        send()
        service.take("test", expected)
        for changed in [{"key": "other"}, {"body": b'{"b": 2}'}]:
            send(**changed)
            with self.assertRaises(checks.CheckFailed):
                service.take("test", expected)
        send()
        for requests in [(), (expected, expected)]:
            with self.assertRaises(checks.CheckFailed):
                service.take("test", *requests)


if __name__ == "__main__":
    unittest.main()
