"""#313: the rewrite of wrong numbers records what it sent and has a size limit."""

import json

import pytest
from app.core.gateway.base import ModelGateway
from app.core.settings import get_settings
from app.modules.knowledge.number_check import NumberCheck
from app.modules.knowledge.rag.engine import EVIDENCE_MAX_CHARS
from app.modules.reporting.placeholders import fact_figures
from app.modules.runtime import model_governance

RIGHT, WRONG = "退货须在30天内提出。", "费用上限6千元。"
PASSAGE = "退货须在30天内提出，费用上限5千元。"
REWRITE = json.dumps({"sentences": [{"index": 1, "text": "费用上限5千元。"}]})


class _Gateway(ModelGateway):
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def chat(self, prompt, system_prompt=None, *, json_mode=False):
        self.calls.append(
            (prompt, system_prompt, model_governance._context_manifest.get())
        )
        return REWRITE

    def count_tokens(self, text):  # pragma: no cover - not used here
        return len(text)


def _render(monkeypatch, mode: str, *passages: str):
    monkeypatch.setattr(get_settings(), "context_knowledge_mode", mode)
    contents = dict(enumerate(passages or (PASSAGE,), start=1))
    check = NumberCheck(
        question="退货怎么规定？",
        figures=fact_figures({}),
        contents=contents,
        quotes=[(chunk_id, PASSAGE) for chunk_id in contents],
    )
    gateway = _Gateway()
    answer, _ = check.render(RIGHT + WRONG, gateway)
    return answer, gateway.calls, check.removed


@pytest.mark.parametrize(
    ("mode", "policy"),
    [("shadow", "number_repair/1:shadow"), ("enforce", "number_repair/1")],
)
def test_the_rewrite_names_its_manifest_and_sends_the_same_text(
    monkeypatch, mode, policy
):
    _, [(prompt, system, nothing)], _ = _render(monkeypatch, "off")
    answer, [(same_prompt, same_system, manifest)], removed = _render(monkeypatch, mode)
    assert nothing is None
    assert (same_prompt, same_system) == (prompt, system)
    assert manifest.policy == policy
    assert {entry.name for entry in manifest.sections} == {
        "system",
        *json.loads(prompt),
    }
    assert all(entry.action == "kept" for entry in manifest.sections)
    assert (answer, removed) == (RIGHT + "费用上限5千元。", 0)


def test_a_rewrite_that_cannot_fit_is_not_sent_and_only_its_sentence_goes(monkeypatch):
    # The tool route may collect the passages of several searches.
    huge = [PASSAGE + "其他条款照旧执行。" * 300] * 3
    assert _render(monkeypatch, "enforce", *huge) == (RIGHT, [], 1)
    # Measured only: still sent, and the ledger shows it did not fit.
    answer, [(_, _, manifest)], _ = _render(monkeypatch, "shadow", *huge)
    assert manifest.over_budget and answer == RIGHT + "费用上限5千元。"


def test_the_most_passages_one_answer_may_read_still_fit(monkeypatch):
    full = (PASSAGE + "超过三成须由主管书面审批并留存记录。" * 200)[:EVIDENCE_MAX_CHARS]
    _, calls, _ = _render(monkeypatch, "enforce", full)
    assert len(calls) == 1
