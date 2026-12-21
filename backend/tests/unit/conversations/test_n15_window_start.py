"""N-15: a message the length budget leaves out is outside the window."""

from dataclasses import dataclass

from app.modules.conversations.service import context_window_start
from app.modules.conversations.summary_update import window_start


@dataclass
class Msg:
    id: int
    role: str
    content: str | None


def test_messages_the_length_budget_dropped_count_as_outside_the_window():
    # Eight long messages: by count they all fit, by length only the last few.
    long = [Msg(i, "user", f"第{i}条：" + "数" * 1990) for i in range(1, 9)]
    assert window_start(long, window_size=8) is None  # the old, count-only view
    start = context_window_start(long)
    assert start is not None and start > 1


def test_short_messages_keep_the_count_window():
    short = [Msg(i, "user", f"第{i}条") for i in range(1, 13)]
    assert context_window_start(short) == window_start(short, window_size=8) == 5


def test_nothing_left_out_means_no_window_start():
    assert context_window_start([Msg(i, "user", "好") for i in range(1, 4)]) is None
