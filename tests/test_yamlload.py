"""Tests for the zero-dependency scenario YAML subset parser."""

from __future__ import annotations

import unittest

from e2e.lib.yamlload import YamlError, load


class YamlLoadTest(unittest.TestCase):
    def test_block_mapping_with_nesting(self) -> None:
        document = load(
            "\n".join(
                [
                    "# leading comment",
                    "scenario: baseline",
                    "title: 基线主数据",
                    "pools:",
                    "  tiers: [basic, silver, gold]",
                    "  empty_looking: []",
                    "collections:",
                    "  - id: org",
                    "    count: 1",
                    "  - id: site",
                    "    count: 2",
                ]
            )
        )
        self.assertEqual(document["scenario"], "baseline")
        self.assertEqual(document["title"], "基线主数据")
        self.assertEqual(document["pools"]["tiers"], ["basic", "silver", "gold"])
        self.assertEqual(document["pools"]["empty_looking"], [])
        self.assertEqual(
            document["collections"],
            [{"id": "org", "count": 1}, {"id": "site", "count": 2}],
        )

    def test_scalars(self) -> None:
        document = load(
            "\n".join(
                [
                    "int_value: 42",
                    "negative: -7",
                    "float_value: 1.25",
                    "truthy: true",
                    "falsy: false",
                    "nothing: null",
                    "tilde: ~",
                    "quoted: '13800000000'",
                    'double: "含中文的值"',
                    "trailing_comment: value  # not part of it",
                ]
            )
        )
        self.assertEqual(document["int_value"], 42)
        self.assertEqual(document["negative"], -7)
        self.assertAlmostEqual(document["float_value"], 1.25)
        self.assertIs(document["truthy"], True)
        self.assertIs(document["falsy"], False)
        self.assertIsNone(document["nothing"])
        self.assertIsNone(document["tilde"])
        self.assertEqual(document["quoted"], "13800000000")
        self.assertEqual(document["double"], "含中文的值")
        self.assertEqual(document["trailing_comment"], "value")

    def test_quoted_hash_is_not_a_comment(self) -> None:
        document = load('code: "A#B"  # real comment')
        self.assertEqual(document["code"], "A#B")

    def test_nested_list_of_mappings(self) -> None:
        document = load(
            "\n".join(
                [
                    "steps:",
                    "  - step: 1",
                    "    action: 受理",
                    "  - step: 2",
                    "    action: 复核",
                ]
            )
        )
        self.assertEqual(
            document["steps"],
            [{"step": 1, "action": "受理"}, {"step": 2, "action": "复核"}],
        )

    def test_empty_document(self) -> None:
        self.assertIsNone(load("\n# only a comment\n"))

    def test_unsupported_syntax_is_loud(self) -> None:
        for text in (
            "block: |\n  literal\n",
            "folded: >\n  text\n",
            "anchor: &base value\n",
            "alias: *base\n",
            "tagged: !ref value\n",
            "flow_map: {a: 1}\n",
        ):
            with self.subTest(text=text):
                with self.assertRaises(YamlError):
                    load(text)

    def test_tab_indentation_is_rejected(self) -> None:
        with self.assertRaises(YamlError):
            load("a:\n\tb: 1\n")

    def test_bad_indentation_is_rejected(self) -> None:
        with self.assertRaises(YamlError):
            load("a:\n    b: 1\n  c: 2\n")


if __name__ == "__main__":
    unittest.main()
