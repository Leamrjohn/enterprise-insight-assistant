"""P0-e: the API's message statuses are exactly the database's, so no row can 500 the list."""

import re
from typing import get_args

from app.modules.conversations.models import ConversationMessage
from app.modules.conversations.schemas import MessageStatus


def test_api_message_statuses_match_the_database_check() -> None:
    check = next(
        c
        for c in ConversationMessage.__table__.constraints
        if getattr(c, "name", None) and str(c.name).endswith("status_values")
    )
    database = set(re.findall(r"'([a-z_]+)'", str(check.sqltext)))

    assert set(get_args(MessageStatus)) == database
