"""G1: prompts come from versioned files, and moving them changed no byte."""

import hashlib
import json

import pytest
from app.modules.analysis.data.sql_candidate import SQLCandidate
from app.modules.knowledge import tool_agent
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.runtime.prompts import (
    PROMPTS_DIR,
    PromptRegistry,
    PromptRegistryError,
    get_prompt_registry,
)

# sha256 of each system prompt rendered by the code before G1 moved it into
# app/prompts/ (extracted from commit eec2f6f).  A changed prompt needs a new
# version in manifest.json, not a new value here; such a prompt leaves this
# list (planner.system 1.1.0, C10; review.evidence_system 1.1.0, P0.5;
# knowledge.answer_system 1.1.0, knowledge.support_system 1.1.0,
# review.plan_system 1.2.0).
BEFORE_G1 = {
    "knowledge_tool": "ec4ba6ad6f22fd41d9893660986ecb0ae32e293576e3a2c96b4ccc065e9e8f4c",
    "review_sql": "ee56307d94373ae1610ea810a48ffc703e8ff58f91909f5624d90014d8196835",
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Captured(Exception):
    pass


def _review_system_prompt(monkeypatch, method: str, **kwargs) -> str:
    service = SemanticReviewService(gateway=object())  # type: ignore[arg-type]
    seen = {}

    def capture(*, system_prompt, payload):
        seen["system_prompt"] = system_prompt
        raise _Captured

    monkeypatch.setattr(service, "_chat", capture)
    with pytest.raises(_Captured):
        getattr(service, method)(**kwargs)
    return seen["system_prompt"]


def test_node_prompts_are_byte_identical_to_before_g1(monkeypatch):
    plan = {"action": "analyze", "route": "data_only"}
    candidate = SQLCandidate(sql="SELECT 1", purpose="test")
    rendered = {
        "knowledge_tool": tool_agent.SYSTEM_PROMPT,
        "review_sql": _review_system_prompt(
            monkeypatch,
            "review_sql",
            question="q",
            plan=plan,
            candidate=candidate,
            catalog=None,
        ),
    }
    assert {name: _sha(text) for name, text in rendered.items()} == BEFORE_G1


def test_every_task_records_the_prompt_set_version():
    version = get_prompt_registry().prompt_set_version

    assert version.startswith("prompts@")
    assert len(version) <= 64  # model_call_records.prompt_version is String(64)


def _copy_prompts(tmp_path):
    manifest = json.loads((PROMPTS_DIR / "manifest.json").read_text(encoding="utf-8"))
    for item in manifest.values():
        target = tmp_path / item["file"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((PROMPTS_DIR / item["file"]).read_bytes())
    return manifest


def _write_manifest(tmp_path, manifest):
    (tmp_path / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )


def test_edited_prompt_without_manifest_update_fails_to_load(tmp_path):
    manifest = _copy_prompts(tmp_path)
    _write_manifest(tmp_path, manifest)
    path = tmp_path / manifest["planner.system"]["file"]
    path.write_text(path.read_text(encoding="utf-8") + "多一句。\n", encoding="utf-8")

    with pytest.raises(PromptRegistryError, match="planner.system"):
        PromptRegistry.load(tmp_path)


def test_undeclared_variable_fails_to_load(tmp_path):
    manifest = _copy_prompts(tmp_path)
    manifest["review.sql_system"]["variables"] = []
    _write_manifest(tmp_path, manifest)

    with pytest.raises(PromptRegistryError, match="other_tables_note"):
        PromptRegistry.load(tmp_path)


def test_render_refuses_missing_or_extra_variables():
    registry = get_prompt_registry()

    with pytest.raises(PromptRegistryError):
        registry.render("review.sql_system")
    with pytest.raises(PromptRegistryError):
        registry.render("planner.system", extra="x")


def test_windows_line_endings_do_not_change_the_hash(tmp_path):
    manifest = _copy_prompts(tmp_path)
    _write_manifest(tmp_path, manifest)
    path = tmp_path / manifest["planner.system"]["file"]
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))

    loaded = PromptRegistry.load(tmp_path)

    assert loaded.text("planner.system") == get_prompt_registry().text("planner.system")
    assert loaded.prompt_set_version == get_prompt_registry().prompt_set_version
