"""The corpus manifest hashes raw bytes, so checkouts and the generator must use LF."""

import hashlib
import json
import shutil
from pathlib import Path

import pytest
from scripts.data import generate_business_data as generator
from scripts.data.generate_business_data import write_artifact

CORPUS = Path(__file__).resolve().parents[4] / "data" / "business_knowledge_base"


def test_every_manifest_hash_matches_the_file_bytes():
    manifest = json.loads((CORPUS / "manifest.json").read_bytes())
    drifted = [
        artifact["path"]
        for artifact in manifest["artifacts"]
        if hashlib.sha256((CORPUS / artifact["path"]).read_bytes()).hexdigest()
        != artifact["sha256"]
    ]

    assert manifest["artifacts"]
    assert drifted == []


def test_generator_writes_lf_on_every_platform(tmp_path):
    write_artifact(tmp_path / "a.md", "first\nsecond")

    assert (tmp_path / "a.md").read_bytes() == b"first\nsecond\n"


@pytest.mark.parametrize("extra_kind", [None, "monthly"])
def test_regenerating_keeps_the_documents_the_generator_cannot_write(
    tmp_path, monkeypatch, extra_kind
):
    """Rerunning on unchanged data must leave manifest and README byte-identical."""
    corpus = tmp_path / "corpus"
    shutil.copytree(CORPUS, corpus)
    manifest = json.loads((CORPUS / "manifest.json").read_bytes())

    if extra_kind:  # same kind as a generated one, but not a path it writes
        manifest["artifacts"].append(
            {"path": "x.md", "sha256": "0", "kind": extra_kind, "source_tables": []}
        )
        (corpus / "manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8", newline="\n"
        )

    def committed(path):
        return (CORPUS / path).read_bytes().decode("utf-8")

    def committed_documents(kind):
        return {
            a["path"]: (committed(a["path"]), a["source_tables"], kind)
            for a in manifest["artifacts"]
            if a["kind"] == kind and a["path"] != "x.md"
        }

    # The three builders are the only database readers.
    monkeypatch.setattr(generator, "CORPUS_DIR", corpus)
    monkeypatch.setattr(
        generator,
        "build_monthly_report",
        lambda cur, month: committed(f"monthly/{month:%Y-%m}.md"),
    )
    monkeypatch.setattr(
        generator,
        "build_reference_documents",
        lambda cur: committed_documents("reference"),
    )
    monkeypatch.setattr(
        generator, "build_event_documents", lambda cur: committed_documents("scenario")
    )

    generator.generate_business_knowledge_base(cur=None)

    if extra_kind:
        written = json.loads((corpus / "manifest.json").read_bytes())
        assert written["artifacts"] == manifest["artifacts"]
        assert written["version"] == "1.0+llm"
        return
    for name in ("manifest.json", "README.md"):
        assert (corpus / name).read_bytes() == (CORPUS / name).read_bytes(), name


@pytest.mark.parametrize("broken", ["{", "{}", '{"artifacts": [{}]}'])
def test_unreadable_manifest_stops_before_anything_is_written(
    tmp_path, monkeypatch, broken
):
    (tmp_path / "manifest.json").write_text(broken, encoding="utf-8")
    monkeypatch.setattr(generator, "CORPUS_DIR", tmp_path)

    with pytest.raises(RuntimeError, match="manifest.json"):
        generator.generate_business_knowledge_base(cur=None)

    assert [p.name for p in tmp_path.iterdir()] == ["manifest.json"]
