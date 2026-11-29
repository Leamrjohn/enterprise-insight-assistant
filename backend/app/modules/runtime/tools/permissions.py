"""T7: which role may run which tool, by permission name and data class.

A tool declares the permission it needs and the most sensitive class of data
its result can hold.  A role may run it only if it holds that permission and is
cleared for that class.  The worker and the agent-tools service both call
role_may_use, so the two sides of the defence in depth cannot drift apart.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from app.modules.runtime.tools.definition import ToolDefinition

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


def role_may_use(role: str, definition: ToolDefinition | None) -> bool:
    """True if role holds definition's permission and is cleared for its data class.

    Fail closed: no definition, an unknown role, or a definition without a
    permission or data class (capability and control tools) is False.
    """
    if definition is None or definition.permission is None:
        return False
    if definition.data_class is None or role not in ROLE_CLEARANCE:
        return False
    if definition.permission not in ROLE_PERMISSIONS.get(role, frozenset()):
        return False
    cleared = DATA_CLASS_ORDER.index(ROLE_CLEARANCE[role])
    return DATA_CLASS_ORDER.index(definition.data_class) <= cleared
