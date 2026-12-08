"""Endpoint and object-kind registry shared by the tooling and the stub backend.

Every object kind maps to the business endpoint that owns it. These paths are
the integration points with the sibling tickets: S2-CRM owns companies and
contacts, S2-IAM owns organizations, users and role assignments, S2-SPACE owns
sites, floors, offices, zones and workstations. When a real service publishes
a different path, override it per scenario in the scenario YAML under
"endpoints:" instead of editing code.

Objects marked in ADMIN_ONLY are the only ones the seed tooling writes through
a management endpoint, because at integration time S2-PRICING / S2-KB had not
published a business "publish version" entry point yet. The fallback is
explicit, counted in the run report and can be turned into a hard failure with
--strict-business.
"""

from __future__ import annotations

KIND_PATHS: dict[str, str] = {
    # S2-IAM
    "organization": "/api/v1/iam/organizations",
    "staff_user": "/api/v1/iam/users",
    "role_assignment": "/api/v1/iam/role-assignments",
    # S2-SPACE
    "site": "/api/v1/space/sites",
    "floor": "/api/v1/space/floors",
    "private_office": "/api/v1/space/private-offices",
    "open_zone": "/api/v1/space/open-zones",
    "workstation": "/api/v1/space/workstations",
    "lease": "/api/v1/space/leases",
    # S2-CRM
    "member_company": "/api/v1/crm/companies",
    "member_contact": "/api/v1/crm/contacts",
    "member_application": "/api/v1/crm/member-applications",
    # resource matching
    "demand": "/api/v1/resources/demands",
    "supply": "/api/v1/resources/supplies",
    "match_record": "/api/v1/resources/matches",
    # sales
    "opportunity": "/api/v1/sales/opportunities",
    "lead": "/api/v1/sales/leads",
    "visit": "/api/v1/sales/visits",
    "quote": "/api/v1/sales/quotes",
    "deal": "/api/v1/sales/deals",
    # knowledge
    "knowledge_doc": "/api/v1/knowledge/documents",
    "sop_template": "/api/v1/knowledge/sop-templates",
    # pricing / tags
    "price_rule_set": "/api/v1/pricing/rule-sets",
    "tag_dictionary": "/api/v1/tags/dictionaries",
}

# Management endpoints (test environment) used only for version activation.
ADMIN_ACTIONS: dict[str, str] = {
    "activate_price_rule_set": "/api/v1/_admin/pricing/rule-sets/{id}/activate",
    "activate_tag_dictionary": "/api/v1/_admin/tags/dictionaries/{id}/activate",
}

# Objects whose activation currently has no business entry point.
ADMIN_ONLY_KINDS = frozenset({"price_rule_set", "tag_dictionary"})

# Deletion order: children before parents, so the business delete endpoint never
# refuses a parent that still owns live children.
DELETE_ORDER: tuple[str, ...] = (
    "workstation",
    "member_contact",
    "role_assignment",
    "lease",
    "visit",
    "quote",
    "deal",
    "match_record",
    "opportunity",
    "demand",
    "supply",
    "member_application",
    "knowledge_doc",
    "sop_template",
    "lead",
    "member_company",
    "staff_user",
    "private_office",
    "open_zone",
    "floor",
    "price_rule_set",
    "tag_dictionary",
    "site",
    "organization",
)

# kind -> [(child kind, payload field pointing at the parent)]
DEPENDENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "organization": (
        ("site", "org_id"),
        ("member_company", "org_id"),
        ("staff_user", "org_id"),
        ("price_rule_set", "org_id"),
        ("tag_dictionary", "org_id"),
        ("lease", "org_id"),
        ("member_application", "org_id"),
        ("lead", "org_id"),
        ("visit", "org_id"),
        ("quote", "org_id"),
        ("deal", "org_id"),
        ("opportunity", "org_id"),
        ("demand", "org_id"),
        ("supply", "org_id"),
        ("match_record", "org_id"),
        ("knowledge_doc", "org_id"),
        ("sop_template", "org_id"),
    ),
    "site": (
        ("floor", "site_id"),
        ("workstation", "site_id"),
        ("lease", "site_id"),
        ("member_application", "site_id"),
        ("lead", "site_id"),
    ),
    "floor": (("private_office", "floor_id"), ("open_zone", "floor_id")),
    "private_office": (("workstation", "office_id"),),
    "open_zone": (("workstation", "zone_id"),),
    "member_company": (
        ("member_contact", "company_id"),
        ("lease", "company_id"),
        ("demand", "company_id"),
        ("supply", "company_id"),
        ("opportunity", "company_id"),
        ("deal", "company_id"),
    ),
    "staff_user": (
        ("role_assignment", "user_id"),
        ("lead", "owner_user_id"),
        ("visit", "host_user_id"),
    ),
    "lead": (
        ("visit", "lead_id"),
        ("opportunity", "lead_id"),
        ("quote", "lead_id"),
        ("deal", "lead_id"),
    ),
    "demand": (("match_record", "demand_id"),),
    "supply": (("match_record", "supply_id"),),
    "knowledge_doc": (),
    "price_rule_set": (),
    "tag_dictionary": (),
}
