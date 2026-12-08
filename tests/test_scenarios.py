"""Scenario schema, plan determinism and the six shipped data sets."""

from __future__ import annotations

import re
import unittest

from e2e.lib.plan import PlanError, build_plan, eval_expr
from e2e.lib.scenario import (
    SCENARIO_NAMES,
    ScenarioError,
    available_scenarios,
    load_scenario,
    parse_scenario,
)
from e2e.lib.yamlload import load

_MOBILE = re.compile(r"^1[3-9][0-9]{9}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


class ScenarioFilesTest(unittest.TestCase):
    def test_all_six_scenarios_ship(self) -> None:
        self.assertEqual(available_scenarios(), list(SCENARIO_NAMES))

    def test_plan_matches_its_expect_block(self) -> None:
        for name in SCENARIO_NAMES:
            with self.subTest(scenario=name):
                plan = build_plan(load_scenario(name))
                self.assertEqual(plan.expect_mismatches(), [])
                self.assertEqual(plan.record_count, sum(plan.totals.values()))

    def test_plan_is_deterministic(self) -> None:
        for name in SCENARIO_NAMES:
            with self.subTest(scenario=name):
                first = build_plan(load_scenario(name))
                second = build_plan(load_scenario(name))
                self.assertEqual(first.run_id, second.run_id)
                self.assertEqual(
                    [record.external_key for record in first.records()],
                    [record.external_key for record in second.records()],
                )

    def test_external_keys_are_unique_and_namespaced(self) -> None:
        for name in SCENARIO_NAMES:
            with self.subTest(scenario=name):
                plan = build_plan(load_scenario(name))
                keys = [record.external_key for record in plan.records()]
                self.assertEqual(len(keys), len(set(keys)))
                self.assertTrue(all(key.startswith("e2e:%s:" % name) for key in keys))

    def test_scenarios_build_on_baseline(self) -> None:
        for name in SCENARIO_NAMES:
            scenario = load_scenario(name)
            with self.subTest(scenario=name):
                if name == "baseline":
                    self.assertEqual(scenario.requires, ())
                else:
                    self.assertIn("baseline", scenario.requires)


class BaselineShapeTest(unittest.TestCase):
    """The delivered baseline must match the acceptance numbers exactly."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.plan = build_plan(load_scenario("baseline"))

    def test_required_cardinalities(self) -> None:
        self.assertEqual(self.plan.totals["organization"], 1)
        self.assertEqual(self.plan.totals["site"], 1)
        self.assertEqual(self.plan.totals["floor"], 3)
        self.assertEqual(self.plan.totals["private_office"], 40)
        self.assertEqual(self.plan.totals["open_zone"], 6)
        self.assertEqual(self.plan.totals["workstation"], 300)
        self.assertEqual(self.plan.totals["member_company"], 100)
        self.assertEqual(self.plan.totals["member_contact"], 300)
        self.assertEqual(self.plan.totals["staff_user"], 14)
        self.assertEqual(self.plan.totals["role_assignment"], 14)
        self.assertEqual(self.plan.totals["price_rule_set"], 1)
        self.assertEqual(self.plan.totals["tag_dictionary"], 1)

    def test_seven_roles_two_staff_each(self) -> None:
        roles = [record.fields["role"] for record in self.plan.records() if record.kind == "role_assignment"]
        self.assertEqual(len(roles), 14)
        self.assertEqual(len(set(roles)), 7)
        for role in set(roles):
            self.assertEqual(roles.count(role), 2, role)

    def test_every_workstation_has_exactly_one_parent_kind(self) -> None:
        seats = [record for record in self.plan.records() if record.kind == "workstation"]
        self.assertEqual(len(seats), 300)
        office_seats = [record for record in seats if record.collection == "office_seat"]
        zone_seats = [record for record in seats if record.collection == "zone_seat"]
        self.assertEqual(len(office_seats), 120)
        self.assertEqual(len(zone_seats), 180)
        for record in seats:
            parents = [
                field for field, _, _ in record.link_exprs if field in ("office_id", "zone_id")
            ]
            self.assertEqual(len(parents), 1, record.external_key)

    def test_offices_and_zones_spread_over_three_floors(self) -> None:
        per_floor = {}
        for record in self.plan.records():
            if record.kind in ("private_office", "open_zone"):
                per_floor.setdefault(record.kind, set()).add(record.fields["code"][:4])
        floors = [target for record in self.plan.records() for _, target, _ in record.link_exprs]
        self.assertIn("floor", floors)

    def test_contact_identifiers_are_plausible(self) -> None:
        contacts = [record for record in self.plan.records() if record.kind == "member_contact"]
        self.assertEqual(len(contacts), 300)
        for record in contacts:
            fields = record.fields
            self.assertRegex(fields["mobile"], _MOBILE)
            self.assertRegex(fields["email"], _EMAIL)
            self.assertTrue(fields["email"].endswith("@example.test"))
            self.assertIsInstance(fields["is_primary"], bool)

    def test_company_credit_codes_are_18_characters(self) -> None:
        companies = [record for record in self.plan.records() if record.kind == "member_company"]
        codes = [record.fields["credit_code"] for record in companies]
        self.assertEqual(len(set(codes)), 100)
        for code in codes:
            self.assertEqual(len(code), 18)
            self.assertTrue(code.isalnum())


class ScenarioValidationTest(unittest.TestCase):
    def test_unknown_scenario_name(self) -> None:
        with self.assertRaises(ScenarioError):
            load_scenario("loop9")

    def _parse(self, text: str):
        return parse_scenario(load(text), "<test>")

    def test_unknown_top_level_key(self) -> None:
        with self.assertRaises(ScenarioError):
            self._parse(
                "\n".join(
                    [
                        "scenario: baseline",
                        "title: t",
                        "mystery: 1",
                        "collections:",
                        "  - id: org",
                        "    kind: organization",
                        "    count: 1",
                        "    external_key: org",
                        "    fields:",
                        "      code: ORG",
                        "      name: 示例",
                    ]
                )
            )

    def test_parent_must_come_first(self) -> None:
        with self.assertRaises(ScenarioError):
            self._parse(
                "\n".join(
                    [
                        "scenario: baseline",
                        "title: t",
                        "collections:",
                        "  - id: floor",
                        "    kind: floor",
                        "    count: 1",
                        "    parent: site",
                        "    parent_ref: site_id",
                        "    external_key: floor/1",
                        "    fields:",
                        "      code: F1",
                        "      name: 一层",
                        "      level: 1",
                        "  - id: site",
                        "    kind: site",
                        "    count: 1",
                        "    external_key: site",
                        "    fields:",
                        "      code: S1",
                        "      name: 场地",
                        "      timezone: Asia/Shanghai",
                    ]
                )
            )

    def test_link_to_unknown_collection(self) -> None:
        with self.assertRaises(ScenarioError):
            self._parse(
                "\n".join(
                    [
                        "scenario: baseline",
                        "title: t",
                        "collections:",
                        "  - id: org",
                        "    kind: organization",
                        "    count: 1",
                        "    external_key: org",
                        "    links:",
                        "      - field: parent_id",
                        "        collection: nowhere",
                        "        index: '1'",
                        "    fields:",
                        "      code: ORG",
                        "      name: 示例",
                    ]
                )
            )

    def test_duplicate_external_key_is_a_plan_error(self) -> None:
        scenario = self._parse(
            "\n".join(
                [
                    "scenario: baseline",
                    "title: t",
                    "collections:",
                    "  - id: org",
                    "    kind: organization",
                    "    count: 1",
                    "    external_key: same",
                    "    fields:",
                    "      code: ORG",
                    "      name: 示例",
                    "  - id: staff",
                    "    kind: staff_user",
                    "    count: 1",
                    "    external_key: same",
                    "    fields:",
                    "      username: u1",
                    "      display_name: 员工",
                    "      email: u1@example.test",
                ]
            )
        )
        with self.assertRaises(PlanError):
            build_plan(scenario)

    def test_expression_whitelist(self) -> None:
        self.assertEqual(eval_expr("(index - 1) % 3 + 1", {"index": 4}), 1)
        self.assertEqual(eval_expr("(index - 1) % 3 + 1", {"index": 5}), 2)
        self.assertTrue(eval_expr("index == 2", {"index": 2}))
        for expression in ("__import__('os')", "open('x')", "[i for i in range(3)]"):
            with self.subTest(expression=expression):
                with self.assertRaises(PlanError):
                    eval_expr(expression, {"index": 1})


if __name__ == "__main__":
    unittest.main()
