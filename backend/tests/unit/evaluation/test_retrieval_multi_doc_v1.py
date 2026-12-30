"""Structural, verbatim-evidence, and deduplication checks for retrieval_multi_doc_v1.json."""

from __future__ import annotations

import hashlib
import json
import re
from difflib import SequenceMatcher
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[3]
CORPUS = BACKEND.parent / "data" / "business_knowledge_base"
RETRIEVAL_FIXTURES = BACKEND / "tests" / "fixtures" / "evaluation_retrieval"
EVAL_FIXTURES = BACKEND / "tests" / "fixtures" / "evaluation"
SCOREBOARD_FIXTURES = BACKEND / "tests" / "fixtures" / "evaluation_scoreboard"
MULTI_DOC_PATH = RETRIEVAL_FIXTURES / "retrieval_multi_doc_v1.json"
EXPECTED_MULTI_DOC_SHA256 = (
    "056ebadd497b286d17fded2ca4e7dd344ac1f91cf37ba2123a76c4f002557b41"
)

_DIGITS_AND_SPACE = re.compile(r"[\d\s]+")
_DOTDOT_PERIOD = re.compile(r"\d{4}-\d{2}\.\.\d{4}-\d{2}")


def _load_multi_doc() -> dict:
    return json.loads(MULTI_DOC_PATH.read_text(encoding="utf-8"))


def _strip_digits(text: str) -> str:
    return _DIGITS_AND_SPACE.sub("", text)


def _legacy_questions() -> list[tuple[str, str]]:
    questions: list[tuple[str, str]] = []
    for path in (
        RETRIEVAL_FIXTURES / "retrieval_gold_v2.json",
        RETRIEVAL_FIXTURES / "version_traps_v1.json",
    ):
        for case in json.loads(path.read_text(encoding="utf-8")).get("cases", []):
            questions.append((f"{path.name}:{case['case_id']}", case["question"]))
    for path in sorted(EVAL_FIXTURES.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            continue
        for case in payload.get("cases", []):
            if isinstance(case, dict) and isinstance(case.get("question"), str):
                questions.append(
                    (f"{path.name}:{case.get('case_id', '?')}", case["question"])
                )
    for path in sorted(SCOREBOARD_FIXTURES.glob("business_gold_v*.json")):
        if path.name.endswith(("_tags.json", "_manifest.json")):
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        for case in payload.get("cases", []):
            if isinstance(case, dict) and isinstance(case.get("question"), str):
                questions.append(
                    (f"{path.name}:{case.get('case_id', '?')}", case["question"])
                )
    return questions


def test_fixture_exists_and_uses_lf_line_endings() -> None:
    raw = MULTI_DOC_PATH.read_bytes()
    assert b"\r\n" not in raw, "fixture must use LF line endings"
    assert hashlib.sha256(raw).hexdigest() == EXPECTED_MULTI_DOC_SHA256
    payload = _load_multi_doc()
    assert payload["version"] == "retrieval-multi-doc-v1"
    assert len(payload["cases"]) == 24


def test_case_ids_are_unique_and_splits_are_balanced() -> None:
    cases = _load_multi_doc()["cases"]
    ids = [case["case_id"] for case in cases]
    assert len(set(ids)) == len(ids)

    existing_ids = {
        case["case_id"]
        for name in ("retrieval_gold_v2.json", "version_traps_v1.json")
        for case in json.loads((RETRIEVAL_FIXTURES / name).read_text(encoding="utf-8"))[
            "cases"
        ]
    }
    assert not (set(ids) & existing_ids)

    splits = [case["split"] for case in cases]
    assert set(splits) == {"development", "heldout"}
    assert splits.count("heldout") == 12
    assert splits.count("development") == 12


def test_every_case_spans_two_to_five_manifest_documents() -> None:
    manifest = json.loads((CORPUS / "manifest.json").read_text(encoding="utf-8"))
    manifest_paths = {artifact["path"] for artifact in manifest["artifacts"]}
    cases = _load_multi_doc()["cases"]

    doc_counts: list[int] = []
    for case in cases:
        relevant = case["relevant"]
        assert isinstance(relevant, list)
        assert 2 <= len(relevant) <= 5, case["case_id"]
        assert len(set(relevant)) == len(relevant), case["case_id"]
        for rel in relevant:
            assert rel in manifest_paths, f"{case['case_id']}: {rel} not in manifest"
            assert (CORPUS / rel).is_file(), f"{case['case_id']}: {rel} missing"
        doc_counts.append(len(relevant))

    assert {2, 3, 4, 5}.issubset(set(doc_counts))
    assert sum(count >= 4 for count in doc_counts) >= 12


def test_every_relevant_document_has_verbatim_answer_and_aliases() -> None:
    cases = _load_multi_doc()["cases"]
    for case in cases:
        relevant = case["relevant"]
        answers = case["answers"]
        assert isinstance(answers, list) and answers, case["case_id"]
        covered_docs = [entry["document"] for entry in answers]
        assert set(covered_docs) == set(relevant), case["case_id"]
        assert len(covered_docs) == len(relevant), case["case_id"]

        for entry in answers:
            doc_path = entry["document"]
            answer = entry["answer"]
            aliases = entry["aliases"]
            assert isinstance(answer, str) and answer.strip(), case["case_id"]
            assert isinstance(aliases, list) and aliases, (
                f"{case['case_id']} ({doc_path}) must list synonym/alias forms"
            )
            assert all(isinstance(a, str) and a.strip() for a in aliases), case[
                "case_id"
            ]
            text = (CORPUS / doc_path).read_text(encoding="utf-8")
            assert answer in text, (
                f"{case['case_id']}: answer {answer!r} not verbatim in {doc_path}"
            )


def test_questions_use_to_period_format_and_are_deduplicated_against_legacy_sets() -> (
    None
):
    cases = _load_multi_doc()["cases"]
    legacy = [(ref, _strip_digits(q)) for ref, q in _legacy_questions()]

    stripped_new: list[tuple[str, str]] = []
    for case in cases:
        question = case["question"]
        assert not _DOTDOT_PERIOD.search(question), (
            f"{case['case_id']}: period range must use 'to', not '..'"
        )
        norm = _strip_digits(question)
        for ref, legacy_norm in legacy:
            ratio = SequenceMatcher(None, norm, legacy_norm).ratio()
            assert ratio < 0.85, f"{case['case_id']} too similar ({ratio:.3f}) to {ref}"
        for other_id, other_norm in stripped_new:
            ratio = SequenceMatcher(None, norm, other_norm).ratio()
            assert ratio < 0.85, (
                f"{case['case_id']} too similar ({ratio:.3f}) to {other_id}"
            )
        stripped_new.append((case["case_id"], norm))
