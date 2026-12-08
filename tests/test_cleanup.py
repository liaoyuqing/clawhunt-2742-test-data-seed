"""AC4: cleanup removes exactly one batch and leaves the others untouched."""

from __future__ import annotations

import unittest

from helpers import StubCase

from e2e.lib.plan import build_plan
from e2e.lib.scenario import load_scenario

BASELINE_TOTAL = 781


def run_id_for(name: str) -> str:
    return build_plan(load_scenario(name)).run_id


class CleanupTest(StubCase):
    def seed(self, *args) -> None:
        result = self.run_seed("--scenario", "baseline", *args)
        self.assertEqual(result.code, 0, result.output)

    def test_ac4_cleanup_one_batch_keeps_the_other(self) -> None:
        self.seed("--run-id", "batch-a")
        self.seed("--run-id", "batch-b")
        keys_b = self.batch_keys("batch-b")

        result = self.run_cleanup("--run-id", "batch-a")
        self.assertEqual(result.code, 0, result.output)
        self.assertIn("result: PASS", result.output)

        self.assertEqual(self.batch_total("batch-a"), 0)
        self.assertEqual(self.batch_total("batch-a", include_deleted=False), 0)
        self.assertEqual(self.batch_total("batch-b"), BASELINE_TOTAL)
        self.assertEqual(self.batch_keys("batch-b"), keys_b)

    def test_cleanup_uses_business_delete_then_purge(self) -> None:
        self.seed("--run-id", "batch-order")
        writes_before = self.request_counts()["writes"]
        result = self.run_cleanup("--run-id", "batch-order")
        self.assertEqual(result.code, 0, result.output)
        writes_after = self.request_counts()["writes"]

        # 781 business DELETEs followed by exactly one hard-purge POST
        self.assertEqual(writes_after - writes_before, BASELINE_TOTAL + 1)
        writes = [item for item in self.requests() if item["method"] != "GET"]
        self.assertEqual(writes[0]["method"], "POST")
        self.assertEqual(writes[0]["path"], "/api/v1/_test/cleanup")
        self.assertEqual({item["method"] for item in writes[1:]}, {"DELETE"})

    def test_second_cleanup_is_a_no_op(self) -> None:
        self.seed("--run-id", "batch-idem")
        self.assertEqual(self.run_cleanup("--run-id", "batch-idem").code, 0)
        again = self.run_cleanup("--run-id", "batch-idem")
        self.assertEqual(again.code, 0, again.output)
        self.assertIn("found=0", again.output)

    def test_unknown_batch_is_a_no_op(self) -> None:
        result = self.run_cleanup("--run-id", "never-seeded")
        self.assertEqual(result.code, 0, result.output)
        self.assertIn("found=0", result.output)

    def test_dry_run_deletes_nothing(self) -> None:
        self.seed("--run-id", "batch-dry")
        writes_before = self.request_counts()["writes"]
        result = self.run_cleanup("--run-id", "batch-dry", "--dry-run")
        self.assertEqual(result.code, 0, result.output)
        self.assertIn("dry-run", result.output)
        self.assertEqual(self.batch_total("batch-dry"), BASELINE_TOTAL)
        self.assertEqual(self.request_counts()["writes"], writes_before)

    def test_scenario_flag_derives_the_run_id(self) -> None:
        self.seed()
        derived = run_id_for("baseline")
        self.assertEqual(self.batch_total(derived), BASELINE_TOTAL)
        result = self.run_cleanup("--scenario", "baseline")
        self.assertEqual(result.code, 0, result.output)
        self.assertEqual(self.batch_total(derived), 0)

    def test_cross_batch_reference_blocks_the_parent_batch(self) -> None:
        """loop1 references the baseline org: deleting baseline first must fail."""
        self.seed()
        loop1 = self.run_seed("--scenario", "loop1")
        self.assertEqual(loop1.code, 0, loop1.output)

        blocked = self.run_cleanup("--scenario", "baseline")
        self.assertEqual(blocked.code, 1, blocked.output)
        self.assertIn("blocked", blocked.output)
        self.assertGreater(self.batch_total(run_id_for("baseline"), include_deleted=False), 0)

        self.assertEqual(self.run_cleanup("--scenario", "loop1").code, 0)
        self.assertEqual(self.run_cleanup("--scenario", "baseline").code, 0)
        self.assertEqual(self.batch_total(run_id_for("baseline")), 0)

    def test_report_and_json_modes(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        self.seed("--run-id", "batch-report")
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "cleanup.json"
            result = self.run_cleanup(
                "--run-id", "batch-report", "--json", "--report", str(report)
            )
            self.assertEqual(result.code, 0, result.output)
            payload = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(payload["run_id"], "batch-report")
            self.assertEqual(payload["totals"]["soft_deleted"], BASELINE_TOTAL)
            self.assertEqual(payload["totals"]["remaining"], 0)
            self.assertTrue(payload["ok"])


if __name__ == "__main__":
    unittest.main()
