"""AC3: the production guard stops both CLIs before any request is sent."""

from __future__ import annotations

import unittest

from helpers import StubCase


class ProductionGuardTest(StubCase):
    def test_seed_refuses_production_with_exit_3(self) -> None:
        code, output = self.run_script("seed.py", "--scenario", "baseline", env={"E2E_ENV": "prod"})
        self.assertEqual(code, 3, output)
        self.assertIn("refusing to run", output)
        self.assertEqual(self.requests(), [])

    def test_cleanup_refuses_production_with_exit_3(self) -> None:
        code, output = self.run_script(
            "cleanup.py", "--run-id", "batch-x", env={"E2E_ENV": "production"}
        )
        self.assertEqual(code, 3, output)
        self.assertIn("refusing to run", output)
        self.assertEqual(self.requests(), [])

    def test_live_and_prd_are_also_refused(self) -> None:
        for value in ("live", "prd", "PROD"):
            with self.subTest(value=value):
                code, output = self.run_script(
                    "seed.py", "--scenario", "baseline", env={"E2E_ENV": value}
                )
                self.assertEqual(code, 3, output)
        self.assertEqual(self.requests(), [])

    def test_unknown_environment_exits_2_but_can_be_overridden(self) -> None:
        code, output = self.run_script(
            "seed.py", "--scenario", "baseline", "--dry-run", env={"E2E_ENV": "qa"}
        )
        self.assertEqual(code, 2, output)
        self.assertIn("unknown E2E_ENV", output)
        self.assertEqual(self.requests(), [])

        code, output = self.run_script(
            "seed.py",
            "--scenario",
            "baseline",
            "--dry-run",
            "--allow-env",
            "qa",
            env={"E2E_ENV": "qa"},
        )
        self.assertEqual(code, 0, output)

    def test_missing_api_base_exits_2(self) -> None:
        code, output = self.run_script(
            "seed.py", "--scenario", "baseline", env={"E2E_API_BASE": ""}
        )
        self.assertEqual(code, 2, output)
        self.assertIn("API base URL", output)

    def test_unreachable_target_fails_without_leaking_the_token(self) -> None:
        code, output = self.run_script(
            "seed.py",
            "--scenario",
            "baseline",
            "--api-base",
            "http://127.0.0.1:1",
            "--retries",
            "0",
        )
        self.assertEqual(code, 1, output)
        self.assertNotIn(self.token, output)


if __name__ == "__main__":
    unittest.main()
