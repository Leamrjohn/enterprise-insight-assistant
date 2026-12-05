"""The one role table: what each company role may do and how sensitive the data
it may read can be (audit 18).

It lives here, in the lowest business layer, so the API (organizations), the tool
runtime and memory selection all read the same table instead of keeping their
own role sets.
"""

from __future__ import annotations

from typing import Literal

Permission = Literal[
    "data:query",
    "data:catalog",
    "doc:read",
    "memory:read",
    "report:read",
    "report:write",
    "doc:write",
    "memory:write",
    "data:flag",
]
# Least to most sensitive (06_security_identity.md section 9).
DataClass = Literal[
    "public", "business_internal", "business_sensitive", "personal", "secret"
]
DATA_CLASS_ORDER: tuple[DataClass, ...] = (
    "public",
    "business_internal",
    "business_sensitive",
    "personal",
    "secret",
)

_ANALYSIS: frozenset[Permission] = frozenset(
    {
        "data:query",
        "data:catalog",
        "doc:read",
        "memory:read",
        "report:read",
        "report:write",
        "doc:write",
        "memory:write",
        "data:flag",
    }
)
ROLE_PERMISSIONS: dict[str, frozenset[Permission]] = {
    "owner": _ANALYSIS,
    "admin": _ANALYSIS,
    "analyst": _ANALYSIS,
    "viewer": frozenset(),
}
# The most sensitive class each role may read.
ROLE_CLEARANCE: dict[str, DataClass] = {
    "owner": "business_sensitive",
    "admin": "business_sensitive",
    "analyst": "business_sensitive",
    "viewer": "business_internal",
}


def may_analyze(role: str) -> bool:
    """True if role may run an analysis: submit a task, and have memories used in it."""
    return "data:query" in ROLE_PERMISSIONS.get(role, frozenset())


# P0-f (audit S10-F01): who may change whose membership.  Higher manages lower.
ROLE_RANK: dict[str, int] = {"viewer": 0, "analyst": 1, "admin": 2, "owner": 3}


def may_manage_member(actor_role: str, target_role: str, new_role: str | None) -> bool:
    """True if actor_role may change a member holding target_role (to new_role).

    An owner manages everyone (the last-owner rule is checked separately); anyone
    else only members ranked below them, and only into a role ranked below them.
    Nobody manages their own membership: the caller checks that first.
    """
    if actor_role == "owner":
        return True
    rank = ROLE_RANK.get(actor_role, -1)
    if rank < ROLE_RANK["admin"]:
        return False  # analysts and viewers manage no one
    return ROLE_RANK.get(target_role, rank) < rank and (
        new_role is None or ROLE_RANK.get(new_role, rank) < rank
    )
