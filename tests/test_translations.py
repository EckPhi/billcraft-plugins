"""Every text that BillCraft shows from a plugin has a translation, and none is left over."""
import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
MANIFESTS = sorted([*ROOT.glob("src/*/manifest.json"), *ROOT.glob("plugins/*.json")])
# The first BillCraft that accepts translations from an ERP adapter.
ADAPTERS_FROM = (2, 17, 0)
# These are the same in each language.
SAME = {"EU", "Kundenkennwort", "PUK"}


def shown(manifest):
    """The texts of a manifest that appear in BillCraft. Names stay as they are."""
    yield manifest.get("description")
    yield manifest.get("about")
    yield manifest.get("terms", {}).get("notice")
    for limit in manifest.get("limits", []):
        yield limit["message"]
    for field in [*manifest.get("fields", []), *manifest.get("settings", [])]:
        yield field["label"]
        yield field.get("hint")
        yield from (label for _, label in field.get("options", []))
    for setting in manifest.get("configSchema", {}).values():
        yield setting.get("title")
        yield setting.get("description")
        yield from (option["label"] for option in setting.get("options", []))


# Words that shared/tags.rs puts into its note.
WORDS = {"{tags} {}": ["tag {}", "tags {}", "tags {}, and {} more"]}


def messages(path):
    """Patterns for the whole texts in the Rust code of a plugin and of what it shares, without the tests."""
    if path.name != "manifest.json":
        return []
    files = [*path.parent.glob("src/**/*.rs"), *ROOT.glob("shared/**/*.rs")]
    texts = []
    for file in files:
        code = re.sub(r"\\\n\s*", "", file.read_text().split("#[cfg(test)]")[0])
        for text in re.findall(r'"((?:[^"\\]|\\.)*)"', code):
            variants = [text]
            for words, forms in WORDS.items():
                if words in text:
                    variants = [text.replace(words, form) for form in forms]
            texts.extend(variants)
    return [r"\{\d+\}".join(map(re.escape, re.split(r"\{[^{}]*\}", text))) for text in texts]


def markers(text):
    return sorted(re.sub("[+#]", "", marker) for marker in re.findall(r"\{[+#]?\d+\}", text))


class Translations(unittest.TestCase):
    def test_every_text_has_a_translation(self):
        for path in MANIFESTS:
            manifest = json.loads(path.read_text())
            minimum = tuple(map(int, manifest["minBillCraftVersion"].split(".")))
            if manifest.get("kind") == "financial-integration" and minimum < ADAPTERS_FROM:
                self.assertNotIn("translations", manifest, path)
                continue
            texts = {text for text in shown(manifest) if text}
            self.assertTrue(manifest.get("translations"), path)
            for language, translations in manifest["translations"].items():
                with self.subTest(plugin=manifest["id"], language=language):
                    self.assertEqual(texts - translations.keys() - SAME, set())
                    code = messages(path)
                    for key, text in translations.items():
                        self.assertTrue(text.strip(), key)
                        self.assertEqual(markers(text), markers(key), key)
                        if key not in texts:
                            self.assertTrue(any(re.fullmatch(like, key) for like in code), f"no text in the plugin for {key!r}")


if __name__ == "__main__":
    unittest.main()
