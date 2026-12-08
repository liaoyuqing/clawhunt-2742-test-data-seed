"""Declarative object schemas for the reference stub backend.

Each kind declares the same contract the owning service enforces: required
fields, value rules, reference targets, business uniqueness and a couple of
cross-field checks. The seed tooling is exercised against these rules, so a
scenario that produces an invalid payload fails here exactly as it would fail
in the real service.

Rule strings (prefix "!" marks the field as required):

  !str:1:120        string, length between 1 and 120
  !enum:a|b|c       one of the listed values
  !int:1:500        integer (bool and float rejected) in range
  !money            integer >= 0 in cents
  !bool             boolean
  !date             YYYY-MM-DD
  !datetime         YYYY-MM-DDTHH:MM:SS
  !list             non-empty list of objects (item rules in "nested")
  str:0:200         optional string
  regex:...         string matching the pattern (applied after length checks)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..lib.endpoints import KIND_PATHS


class SchemaError(ValueError):
    """Raised when a payload violates the declared contract."""

    def __init__(self, message: str, fields: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.fields = fields or {}


@dataclass(frozen=True)
class KindSpec:
    fields: dict[str, str]
    refs: dict[str, str] = field(default_factory=dict)
    unique: tuple[tuple[str, ...], ...] = ()
    unique_true: tuple[tuple[str, ...], ...] = ()
    nested: dict[str, dict[str, str]] = field(default_factory=dict)
    exactly_one: tuple[tuple[str, ...], ...] = ()

    @property
    def allowed(self) -> set[str]:
        return set(self.fields) | set(self.refs) | {"external_key", "run_id"}


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
_MOBILE_RE = re.compile(r"^1[3-9][0-9]{9}$")
_CREDIT_RE = re.compile(r"^[0-9A-Z]{18}$")


KIND_SPECS: dict[str, KindSpec] = {
    "organization": KindSpec(
        fields={
            "code": "!str:1:64",
            "name": "!str:1:120",
            "status": "enum:active|disabled",
        },
        unique=(("code",),),
    ),
    "site": KindSpec(
        fields={
            "code": "!str:1:64",
            "name": "!str:1:120",
            "timezone": "!str:1:64",
            "address": "str:0:200",
            "status": "enum:active|disabled",
        },
        refs={"org_id": "!organization"},
        unique=(("code",),),
    ),
    "floor": KindSpec(
        fields={
            "code": "!str:1:32",
            "name": "!str:1:120",
            "level": "!int:1:200",
        },
        refs={"site_id": "!site"},
        unique=(("level",),),
    ),
    "private_office": KindSpec(
        fields={
            "code": "!str:1:32",
            "name": "!str:1:120",
            "seats": "!int:1:20",
            "monthly_price_cents": "!money",
            "status": "!enum:available|leased|maintenance",
        },
        refs={"site_id": "!site", "floor_id": "!floor"},
        unique=(("code",),),
    ),
    "open_zone": KindSpec(
        fields={
            "code": "!str:1:32",
            "name": "!str:1:120",
            "seats": "!int:1:500",
            "monthly_price_cents": "!money",
            "status": "!enum:available|leased|maintenance",
        },
        refs={"site_id": "!site", "floor_id": "!floor"},
        unique=(("code",),),
    ),
    "workstation": KindSpec(
        fields={
            "code": "!str:1:32",
            "seat_type": "!enum:private_office|open_zone",
            "status": "!enum:available|leased|maintenance",
        },
        refs={"site_id": "!site", "office_id": "private_office", "zone_id": "open_zone"},
        unique=(("code",),),
        exactly_one=(("office_id", "zone_id"),),
    ),
    "member_company": KindSpec(
        fields={
            "code": "!str:1:32",
            "name": "!str:1:160",
            "credit_code": "!regex:" + _CREDIT_RE.pattern,
            "tier": "!enum:basic|silver|gold|platinum",
            "industry": "!str:1:32",
            "status": "!enum:prospect|active|churned",
            "member_since": "date",
        },
        refs={"org_id": "!organization", "primary_site_id": "site"},
        unique=(("code",), ("credit_code",)),
    ),
    "member_contact": KindSpec(
        fields={
            "name": "!str:1:60",
            "mobile": "!regex:" + _MOBILE_RE.pattern,
            "email": "!regex:" + _EMAIL_RE.pattern,
            "title": "str:0:60",
            "role": "!enum:legal_rep|primary|finance|operations|other",
            "is_primary": "bool",
            "status": "enum:active|disabled",
        },
        refs={"org_id": "!organization", "company_id": "!member_company"},
        unique_true=(("company_id", "is_primary"),),
    ),
    "staff_user": KindSpec(
        fields={
            "username": "!str:1:64",
            "display_name": "!str:1:60",
            "email": "!regex:" + _EMAIL_RE.pattern,
            "status": "enum:active|disabled",
        },
        refs={"org_id": "!organization"},
        unique=(("username",), ("email",)),
    ),
    "role_assignment": KindSpec(
        fields={
            "role": "!enum:org_admin|space_manager|sales_rep|finance|crm_ops|reception|data_viewer",
            "scope": "!enum:org|site",
        },
        refs={"org_id": "!organization", "user_id": "!staff_user", "site_id": "site"},
        unique=(("user_id", "role"),),
    ),
    "price_rule_set": KindSpec(
        fields={
            "version": "!int:1:999",
            "currency": "!enum:CNY|USD",
            "effective_from": "!date",
            "status": "!enum:draft|active|retired",
            "rules": "!list",
        },
        refs={"org_id": "!organization"},
        unique=(("version",),),
        nested={
            "rules": {
                "code": "!str:1:32",
                "unit": "!enum:seat_month|seat_day|room_day",
                "amount_cents": "!money",
            }
        },
    ),
    "tag_dictionary": KindSpec(
        fields={
            "version": "!int:1:999",
            "status": "!enum:draft|active|retired",
            "dictionaries": "!list",
        },
        refs={"org_id": "!organization"},
        unique=(("version",),),
        nested={
            "dictionaries": {
                "code": "!str:1:32",
                "name": "!str:1:60",
                "values": "!list",
            }
        },
    ),
    "member_application": KindSpec(
        fields={
            "company_name": "!str:1:160",
            "credit_code": "!regex:" + _CREDIT_RE.pattern,
            "contact_name": "!str:1:60",
            "contact_mobile": "!regex:" + _MOBILE_RE.pattern,
            "status": "!enum:submitted|reviewing|approved|rejected",
            "source": "!enum:website|referral|walk_in|event",
            "submitted_on": "!date",
        },
        refs={"org_id": "!organization", "site_id": "!site"},
    ),
    "lease": KindSpec(
        fields={
            "contract_no": "!str:1:64",
            "seat_count": "!int:1:500",
            "monthly_price_cents": "!money",
            "start_on": "!date",
            "end_on": "!date",
            "status": "!enum:draft|active|terminated",
        },
        refs={"org_id": "!organization", "site_id": "!site", "company_id": "!member_company"},
        unique=(("contract_no",),),
        nested={},
    ),
    "demand": KindSpec(
        fields={
            "title": "!str:1:160",
            "category": "!enum:capital|talent|market|technology|policy",
            "budget_cents": "money",
            "status": "!enum:open|matched|closed",
            "valid_until": "date",
        },
        refs={"org_id": "!organization", "company_id": "!member_company"},
    ),
    "supply": KindSpec(
        fields={
            "title": "!str:1:160",
            "category": "!enum:capital|talent|market|technology|policy",
            "capacity": "!str:1:120",
            "status": "!enum:open|matched|closed",
        },
        refs={"org_id": "!organization", "company_id": "!member_company"},
    ),
    "match_record": KindSpec(
        fields={
            "score": "!int:0:100",
            "status": "!enum:proposed|accepted|rejected",
        },
        refs={"org_id": "!organization", "demand_id": "!demand", "supply_id": "!supply"},
    ),
    "opportunity": KindSpec(
        fields={
            "title": "!str:1:160",
            "stage": "!enum:lead|qualified|proposal|won|lost",
            "amount_cents": "money",
            "expected_close_on": "date",
        },
        refs={"org_id": "!organization", "company_id": "member_company", "lead_id": "lead"},
    ),
    "knowledge_doc": KindSpec(
        fields={
            "title": "!str:1:200",
            "doc_type": "!enum:sop|policy|template|guide",
            "status": "!enum:draft|published|archived",
            "version": "!int:1:999",
            "summary": "str:0:400",
        },
        refs={"org_id": "!organization"},
    ),
    "sop_template": KindSpec(
        fields={
            "code": "!str:1:32",
            "title": "!str:1:160",
            "steps": "!list",
            "status": "!enum:draft|published",
        },
        refs={"org_id": "!organization"},
        unique=(("code",),),
    ),
    "lead": KindSpec(
        fields={
            "company_name": "!str:1:160",
            "contact_name": "!str:1:60",
            "mobile": "!regex:" + _MOBILE_RE.pattern,
            "source": "!enum:website|referral|walk_in|event|outbound",
            "stage": "!enum:new|contacted|visit_booked|quoted|won|lost",
        },
        refs={"org_id": "!organization", "site_id": "!site", "owner_user_id": "staff_user"},
    ),
    "visit": KindSpec(
        fields={
            "scheduled_at": "!datetime",
            "status": "!enum:booked|done|cancelled",
        },
        refs={"org_id": "!organization", "lead_id": "!lead", "host_user_id": "staff_user"},
    ),
    "quote": KindSpec(
        fields={
            "quote_no": "!str:1:64",
            "seat_count": "!int:1:500",
            "monthly_price_cents": "!money",
            "total_cents": "!money",
            "status": "!enum:draft|sent|accepted|rejected",
            "valid_until": "date",
        },
        refs={"org_id": "!organization", "lead_id": "!lead"},
        unique=(("quote_no",),),
    ),
    "deal": KindSpec(
        fields={
            "amount_cents": "!money",
            "signed_on": "date",
            "status": "!enum:signed|pending",
        },
        refs={
            "org_id": "!organization",
            "lead_id": "!lead",
            "company_id": "member_company",
        },
    ),
}

if set(KIND_SPECS) != set(KIND_PATHS):  # pragma: no cover - import-time guard
    missing = set(KIND_PATHS) - set(KIND_SPECS)
    extra = set(KIND_SPECS) - set(KIND_PATHS)
    raise RuntimeError(f"stub schema drift: missing={sorted(missing)} extra={sorted(extra)}")


def validate(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Return the canonical payload or raise SchemaError with per-field detail."""
    spec = KIND_SPECS.get(kind)
    if spec is None:
        raise SchemaError(f"unknown kind {kind!r}")
    if not isinstance(payload, dict):
        raise SchemaError("payload must be a JSON object")

    unknown = set(payload) - spec.allowed
    if unknown:
        raise SchemaError(
            "unknown fields: " + ", ".join(sorted(unknown)),
            {name: "unknown field" for name in sorted(unknown)},
        )

    errors: dict[str, str] = {}
    for name, rule in spec.fields.items():
        problem = check_value(payload.get(name), rule)
        if problem:
            errors[name] = problem
    for name, target in spec.refs.items():
        problem = check_value(payload.get(name), "!str:1:64" if target.startswith("!") else "str:0:64")
        if problem:
            errors[name] = problem.replace("required", "reference is required")

    if errors:
        raise SchemaError("payload failed validation", errors)

    for group in spec.exactly_one:
        present = [name for name in group if payload.get(name)]
        if len(present) != 1:
            errors["/".join(group)] = "exactly one of these references is required"
    if errors:
        raise SchemaError("payload failed validation", errors)

    for container, item_fields in spec.nested.items():
        items = payload.get(container) or []
        if not isinstance(items, list) or not items:
            errors[container] = "must be a non-empty list"
            continue
        for position, item in enumerate(items):
            if not isinstance(item, dict):
                errors[f"{container}[{position}]"] = "must be an object"
                continue
            unknown_item = set(item) - set(item_fields)
            if unknown_item:
                errors[f"{container}[{position}]"] = "unknown fields: " + ", ".join(
                    sorted(unknown_item)
                )
            for name, rule in item_fields.items():
                problem = check_value(item.get(name), rule)
                if problem:
                    errors[f"{container}[{position}].{name}"] = problem
            if container == "dictionaries" and isinstance(item.get("values"), list):
                values = item["values"]
                if len(set(map(str, values))) != len(values):
                    errors[f"{container}[{position}].values"] = "values must be unique"
    if errors:
        raise SchemaError("payload failed validation", errors)

    custom = _CUSTOM_CHECKS.get(kind)
    if custom:
        problems = custom(payload)
        if problems:
            raise SchemaError("payload failed business rules", problems)

    return dict(payload)


def check_value(value: Any, rule: str) -> str | None:
    """Validate one value. Returns an error message or None."""
    required = rule.startswith("!")
    body = rule[1:] if required else rule
    if value is None or (isinstance(value, str) and value == ""):
        return "is required" if required else None

    if body.startswith("regex:"):
        pattern = body[len("regex:") :]
        if not isinstance(value, str):
            return "must be a string"
        if not re.match(pattern, value):
            return "does not match %s" % pattern
        return None
    if body.startswith("str:"):
        _, low, high = body.split(":")
        if not isinstance(value, str):
            return "must be a string"
        if not int(low) <= len(value) <= int(high):
            return "length must be between %s and %s" % (low, high)
        return None
    if body.startswith("enum:"):
        allowed = body[len("enum:") :].split("|")
        if not isinstance(value, str):
            return "must be a string"
        if value not in allowed:
            return "must be one of: " + ", ".join(allowed)
        return None
    if body == "money":
        if isinstance(value, bool) or not isinstance(value, int):
            return "must be an integer number of cents"
        if value < 0:
            return "must be >= 0"
        return None
    if body.startswith("int:"):
        _, low, high = body.split(":")
        if isinstance(value, bool) or not isinstance(value, int):
            return "must be an integer"
        if not int(low) <= value <= int(high):
            return "must be between %s and %s" % (low, high)
        return None
    if body == "bool":
        if not isinstance(value, bool):
            return "must be a boolean"
        return None
    if body == "date":
        if not isinstance(value, str) or not _DATE_RE.match(value):
            return "must be YYYY-MM-DD"
        return None
    if body == "datetime":
        if not isinstance(value, str) or not _DATETIME_RE.match(value):
            return "must be YYYY-MM-DDTHH:MM:SS"
        return None
    if body == "list":
        if not isinstance(value, list):
            return "must be a list"
        return None
    raise RuntimeError("unknown rule %r" % rule)


def _check_lease(payload: dict[str, Any]) -> dict[str, str]:
    start = payload.get("start_on")
    end = payload.get("end_on")
    if isinstance(start, str) and isinstance(end, str) and end < start:
        return {"end_on": "must not be earlier than start_on"}
    return {}


def _check_price_rules(payload: dict[str, Any]) -> dict[str, str]:
    problems: dict[str, str] = {}
    rules = payload.get("rules") or []
    codes = [item.get("code") for item in rules if isinstance(item, dict)]
    if len(set(codes)) != len(codes):
        problems["rules"] = "rule codes must be unique inside one version"
    for position, item in enumerate(rules):
        if isinstance(item, dict):
            amount = item.get("amount_cents")
            if isinstance(amount, float):
                problems[f"rules[{position}].amount_cents"] = "cents must be an integer"
            if isinstance(amount, bool):
                problems[f"rules[{position}].amount_cents"] = "cents must be an integer"
    return problems


def _check_tag_dictionaries(payload: dict[str, Any]) -> dict[str, str]:
    problems: dict[str, str] = {}
    dictionaries = payload.get("dictionaries") or []
    codes = [item.get("code") for item in dictionaries if isinstance(item, dict)]
    if len(set(codes)) != len(codes):
        problems["dictionaries"] = "dictionary codes must be unique inside one version"
    return problems


_CUSTOM_CHECKS = {
    "lease": _check_lease,
    "price_rule_set": _check_price_rules,
    "tag_dictionary": _check_tag_dictionaries,
}
