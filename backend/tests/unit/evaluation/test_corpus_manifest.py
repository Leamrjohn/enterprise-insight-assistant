"""The corpus manifest hashes raw bytes, so checkouts and the generator must use LF."""

import hashlib
import json
import shutil
from pathlib import Path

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


def test_regenerating_keeps_the_documents_the_generator_cannot_write(
    tmp_path, monkeypatch
):
    """Rerunning on unchanged data must leave manifest and README byte-identical."""
    corpus = tmp_path / "corpus"
    shutil.copytree(CORPUS, corpus)
    manifest = json.loads((CORPUS / "manifest.json").read_bytes())

    def committed(path):
        return (CORPUS / path).read_bytes().decode("utf-8")

    def committed_documents(kind):
        return {
            a["path"]: (committed(a["path"]), a["source_tables"], kind)
            for a in manifest["artifacts"]
            if a["kind"] == kind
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

    for name in ("manifest.json", "README.md"):
        assert (corpus / name).read_bytes() == (CORPUS / name).read_bytes(), name
