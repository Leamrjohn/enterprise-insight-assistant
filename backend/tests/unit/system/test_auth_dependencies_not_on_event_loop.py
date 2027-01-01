"""Authentication dependencies query the database synchronously, so they must be
plain functions that FastAPI runs in its thread pool, not coroutines on the loop."""

import inspect

from app.modules.identity.authentication import (
    get_authenticated_account,
    require_platform_admin,
)


def test_dependencies_that_query_the_database_are_not_coroutines():
    for dependency in (get_authenticated_account, require_platform_admin):
        assert not inspect.iscoroutinefunction(dependency), dependency.__name__
