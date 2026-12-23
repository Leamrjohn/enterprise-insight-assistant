"""The corpus manifest hashes raw bytes, so checkouts and the generator must use LF."""

import hashlib
import json
from pathlib import Path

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
