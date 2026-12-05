"""P0-f: the role ranking that decides who may change whose membership."""

import pytest
from app.modules.organizations.roles import may_manage_member


@pytest.mark.parametrize(
    ("actor", "target", "new_role", "allowed"),
    [
        ("owner", "owner", "admin", True),  # last-owner rule is checked elsewhere
        ("owner", "analyst", "owner", True),
        ("admin", "admin", "owner", False),  # audit S10-F01: admin -> owner
        ("admin", "analyst", "owner", False),
        ("admin", "owner", None, False),
        ("admin", "admin", None, False),  # option B: peers are the owner's call
        ("admin", "analyst", "admin", False),
        ("admin", "analyst", "viewer", True),
        ("admin", "viewer", None, True),
        ("analyst", "viewer", None, False),
        ("viewer", "viewer", None, False),
        ("admin", "unknown-role", None, False),
    ],
)
def test_may_manage_member(actor, target, new_role, allowed) -> None:
    assert may_manage_member(actor, target, new_role) is allowed
