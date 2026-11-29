"""T7: the role x tool matrix both the worker and the tool service enforce."""

from dataclasses import replace

import pytest
from app.modules.runtime.tools import permissions
from app.modules.runtime.tools.catalog import TOOLS
from app.modules.runtime.tools.permissions import (
    DATA_CLASS_ORDER,
    ROLE_CLEARANCE,
    ROLE_PERMISSIONS,
    role_may_use,
)
from app.modules.runtime.tools.registry import default_registry

ROLES = ("owner", "admin", "analyst", "viewer")
# Today's rule, written out by hand so a table edit shows up as a failing cell.
EXPECTED_ALLOWED = {"owner", "admin", "analyst"}


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("name", [tool.name for tool in TOOLS])
def test_every_role_and_tool(role, name):
    definition = default_registry().get(name)

    assert role_may_use(role, definition) is (role in EXPECTED_ALLOWED)


def test_clearance_alone_can_deny_a_role_holding_the_permission(monkeypatch):
    monkeypatch.setitem(ROLE_CLEARANCE, "analyst", "business_internal")

    allowed = {tool.name for tool in TOOLS if role_may_use("analyst", tool)}

    assert allowed == {tool.name for tool in TOOLS} - {
        "sql_query",
        "template_query",
        "report_export",
        "data_flag_suspect",  # T14: they name business values
        "propose_data_fix",
    }


def test_permission_alone_can_deny_a_cleared_role(monkeypatch):
    monkeypatch.setitem(
        ROLE_PERMISSIONS, "analyst", ROLE_PERMISSIONS["analyst"] - {"data:query"}
    )

    assert not role_may_use("analyst", default_registry().get("sql_query"))
    assert role_may_use("analyst", default_registry().get("metric_lookup"))


def test_equal_class_is_allowed(monkeypatch):
    # rag_search is business_internal: clearance exactly at it still reads.
    monkeypatch.setitem(ROLE_CLEARANCE, "analyst", "business_internal")

    assert role_may_use("analyst", default_registry().get("rag_search"))


@pytest.mark.parametrize(
    ("role", "definition"),
    [
        ("analyst", None),  # not in the registry
        ("auditor", default_registry().get("rag_search")),  # unknown role
    ],
)
def test_fails_closed(role, definition):
    assert role_may_use(role, definition) is False


def test_a_definition_without_permission_is_denied():
    control = replace(default_registry().get("rag_search"), permission=None)

    assert role_may_use("owner", control) is False


def test_tables_cover_the_same_roles_and_known_classes():
    assert set(ROLE_PERMISSIONS) == set(ROLE_CLEARANCE) == set(ROLES)
    assert set(ROLE_CLEARANCE.values()) <= set(DATA_CLASS_ORDER)
    assert permissions.DATA_CLASS_ORDER[0] == "public"
