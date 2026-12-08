"""AC1 and AC2: baseline cardinalities and idempotency of a second seed run."""

from __future__ import annotations

import unittest

from helpers import StubCase

from e2e.lib.plan import build_plan
from e2e.lib.scenario import load_scenario

BASELINE_EXPECTED = {
    "organization": 1,
    "site": 1,
    "floor": 3,
    "private_office": 40,
    "open_zone": 6,
    "workstation": 300,
    "member_company": 100,
    "member_contact": 300,
    "staff_user": 14,
    "role_assignment": 14,
    "price_rule_set": 1,
    "tag_dictionary": 1,
}
BASELINE_TOTAL = 781


def baseline_plan():
    return build_plan(load_scenario("baseline"))


class BaselineSeedTest(StubCase):
    def test_ac1_baseline_reaches_required_counts(self) -> None:
        result = self.run_seed("--scenario", "baseline")
        self.assertEqual(result.code, 0, result.output)
        self.assertIn("result: PASS", result.output)

        run_id = baseline_plan().run_id
        counts = self.batch_counts(run_id)
        for kind, expected in BASELINE_EXPECTED.items():
            self.assertEqual(counts.get(kind), expected, kind)
        self.assertEqual(sum(counts.values()), BASELINE_TOTAL)

        # the verifier compared the same numbers through the business list APIs
        self.assertNotIn("FAIL", result.output)
        self.assertIn("verify (business list APIs", result.output)

    def test_baseline_activates_price_and_tags(self) -> None:
        result = self.run_seed("--scenario", "baseline")
        self.assertEqual(result.code, 0, result.output)
        for action in ("activate_price_rules", "activate_tag_dictionary"):
            self.assertIn(action, result.output)
        self.assertIn("admin", result.output)

        rules = self.api("/api/v1/pricing/rule-sets", {"external_key_prefix": "e2e:baseline:price/"})["items"]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["status"], "active")

        tags = self.api("/api/v1/tags/dictionaries", {"external_key_prefix": "e2e:baseline:tags/"})["items"]
        self.assertEqual(len(tags), 1)
        self.assertEqual(tags[0]["status"], "active")

    def test_ac2_second_run_creates_nothing(self) -> None:
        first = self.run_seed("--scenario", "baseline")
        self.assertEqual(first.code, 0, first.output)
        self.assertEqual(first.failed(), 0)

        second = self.run_seed("--scenario", "baseline")
        self.assertEqual(second.code, 0, second.output)
        self.assertEqual(second.created(), 0)
        self.assertEqual(second.skipped(), BASELINE_TOTAL)
        self.assertEqual(second.failed(), 0)

        run_id = baseline_plan().run_id
        self.assertEqual(self.batch_total(run_id), BASELINE_TOTAL)
        self.assertEqual(sum(self.batch_counts(run_id).values()), BASELINE_TOTAL)

    def test_second_run_sends_no_create_requests(self) -> None:
        self.assertEqual(self.run_seed("--scenario", "baseline").code, 0)
        writes_before = self.request_counts()["writes"]

        self.assertEqual(self.run_seed("--scenario", "baseline").code, 0)
        writes_after = self.request_counts()["writes"]

        # only the two activation calls are writes on the second run
        self.assertEqual(writes_after - writes_before, 2)

    def test_explicit_run_id_seeds_an_independent_batch(self) -> None:
        first = self.run_seed("--scenario", "baseline", "--run-id", "batch-a")
        second = self.run_seed("--scenario", "baseline", "--run-id", "batch-b")
        self.assertEqual((first.code, second.code), (0, 0))
        self.assertEqual(self.batch_total("batch-a"), BASELINE_TOTAL)
        self.assertEqual(self.batch_total("batch-b"), BASELINE_TOTAL)

        keys_a = self.batch_keys("batch-a")
        keys_b = self.batch_keys("batch-b")
        self.assertEqual(len(keys_a), BASELINE_TOTAL)
        self.assertTrue(all(key.startswith("e2e:batch-a:") for key in keys_a))
        self.assertTrue(all(key.startswith("e2e:batch-b:") for key in keys_b))

        again = self.run_seed("--scenario", "baseline", "--run-id", "batch-a")
        self.assertEqual(again.code, 0, again.output)
        self.assertEqual(again.created(), 0)
        self.assertEqual(again.skipped(), BASELINE_TOTAL)
        self.assertEqual(self.batch_total("batch-a"), BASELINE_TOTAL)

    def test_dry_run_writes_nothing(self) -> None:
        result = self.run_seed("--scenario", "baseline", "--dry-run")
        self.assertEqual(result.code, 0, result.output)
        self.assertIn("dry-run", result.output)
        self.assertEqual(self.batch_total(baseline_plan().run_id), 0)
        self.assertEqual(
            [item for item in self.requests() if item["method"] in ("POST", "DELETE")], []
        )

    def test_json_report_is_written(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "nested" / "seed.json"
            result = self.run_seed("--scenario", "baseline", "--report", str(report))
            self.assertEqual(result.code, 0, result.output)
            payload = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(payload["scenario"], "baseline")
            self.assertEqual(payload["totals"]["created"], BASELINE_TOTAL)
            self.assertEqual(payload["objects"]["workstation"]["created"], 300)
            self.assertTrue(payload["ok"])

    def test_strict_business_refuses_the_management_fallback(self) -> None:
        result = self.run_seed("--scenario", "baseline", "--strict-business")
        self.assertEqual(result.code, 2, result.output)
        self.assertIn("--strict-business", result.output)
        self.assertEqual(self.requests(), [])

    def test_missing_prerequisite_exits_4(self) -> None:
        result = self.run_seed("--scenario", "loop1")
        self.assertEqual(result.code, 4, result.output)
        self.assertIn("prerequisite", result.output.lower())
        self.assertEqual(self.batch_total(build_plan(load_scenario("loop1")).run_id), 0)


if __name__ == "__main__":
    unittest.main()
