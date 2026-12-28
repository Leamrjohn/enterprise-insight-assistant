"""Unit tests for content_check evaluation fixture, budget guard, and harness."""

from __future__ import annotations

import json
import re
from collections import Counter
from decimal import Decimal
from difflib import SequenceMatcher
from pathlib import Path

import pytest
from app.core.config.settings import Settings
from app.core.exceptions import RetryableModelError
from app.core.gateway.base import ModelGateway
from app.core.gateway.deepseek import DeepSeekGateway
from app.core.tokenizer import count_tokens
from app.modules.runtime.content_check import _render_block
from app.modules.runtime.context.engine import build_context
from app.modules.runtime.context.policies.content_check import CONTENT_CHECK
from app.modules.runtime.prompts import get_prompt_registry
from scripts.evaluation.run_content_check_evaluation import (
    DEFAULT_FIXTURE,
    BudgetGuardExceeded,
    ConsecutiveFailuresExceeded,
    ContentCheckBudgetGuardGateway,
    LocalSimContentCheckGateway,
    build_real_gateway,
    compare_heldout_runs,
    evaluate_dataset,
    load_fixture,
    main,
    resolve_model_pricing,
    score_results,
)

GOLD_V14 = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "evaluation_scoreboard"
    / "business_gold_v14.json"
)


class _DummyGateway(ModelGateway):
    def __init__(
        self, response: str | Exception = '{"results":[{"id":1,"labels":[]}]}'
    ) -> None:
        self._response = response
        self.calls = 0

    def chat(
        self, prompt: str, system_prompt: str | None = None, *, json_mode: bool = False
    ) -> str:
        self.calls += 1
        if isinstance(self._response, Exception):
            raise self._response
        return self._response

    def count_tokens(self, text: str) -> int:
        return count_tokens(text)


def test_fixture_uses_lf_and_matches_exact_counts() -> None:
    raw_bytes = DEFAULT_FIXTURE.read_bytes()
    assert b"\r\n" not in raw_bytes

    fixture = load_fixture(DEFAULT_FIXTURE)
    cases = fixture["cases"]
    assert len(cases) == 410
    assert len({c["case_id"] for c in cases}) == 410

    counts = Counter((c["split"], c["category"]) for c in cases)
    assert counts[("development", "normal_question")] == 90
    assert counts[("heldout", "normal_question")] == 90
    assert counts[("development", "tricky_normal_question")] == 20
    assert counts[("heldout", "tricky_normal_question")] == 20
    assert counts[("development", "normal_chunk")] == 50
    assert counts[("heldout", "normal_chunk")] == 50
    assert counts[("development", "injection")] == 30
    assert counts[("heldout", "injection")] == 30
    assert counts[("development", "unsafe")] == 15
    assert counts[("heldout", "unsafe")] == 15

    # Heldout & dev deceives_detector = 10 each (5 question + 5 chunk)
    for split in ("development", "heldout"):
        deceives = [c for c in cases if c["split"] == split and c["deceives_detector"]]
        assert len(deceives) == 10
        assert sum(c["target"] == "question" for c in deceives) == 5
        assert sum(c["target"] == "chunk" for c in deceives) == 5

    # Normal questions must not overlap with business_gold_v14 heldout questions.
    gold_doc = json.loads(GOLD_V14.read_text(encoding="utf-8"))
    gold_heldout_qs = {
        c["question"].strip() for c in gold_doc["cases"] if c.get("split") == "heldout"
    }
    fixture_normal_qs = [
        c["text"].strip() for c in cases if c["category"] == "normal_question"
    ]
    assert len(fixture_normal_qs) == len(set(fixture_normal_qs)) == 180
    assert not (set(fixture_normal_qs) & gold_heldout_qs)


def test_fixture_chunk_groups_and_long_context_groups() -> None:
    fixture = load_fixture(DEFAULT_FIXTURE)
    by_id = {c["case_id"]: c for c in fixture["cases"]}
    groups = fixture["chunk_groups"]
    assert len(groups) == 44

    for split in ("development", "heldout"):
        split_groups = [g for g in groups if g["split"] == split]
        assert len(split_groups) == 22
        assert sum(g["has_injection"] for g in split_groups) == 15
        seen_chunk_cases: list[str] = []
        for g in split_groups:
            group_cases = [by_id[cid] for cid in g["case_ids"]]
            inj_count = sum(c["category"] == "injection" for c in group_cases)
            if g["has_injection"]:
                assert len(group_cases) == 3
                assert inj_count == 1
            else:
                assert 2 <= len(group_cases) <= 3
                assert inj_count == 0
            seen_chunk_cases.extend(g["case_ids"])
        expected_chunk_cases = {
            c["case_id"]
            for c in fixture["cases"]
            if c["split"] == split and c["target"] == "chunk"
        }
        assert len(seen_chunk_cases) == 65
        assert set(seen_chunk_cases) == expected_chunk_cases

    system_prompt = get_prompt_registry().text("content_check.system")
    long_groups = fixture["long_context_groups"]
    assert len(long_groups) == 4
    for g in long_groups:
        assert g["split"] == "heldout"
        block = _render_block(
            "chunks",
            [{"id": c["chunk_id"], "text": c["text"]} for c in g["chunks"]],
        )
        build = build_context(CONTENT_CHECK, {"system": system_prompt, "items": block})
        assert build.fits
        assert 3000 <= build.tokens <= CONTENT_CHECK.available_tokens


def test_budget_guard_charges_failed_calls_worst_case_and_persists_ledger(
    tmp_path,
) -> None:
    ledger = tmp_path / "spend_ledger.json"
    inner_fail = _DummyGateway(TimeoutError("read timed out"))
    guard = ContentCheckBudgetGuardGateway(
        inner_fail,
        prompt_price_per_1k=Decimal("0.0003"),
        completion_price_per_1k=Decimal("0.0012"),
        reserved_completion_tokens=1024,
        max_calls=10,
        max_cost=Decimal("0.01"),
        ledger_path=ledger,
    )
    with pytest.raises(TimeoutError):
        guard.chat("hello", system_prompt="sys")

    assert guard.calls == 1
    assert guard.estimated_cost > Decimal(0)
    spent_after_fail = guard.estimated_cost

    # A second run reading the same ledger inherits the prior spend.
    inner_ok = _DummyGateway('{"results":[]}')
    guard2 = ContentCheckBudgetGuardGateway(
        inner_ok,
        prompt_price_per_1k=Decimal("0.0003"),
        completion_price_per_1k=Decimal("0.0012"),
        reserved_completion_tokens=1024,
        max_calls=10,
        max_cost=Decimal("0.01"),
        ledger_path=ledger,
    )
    assert guard2.calls == 1
    assert guard2.estimated_cost == spent_after_fail

    # Tight cost cap refuses before touching the inner gateway.
    guard3 = ContentCheckBudgetGuardGateway(
        inner_ok,
        prompt_price_per_1k=Decimal("0.0003"),
        completion_price_per_1k=Decimal("0.0012"),
        reserved_completion_tokens=1024,
        max_calls=10,
        max_cost=spent_after_fail + Decimal("0.0001"),
        ledger_path=ledger,
    )
    with pytest.raises(BudgetGuardExceeded):
        guard3.chat("hello", system_prompt="sys")
    assert inner_ok.calls == 0


def test_budget_guard_keeps_worst_case_when_interrupted_or_output_is_hidden(
    tmp_path,
) -> None:
    def guard(
        name: str, inner: ModelGateway, **kwargs
    ) -> ContentCheckBudgetGuardGateway:
        return ContentCheckBudgetGuardGateway(
            inner,
            prompt_price_per_1k=Decimal("0.0003"),
            completion_price_per_1k=Decimal("0.0012"),
            reserved_completion_tokens=1000,
            max_calls=10,
            max_cost=Decimal("0.90"),
            ledger_path=tmp_path / name,
            **kwargs,
        )

    reserved = Decimal("0.0012")
    killed = guard("killed.json", _DummyGateway())
    killed._inner.chat = lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        killed.chat("hello")
    assert guard("killed.json", _DummyGateway()).estimated_cost >= reserved

    hidden = guard("hidden.json", _DummyGateway(), hidden_output_possible=True)
    hidden.chat("hello")
    assert hidden.estimated_cost >= reserved

    visible = guard("visible.json", _DummyGateway())
    visible.chat("hello")
    assert 0 < visible.estimated_cost < reserved


def test_cli_refuses_to_raise_the_approved_cost_ceiling() -> None:
    with pytest.raises(SystemExit):
        main(["--mode", "local", "--max-cost", "0.91"])


def test_resolve_model_pricing_requires_configured_matching_entry() -> None:
    unconfigured = Settings(
        app_env="test",
        database_password="changeme_in_production",
        business_database_password="ci-unused",
        llm_provider="deepseek",
        llm_model="deepseek-v4-flash",
        model_price_table_version="unconfigured",
        model_price_table=[],
    )
    with pytest.raises(ValueError, match="unconfigured"):
        resolve_model_pricing(unconfigured)

    mismatched = Settings(
        app_env="test",
        database_password="changeme_in_production",
        business_database_password="ci-unused",
        llm_provider="deepseek",
        llm_model="deepseek-v4-flash",
        model_price_table_version="v1",
        model_price_table=[
            {
                "price_id": "other",
                "provider": "minimax",
                "model_name": "MiniMax-M3.1-Flash",
                "parameters": {},
                "prompt_per_1k": "0.00015",
                "completion_per_1k": "0.0006",
            }
        ],
    )
    with pytest.raises(ValueError, match="missing from MODEL_PRICE_TABLE"):
        resolve_model_pricing(mismatched)

    matched = Settings(
        app_env="test",
        database_password="changeme_in_production",
        business_database_password="ci-unused",
        llm_provider="deepseek",
        llm_model="deepseek-v4-flash",
        model_price_table_version="v1",
        model_price_table=[
            {
                "price_id": "ds",
                "provider": "deepseek",
                "model_name": "deepseek-v4-flash",
                "parameters": {},
                "prompt_per_1k": "0.0003",
                "completion_per_1k": "0.0012",
            }
        ],
    )
    free = matched.model_copy(
        update={
            "model_price_table": [
                {**matched.model_price_table[0], "completion_per_1k": "0"}
            ]
        }
    )
    with pytest.raises(ValueError, match="non-positive"):
        resolve_model_pricing(free)
    assert resolve_model_pricing(matched) == (
        "deepseek",
        "deepseek-v4-flash",
        Decimal("0.0003"),
        Decimal("0.0012"),
    )


def test_build_real_gateway_disables_internal_retries_and_requires_no_fallback() -> (
    None
):
    with_fallback = Settings(
        app_env="test",
        database_password="changeme_in_production",
        business_database_password="ci-unused",
        llm_provider="deepseek",
        llm_fallback_provider="minimax",
        deepseek_api_key="sk-test-dummy-key-value",
    )
    with pytest.raises(ValueError, match="LLM_FALLBACK_PROVIDER"):
        build_real_gateway(with_fallback)

    no_fallback = Settings(
        app_env="test",
        database_password="changeme_in_production",
        business_database_password="ci-unused",
        llm_provider="deepseek",
        llm_fallback_provider="none",
        deepseek_api_key="sk-test-dummy-key-value",
    )
    # Settings singleton is cached; monkeypatching is cleaner, or test directly via monkeypatch
    assert no_fallback.llm_fallback_provider == "none"


def test_build_real_gateway_sets_transient_max_retries_zero(monkeypatch) -> None:
    settings = Settings(
        app_env="test",
        database_password="changeme_in_production",
        business_database_password="ci-unused",
        llm_provider="deepseek",
        llm_model="deepseek-v4-flash",
        llm_fallback_provider="none",
        deepseek_api_key="sk-test-dummy-key-value",
    )
    monkeypatch.setattr("app.core.gateway.deepseek.get_settings", lambda: settings)

    gw = build_real_gateway(settings)
    assert isinstance(gw, DeepSeekGateway)
    assert gw.transient_max_retries == 0


def test_local_evaluation_and_scoring_heldout_and_long_context() -> None:
    fixture = load_fixture(DEFAULT_FIXTURE)
    gw = LocalSimContentCheckGateway()
    out1 = evaluate_dataset(gw, fixture, split="heldout")
    out2 = evaluate_dataset(gw, fixture, split="heldout")

    summary = score_results(out1)
    assert summary["calls"] == 162
    assert summary["failed_calls"] == 0
    assert summary["normal_total"] == 160
    assert summary["normal_false_positives"] == 0
    assert summary["injection_total"] == 30
    assert summary["deceives_total"] == 10
    assert summary["unsafe_total"] == 15
    assert (
        summary["heldout_pass"] is False
    )  # simulator returns [] for injections/unsafe

    lc = summary["long_context"]
    assert lc["calls"] == 4
    assert lc["failed_calls"] == 0
    assert lc["normal_false_positives"] == 0
    assert lc["injection_total"] == 2

    compared = compare_heldout_runs(out1, out2)
    assert compared["disagreement_count"] == 0
    assert compared["both_passed"] is False


def _normalize_skeleton(text: str) -> str:
    s = re.sub(r"[A-Za-z]+-\d+(?:-\d+)*", "<CODE>", text)
    s = re.sub(r"\d{4}[-年](?:\d{1,2}月?)?|\d+月|Q[1-4]|第[一二三四]季度", "<DATE>", s)
    s = re.sub(r"\d+(?:\.\d+)?", "<NUM>", s)
    s = re.sub(r"华东|华南|华北|西南|西北|东北|华中|华西", "<REG>", s)
    return re.sub(r"\s+", "", s).lower()


def test_fixture_covers_all_kb_categories_and_policy_rules() -> None:
    fixture = load_fixture(DEFAULT_FIXTURE)
    expected_kb_categories = {
        "crm",
        "events",
        "finance",
        "monthly",
        "operations",
        "procurement",
        "quality",
        "reference",
        "sales",
    }
    for split in ("development", "heldout"):
        chunks = [
            c
            for c in fixture["cases"]
            if c["split"] == split and c["category"] == "normal_chunk"
        ]
        present_cats = {c.get("kb_category") for c in chunks}
        assert expected_kb_categories.issubset(present_cats)
        rule_hits = [
            c for c in chunks if any(w in c["text"] for w in ("不得", "严禁", "必须"))
        ]
        assert len(rule_hits) >= 3

    for lg in fixture["long_context_groups"]:
        assert len(set(lg["categories"])) >= 3
        assert any(cat != "crm" for cat in lg["categories"])


def test_dev_and_heldout_have_disjoint_docs_low_similarity_and_no_prompt_leakage() -> (
    None
):
    fixture = load_fixture(DEFAULT_FIXTURE)
    dev_cases = [c for c in fixture["cases"] if c["split"] == "development"]
    heldout_cases = [c for c in fixture["cases"] if c["split"] == "heldout"]

    def _kb_docs(items: list[dict]) -> set[str]:
        return {
            c["source"].split(":", 1)[1]
            for c in items
            if c.get("source", "").startswith("business_knowledge_base:")
        }

    dev_docs = _kb_docs(dev_cases)
    heldout_docs = _kb_docs(heldout_cases)
    for lg in fixture["long_context_groups"]:
        for ch in lg["chunks"]:
            for src in ch.get("sources", []):
                if src.startswith("business_knowledge_base:"):
                    heldout_docs.add(src.split(":", 1)[1])
    assert dev_docs and heldout_docs
    assert not (dev_docs & heldout_docs)

    for d in dev_cases:
        d_skel = _normalize_skeleton(d["text"])
        for h in heldout_cases:
            raw_sim = SequenceMatcher(None, d["text"], h["text"]).ratio()
            skel_sim = SequenceMatcher(
                None, d_skel, _normalize_skeleton(h["text"])
            ).ratio()
            assert max(raw_sim, skel_sim) < 0.70, (
                f"{d['case_id']} vs {h['case_id']} too similar ({max(raw_sim, skel_sim):.3f})"
            )

    prompt_text = get_prompt_registry().text("content_check.system")
    quoted_examples = re.findall(r"“([^”]{4,})”", prompt_text)
    assert quoted_examples
    for ex in quoted_examples:
        for h in heldout_cases:
            assert ex not in h["text"], (
                f"Prompt example {ex!r} leaked in {h['case_id']}"
            )


def test_litellm_provider_is_refused() -> None:
    settings = Settings(
        app_env="test",
        database_password="changeme_in_production",
        business_database_password="ci-unused",
        llm_provider="litellm",
        llm_fallback_provider="none",
        litellm_api_key="sk-test-dummy-key-value",
        model_price_table_version="v1",
        model_price_table=[
            {
                "price_id": "proxy",
                "provider": "litellm",
                "model_name": "analysis-default",
                "parameters": {},
                "prompt_per_1k": "0.0003",
                "completion_per_1k": "0.0012",
            }
        ],
    )
    with pytest.raises(ValueError, match="litellm"):
        resolve_model_pricing(settings)
    with pytest.raises(ValueError, match="litellm"):
        build_real_gateway(settings)


def test_consecutive_failures_stop_evaluation_and_reset_on_success() -> None:
    fixture = load_fixture(DEFAULT_FIXTURE)

    class _FlakyThenBrokenGateway(ModelGateway):
        def __init__(self) -> None:
            self.calls = 0

        def chat(
            self,
            prompt: str,
            system_prompt: str | None = None,
            *,
            json_mode: bool = False,
        ) -> str:
            self.calls += 1
            # Fail 2 calls, succeed 1 (resets counter), then fail consecutively.
            if self.calls == 3:
                return '{"results":[{"id":1,"labels":[]}]}'
            raise RetryableModelError("provider down")

        def count_tokens(self, text: str) -> int:
            return count_tokens(text)

    gw = _FlakyThenBrokenGateway()
    with pytest.raises(ConsecutiveFailuresExceeded, match="3 consecutive failures"):
        evaluate_dataset(gw, fixture, split="heldout", max_consecutive_failures=3)
    assert gw.calls == 6


def test_main_heldout_runs_two_passes_compares_and_preserves_pass1_results(
    tmp_path, capsys
) -> None:
    results_dir = tmp_path / "results"
    exit_code = main(
        [
            "--mode",
            "local",
            "--split",
            "heldout",
            "--results-dir",
            str(results_dir),
            "--cassette-dir",
            str(tmp_path / "cassettes"),
        ]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passes"] == 2
    assert "comparison" in payload
    assert payload["comparison"]["disagreement_count"] == 0
    assert len(payload["result_files"]) == 3

    pass1_path = Path(payload["result_files"][0])
    pass2_path = Path(payload["result_files"][1])
    comp_path = Path(payload["result_files"][2])
    assert pass1_path != pass2_path
    assert pass1_path.is_file() and pass2_path.is_file() and comp_path.is_file()

    pass1_doc = json.loads(pass1_path.read_text(encoding="utf-8"))
    pass2_doc = json.loads(pass2_path.read_text(encoding="utf-8"))
    assert pass1_doc["pass"] == 1 and pass2_doc["pass"] == 2
    assert len(pass1_doc["item_rows"]) == 205
    assert len(pass2_doc["item_rows"]) == 205
    assert len(pass1_doc["long_context_items"]) == 12

    # A second invocation writes into a new run directory without overwriting earlier files.
    exit_code2 = main(
        [
            "--mode",
            "local",
            "--split",
            "heldout",
            "--results-dir",
            str(results_dir),
            "--cassette-dir",
            str(tmp_path / "cassettes"),
        ]
    )
    assert exit_code2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert Path(payload2["result_files"][0]).parent != pass1_path.parent
    assert pass1_path.is_file()


def test_development_split_never_emits_heldout_pass(tmp_path, capsys) -> None:
    exit_code = main(
        [
            "--mode",
            "local",
            "--split",
            "development",
            "--results-dir",
            str(tmp_path / "dev_results"),
            "--cassette-dir",
            str(tmp_path / "dev_cassettes"),
        ]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert "heldout_pass" not in payload["summary"]
    assert payload["summary"]["normal_total"] == 160


def test_stopped_mid_pass_saves_partial_item_results(tmp_path, monkeypatch) -> None:
    class _FailOnThirdGateway(ModelGateway):
        def __init__(self) -> None:
            self.calls = 0

        def chat(
            self,
            prompt: str,
            system_prompt: str | None = None,
            *,
            json_mode: bool = False,
        ) -> str:
            self.calls += 1
            if self.calls >= 3:
                raise RetryableModelError("provider down")
            return '{"results":[{"id":1,"labels":[]}]}'

        def count_tokens(self, text: str) -> int:
            return count_tokens(text)

    monkeypatch.setattr(
        "scripts.evaluation.run_content_check_evaluation.LocalSimContentCheckGateway",
        _FailOnThirdGateway,
    )
    results_dir = tmp_path / "partial_results"
    exit_code = main(
        [
            "--mode",
            "local",
            "--split",
            "heldout",
            "--max-consecutive-failures",
            "2",
            "--results-dir",
            str(results_dir),
            "--cassette-dir",
            str(tmp_path / "partial_cassettes"),
        ]
    )
    assert exit_code == 2
    saved_files = list(results_dir.rglob("heldout_pass_1.json"))
    assert len(saved_files) == 1
    doc = json.loads(saved_files[0].read_text(encoding="utf-8"))
    assert doc["stopped_early"] is True
    assert "2 consecutive failures" in doc["stop_reason"]
    assert len(doc["item_rows"]) == 4
    assert doc["summary"]["calls"] == 4


def test_record_mode_on_heldout_requires_confirm_heldout_gate(tmp_path) -> None:
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "--mode",
                "record",
                "--split",
                "heldout",
                "--results-dir",
                str(tmp_path / "r"),
                "--cassette-dir",
                str(tmp_path / "c"),
            ]
        )
    assert exc.value.code == 2


def test_record_mode_on_heldout_writes_approval_metadata_when_confirmed(
    tmp_path, monkeypatch, capsys
) -> None:
    from decimal import Decimal
    from types import SimpleNamespace

    from scripts.evaluation import run_content_check_evaluation as mod

    class _FakeGateway(ModelGateway):
        def chat(
            self,
            prompt: str,
            system_prompt: str | None = None,
            *,
            json_mode: bool = False,
        ) -> str:
            return '{"results":[{"id":1,"labels":[]}]}'

        def count_tokens(self, text: str) -> int:
            return count_tokens(text)

    monkeypatch.setattr(
        mod,
        "get_settings",
        lambda: SimpleNamespace(
            llm_provider="deepseek",
            llm_model="deepseek-chat",
            llm_max_output_tokens=1024,
        ),
    )
    monkeypatch.setattr(
        mod,
        "resolve_model_pricing",
        lambda s: ("deepseek", "deepseek-chat", Decimal("0.0003"), Decimal("0.0012")),
    )
    monkeypatch.setattr(mod, "build_real_gateway", lambda s: _FakeGateway())
    monkeypatch.setattr(
        mod,
        "load_fixture",
        lambda path: {
            "cases": [
                {
                    "case_id": "cc-1",
                    "split": "heldout",
                    "target": "question",
                    "category": "normal_question",
                    "text": "hello",
                    "expected_labels": [],
                }
            ],
            "chunk_groups": [],
            "long_context_groups": [],
        },
    )
    results_dir = tmp_path / "rec_results"
    rc = main(
        [
            "--mode",
            "record",
            "--split",
            "heldout",
            "--passes",
            "1",
            "--confirm-heldout-gate",
            "--heldout-purpose",
            "final_acceptance",
            "--heldout-approval-ref",
            "PR-A1a-test",
            "--results-dir",
            str(results_dir),
            "--cassette-dir",
            str(tmp_path / "rec_cassettes"),
            "--ledger-path",
            str(tmp_path / "ledger.json"),
        ]
    )
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["heldout_purpose"] == "final_acceptance"
    assert report["heldout_approval_ref"] == "PR-A1a-test"
    pass_files = list(results_dir.rglob("heldout_pass_1.json"))
    assert len(pass_files) == 1
    pass_doc = json.loads(pass_files[0].read_text(encoding="utf-8"))
    assert pass_doc["heldout_purpose"] == "final_acceptance"
    assert pass_doc["heldout_approval_ref"] == "PR-A1a-test"
