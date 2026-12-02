"""T7: which role may run which tool, by permission name and data class.

A tool declares the permission it needs and the most sensitive class of data
its result can hold.  A role may run it only if it holds that permission and is
cleared for that class.  The worker and the agent-tools service both call
role_may_use, so the two sides of the defence in depth cannot drift apart.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

# The table moved to organizations.roles (audit 18); re-exported so callers keep working.
from app.modules.organizations.roles import (
    DATA_CLASS_ORDER,
    ROLE_CLEARANCE,
    ROLE_PERMISSIONS,
    DataClass,
    Permission,
)

if TYPE_CHECKING:
    from app.modules.runtime.tools.definition import ToolDefinition

__all__ = [
    "DATA_CLASS_ORDER",
    "ROLE_CLEARANCE",
    "ROLE_PERMISSIONS",
    "DataClass",
    "Permission",
    "role_may_use",
]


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
