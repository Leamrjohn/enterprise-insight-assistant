"""T15: the vague cases pass only when the model looked something up first."""

import pytest
from scripts.evaluation.run_sql_result_evaluation import explored_first


def _attempts(*tools):
    return {"tool_loop": {"trace": [{"tool": tool} for tool in tools]}}


@pytest.mark.parametrize(
    ("tools", "explored"),
    [
        (("data_freshness", "run_sql", "submit_result"), True),
        (("describe_table", "dimension_list", "run_sql"), True),
        (("run_sql", "metric_lookup", "submit_result"), False),  # looked only after
        (("run_sql", "submit_result"), False),
        ((), False),
    ],
)
def test_explored_first(tools, explored):
    assert explored_first(_attempts(*tools)) is explored


def test_the_fixed_route_never_counts_as_exploring():
    assert explored_first({"model_attempts": 1, "sql_attempts": 1}) is False
