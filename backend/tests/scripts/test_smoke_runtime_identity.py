import json

import pytest
from app.modules.runtime.prompts import PROMPTS_DIR, PromptRegistry
from scripts.evaluation import smoke_runtime_identity as identity


def test_dump_guard_tokens_do_not_hide_data_changes():
    first = b"\\restrict random1\nCOPY x;\nrow1\n\\unrestrict random1\n"
    second = first.replace(b"random1", b"random2")
    assert identity.dump_hash(first) == identity.dump_hash(second)
    assert identity.dump_hash(first) != identity.dump_hash(
        first.replace(b"row1", b"row2")
    )


def _copy_prompts_tree(root):
    prompts_dir = root / "backend/app/prompts"
    manifest = json.loads((PROMPTS_DIR / "manifest.json").read_text(encoding="utf-8"))
    for item in manifest.values():
        src = PROMPTS_DIR / item["file"]
        dst = prompts_dir / item["file"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
    (prompts_dir / "manifest.json").write_bytes(
        (PROMPTS_DIR / "manifest.json").read_bytes()
    )
    return PromptRegistry.load(prompts_dir).prompt_set_version


@pytest.mark.parametrize(
    "mismatch",
    ["owner", "source", "model", "prompt", "live_prompt", "worker_diff", None],
)
def test_capture_is_read_only_and_rejects_runtime_mismatch(
    monkeypatch, tmp_path, mismatch
):
    root = tmp_path
    manifest = root / "data/business_knowledge_base/manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"version":"v1","seed":7}')
    expected_prompts = _copy_prompts_tree(root)
    monkeypatch.setattr(identity, "source_hash", lambda _: "expected")
    # Keep the real probe function's source available when substituting its hash.
    monkeypatch.setattr(
        identity.inspect,
        "getsource",
        lambda _: "def source_hash(root): return 'expected'\n",
    )
    calls = []

    def read(*args):
        calls.append(args)
        if args[0] == "inspect":
            if args[2] == "{{.Image}}":
                return b"image-sha"
            return f"true|{'other' if mismatch == 'owner' else 'agent'}|{root}".encode()
        if "pg_dump" in args:
            assert "PGOPTIONS=-c default_transaction_read_only=on" in args
            assert "--no-owner" in args and "--no-privileges" in args
            return b"COPY table;\nrow\n"
        container_name = args[1]
        prompt_ver = "prompts@stale" if mismatch == "prompt" else expected_prompts
        if mismatch == "worker_diff" and container_name == "agent-worker-1":
            prompt_ver = "prompts@worker_stale"
        live_ver = (
            "prompts@old_proc"
            if mismatch == "live_prompt" and container_name == "agent-api-1"
            else prompt_ver
        )
        return json.dumps(
            {
                "source": "old" if mismatch == "source" else "expected",
                "model": {
                    "llm_model": "other"
                    if mismatch == "model" and container_name == "agent-worker-1"
                    else "model"
                },
                "prompt_set_version": prompt_ver,
                "prompt_version_overrides": {},
                "live_prompt_set_version": live_ver,
            }
        ).encode()

    monkeypatch.setattr(identity, "docker_read", read)
    if mismatch:
        with pytest.raises(ValueError):
            identity.collect_runtime_identity(root)
        assert not any("pg_dump" in c for c in calls)
    else:
        result = identity.collect_runtime_identity(root)
        assert len(result["containers"]) == 3
        assert result["corpus_seed"] == 7
        assert len(result["business_dump_sha256"]) == 64
        assert "row" not in json.dumps(result)


def test_source_hash_changes_with_code_and_prompts_but_not_windows_line_endings(
    tmp_path,
):
    app = tmp_path / "app"
    prompts = app / "prompts"
    prompts.mkdir(parents=True)
    file = app / "main.py"
    prompt_file = prompts / "example.md"
    prepare = tmp_path / "scripts/evaluation/prepare_business_evaluation.py"
    prepare.parent.mkdir(parents=True)
    prepare.write_bytes(b"pass\n")
    file.write_bytes(b"x = 1\r\n")
    prompt_file.write_bytes(b"hello\r\n")
    first = identity.source_hash(tmp_path)
    file.write_bytes(b"x = 1\n")
    prompt_file.write_bytes(b"hello\n")
    assert identity.source_hash(tmp_path) == first
    file.write_bytes(b"x = 2\n")
    second = identity.source_hash(tmp_path)
    assert second != first
    prompt_file.write_bytes(b"hello v2\n")
    assert identity.source_hash(tmp_path) != second
