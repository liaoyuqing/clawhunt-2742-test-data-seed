"""AC4, offline and deterministic: cleaning batch A never touches batch B.

The test seeds two independent batches through the real CLI against the
in-process stub. Batch B is deliberately *different* from batch A (two extra
knowledge documents), so a cleanup that quietly deleted everything would be
caught by the cardinality assertions below. It then records the arithmetic the
review needs: objects deleted in A, objects kept in B, objects deleted by a
second (idempotent) cleanup of A.
"""

from __future__ import annotations

import hashlib
import unittest

from helpers import StubCase

from e2e.lib.plan import build_plan
from e2e.lib.scenario import load_scenario

BASELINE_TOTAL = build_plan(load_scenario("baseline")).record_count
EXTRA_DOCS = 2


class BatchIsolationTest(StubCase):
    def _seed(self, run_id: str) -> None:
        result = self.run_seed("--scenario", "baseline", "--run-id", run_id)
        self.assertEqual(result.code, 0, result.output)

    def _org_id(self, run_id: str) -> str:
        items = self.api(
            "/api/v1/iam/organizations",
            {"external_key_prefix": "e2e:%s:org" % run_id, "limit": 10},
        )["items"]
        self.assertEqual(len(items), 1, "batch %s must have exactly one org" % run_id)
        return items[0]["id"]

    def _add_extra_docs(self, run_id: str) -> None:
        org_id = self._org_id(run_id)
        for index in range(1, EXTRA_DOCS + 1):
            response = self.api(
                "/api/v1/knowledge/documents",
                method="POST",
                body={
                    "org_id": org_id,
                    "title": "批次隔离附加文档 %d" % index,
                    "doc_type": "guide",
                    "status": "draft",
                    "version": 1,
                    "summary": "仅存在于批次 B，用于证明清理 A 不触碰 B",
                    "external_key": "e2e:%s:extra/doc-%02d" % (run_id, index),
                    "run_id": run_id,
                },
            )
            self.assertEqual(response["external_key"], "e2e:%s:extra/doc-%02d" % (run_id, index))

    def _live_ids(self, run_id: str) -> set:
        ids = set()
        offset = 0
        while True:
            page = self.api(
                "/api/v1/_test/objects",
                {
                    "run_id": run_id,
                    "include_deleted": "0",
                    "limit": 200,
                    "offset": offset,
                },
            )
            items = page["items"]
            ids.update(item["id"] for item in items)
            offset += len(items)
            if not items or offset >= int(page["total"]):
                return ids

    def _delete_paths(self, since_index: int) -> list:
        entries = self.requests(limit=5000)
        return [
            entry["path"]
            for entry in entries[:since_index]
            if entry["method"] == "DELETE"
        ]

    def test_cleanup_a_leaves_b_untouched_and_is_repeatable(self) -> None:
        self._seed("iso-a")
        self._seed("iso-b")
        self._add_extra_docs("iso-b")

        keys_a = self.batch_keys("iso-a", include_deleted=False)
        keys_b = self.batch_keys("iso-b", include_deleted=False)
        self.assertEqual(len(keys_a), BASELINE_TOTAL)
        self.assertEqual(len(keys_b), BASELINE_TOTAL + EXTRA_DOCS)
        self.assertEqual(set(keys_a) & set(keys_b), set())
        ids_b = self._live_ids("iso-b")

        writes_before = self.request_counts()["writes"]
        requests_before = self.request_counts()["total"]
        first = self.run_cleanup("--run-id", "iso-a")
        self.assertEqual(first.code, 0, first.output)
        writes_first = self.request_counts()["writes"] - writes_before

        # A: 781 business deletes + exactly one hard purge; nothing else is written
        self.assertEqual(writes_first, BASELINE_TOTAL + 1)
        self.assertEqual(self.batch_total("iso-a", include_deleted=True), 0)
        self.assertEqual(self.batch_keys("iso-b", include_deleted=False), keys_b)
        self.assertEqual(self._live_ids("iso-b"), ids_b)
        self.assertEqual(self.batch_total("iso-b", include_deleted=False), BASELINE_TOTAL + EXTRA_DOCS)

        deleted = self._delete_paths(requests_before)
        self.assertEqual(len(deleted), BASELINE_TOTAL)
        for object_id in ids_b:
            self.assertFalse(
                any(object_id in path for path in deleted),
                "batch B object %s was deleted by the cleanup of batch A" % object_id,
            )

        writes_before_second = self.request_counts()["writes"]
        second = self.run_cleanup("--run-id", "iso-a")
        self.assertEqual(second.code, 0, second.output)
        self.assertIn("found=0", second.output)
        # only the hard purge is sent; the already empty batch needs no DELETE
        self.assertEqual(self.request_counts()["writes"] - writes_before_second, 1)
        self.assertEqual(self.batch_total("iso-b", include_deleted=False), BASELINE_TOTAL + EXTRA_DOCS)

        print(
            "batch isolation: a_deleted=%d b_kept=%d a_second_deleted=0"
            % (BASELINE_TOTAL, BASELINE_TOTAL + EXTRA_DOCS)
        )

    def test_idempotency_key_is_scoped_to_the_batch(self) -> None:
        self._seed("iso-a")
        self._seed("iso-b")

        def org_key(run_id: str) -> str:
            expected = "sha256:" + hashlib.sha256(
                ("baseline:%s:organization:e2e:%s:org" % (run_id, run_id)).encode("utf-8")
            ).hexdigest()
            return expected

        headers = {}
        for entry in self.requests(limit=5000):
            key = entry.get("idempotency_key")
            if entry["method"] == "POST" and key:
                headers.setdefault(entry["path"], set()).add(key)

        org_posts = headers["/api/v1/iam/organizations"]
        self.assertEqual(org_posts, {org_key("iso-a"), org_key("iso-b")})
        self.assertNotEqual(org_key("iso-a"), org_key("iso-b"))

        # every write carries a sha256 key, never the bare external_key
        keys = [entry.get("idempotency_key") for entry in self.requests(limit=5000)]
        writes = [
            entry for entry in self.requests(limit=5000) if entry["method"] in ("POST",)
        ]
        self.assertTrue(all(item.get("idempotency_key") for item in writes))
        self.assertTrue(all(str(key).startswith("sha256:") for key in keys if key))

    def test_retry_of_the_same_batch_is_skipped_not_created(self) -> None:
        self._seed("iso-retry")
        writes_before = self.request_counts()["writes"]
        result = self.run_seed("--scenario", "baseline", "--run-id", "iso-retry")
        self.assertEqual(result.code, 0, result.output)
        self.assertEqual((result.created(), result.skipped()), (0, BASELINE_TOTAL))
        # the two admin activations are the only writes of a retry
        self.assertEqual(self.request_counts()["writes"] - writes_before, 2)


if __name__ == "__main__":
    unittest.main()
