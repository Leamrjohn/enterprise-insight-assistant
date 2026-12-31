"""Validation tests for R2 RAG format samples, questions, span/page metrics, and budget checks."""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from pathlib import Path

import pytest
from app.modules.evaluation.retrieval import (
    evaluate_format_retrieval,
    page_citation_matched,
    span_evidence_pages,
    spans_matched,
)
from app.modules.knowledge.rag.engine import EvidenceRef
from pypdf import PdfReader
from scripts.evaluation.run_retrieval_evaluation import (
    FORMATS_FIXTURES,
    load_format_questions,
    load_format_samples,
    worst_case_hybrid_budget,
)

BACKEND = Path(__file__).resolve().parents[3]
RETRIEVAL_FIXTURES = BACKEND / "tests" / "fixtures" / "evaluation_retrieval"
EVAL_FIXTURES = BACKEND / "tests" / "fixtures" / "evaluation"
SCOREBOARD_FIXTURES = BACKEND / "tests" / "fixtures" / "evaluation_scoreboard"

EXPECTED_DEV_CATEGORY_COUNTS = {
    "pdf_prose": 6,
    "pdf_table": 7,
    "html_prose": 5,
    "html_table": 5,
    "wide_long_table": 6,
    "long_section_single": 4,
    "long_section_cross_paragraph": 16,
}
EXPECTED_HELDOUT_CATEGORY_COUNTS = {
    "pdf_prose": 4,
    "pdf_table": 5,
    "html_prose": 3,
    "html_table": 3,
    "wide_long_table": 4,
    "long_section_single": 2,
    "long_section_cross_paragraph": 8,
}
TABLE_CATEGORIES = frozenset({"pdf_table", "html_table", "wide_long_table"})
_DIGITS_AND_SPACE = re.compile(r"[\d\s]+")
_RISKY_ID_WORDS = ("auth", "token", "secret", "key", "password")


def _strip_digits(text: str) -> str:
    return _DIGITS_AND_SPACE.sub("", text)


def _read_sample_text(sample: dict) -> str:
    path = FORMATS_FIXTURES / sample["path"]
    file_type = sample["file_type"]
    if file_type == ".pdf":
        reader = PdfReader(path)
        return "\n\n".join((page.extract_text() or "") for page in reader.pages)
    if sample.get("encoding") == "gbk":
        return path.read_bytes().decode("gbk")
    return path.read_text(encoding="utf-8")


def _read_pdf_page_text(sample_rel: str, page_number: int) -> str:
    reader = PdfReader(FORMATS_FIXTURES / sample_rel)
    return reader.pages[page_number - 1].extract_text() or ""


def _legacy_questions() -> list[tuple[str, str]]:
    questions: list[tuple[str, str]] = []
    for path in (
        RETRIEVAL_FIXTURES / "retrieval_gold_v2.json",
        RETRIEVAL_FIXTURES / "retrieval_multi_doc_v1.json",
        RETRIEVAL_FIXTURES / "version_traps_v1.json",
    ):
        if not path.is_file():
            continue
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


def test_format_samples_and_expected_files_exist_and_satisfy_constraints() -> None:
    samples = load_format_samples()
    assert len(samples) == 11
    sample_ids = {s["sample_id"] for s in samples}
    assert sample_ids == {
        "P1",
        "P2",
        "P3",
        "P4",
        "H1",
        "H2",
        "H3",
        "M1",
        "M2",
        "M3",
        "M4",
    }

    for sample in samples:
        sample_path = FORMATS_FIXTURES / sample["path"]
        expected_path = FORMATS_FIXTURES / sample["expected"]
        assert sample_path.is_file(), sample["path"]
        assert expected_path.is_file(), sample["expected"]
        assert b"\r\n" not in expected_path.read_bytes(), sample["expected"]

        expected = json.loads(expected_path.read_text(encoding="utf-8"))
        assert expected["sample_id"] == sample["sample_id"]
        assert expected["sample_path"] == sample["path"]

        if sample["file_type"] == ".pdf":
            assert sample_path.stat().st_size <= 300 * 1024, sample["path"]
            reader = PdfReader(sample_path)
            assert len(reader.pages) == expected["pages"], sample["sample_id"]
            empty_pages = [
                idx
                for idx, page in enumerate(reader.pages, start=1)
                if not (page.extract_text() or "").strip()
            ]
            assert empty_pages == expected["empty_pages"], sample["sample_id"]

        if sample["sample_id"] == "H3":
            raw = sample_path.read_bytes()
            with pytest.raises(UnicodeDecodeError):
                raw.decode("utf-8")
            assert "华南研发中心" in raw.decode("gbk")

        if sample["sample_id"] == "M4":
            assert b"\r\n\r\n" in sample_path.read_bytes()

        text = _read_sample_text(sample)
        collapsed = re.sub(r"\s+", "", text)
        for snippet in expected.get("required_text_snippets", []):
            assert re.sub(r"\s+", "", snippet) in collapsed, (
                f"{sample['sample_id']}: missing expected snippet {snippet!r}"
            )


def test_dev_and_heldout_question_files_structure_and_counts() -> None:
    dev_path = FORMATS_FIXTURES / "questions_dev.json"
    heldout_path = FORMATS_FIXTURES / "questions_heldout.json"
    assert b"\r\n" not in dev_path.read_bytes()
    assert b"\r\n" not in heldout_path.read_bytes()

    dev = json.loads(dev_path.read_text(encoding="utf-8"))
    heldout = json.loads(heldout_path.read_text(encoding="utf-8"))

    assert len(dev["cases"]) == 49
    dev_counts: dict[str, int] = {}
    for case in dev["cases"]:
        assert case["split"] == "development"
        cat = case["category"]
        dev_counts[cat] = dev_counts.get(cat, 0) + 1
        expected_mode = "same_evidence" if cat in TABLE_CATEGORIES else "any_prompt"
        assert case["span_mode"] == expected_mode, case["case_id"]
    assert dev_counts == EXPECTED_DEV_CATEGORY_COUNTS

    assert heldout["target_total"] == 29
    assert heldout["target_category_counts"] == EXPECTED_HELDOUT_CATEGORY_COUNTS
    if heldout["cases"]:
        heldout_counts: dict[str, int] = {}
        for case in heldout["cases"]:
            assert case["split"] == "heldout"
            cat = case["category"]
            heldout_counts[cat] = heldout_counts.get(cat, 0) + 1
            expected_mode = "same_evidence" if cat in TABLE_CATEGORIES else "any_prompt"
            assert case["span_mode"] == expected_mode, case["case_id"]
        assert heldout_counts == EXPECTED_HELDOUT_CATEGORY_COUNTS


def test_required_spans_exist_in_sources_and_cross_paragraph_spans_differ() -> None:
    samples_by_rel = {s["path"]: s for s in load_format_samples()}
    questions = load_format_questions()
    assert len(questions) >= 49

    for item in questions:
        case_id = item["case_id"]
        spans = item["required_spans"]
        assert spans, case_id
        rels = [p.removeprefix("formats:") for p in item["scope"]]
        assert rels, case_id

        for rel in rels:
            assert rel in samples_by_rel, f"{case_id}: unknown sample {rel}"
            sample = samples_by_rel[rel]
            if sample["file_type"] == ".pdf":
                assert item["expected_pages"], f"{case_id}: PDF case needs pages"
                page_text = "\n".join(
                    _read_pdf_page_text(rel, page) for page in item["expected_pages"]
                )
                collapsed_page = re.sub(r"\s+", "", page_text)
                for span in spans:
                    assert re.sub(r"\s+", "", span) in collapsed_page, (
                        f"{case_id}: span {span!r} not on pages "
                        f"{item['expected_pages']} of {rel}"
                    )
            else:
                text = _read_sample_text(sample)
                for span in spans:
                    assert span in text, f"{case_id}: span {span!r} not in {rel}"

        if item["category"] == "long_section_cross_paragraph":
            assert len(spans) >= 2, case_id
            assert len(rels) == 1, case_id
            text = _read_sample_text(samples_by_rel[rels[0]])
            # Split into markdown sections (by ## / ### headings) and verify all spans
            # live in the SAME section but in DIFFERENT paragraphs.
            sections = re.split(r"(?m)^#{2,3}\s+.*$", text)
            matching_sections = [
                sec for sec in sections if all(span in sec for span in spans)
            ]
            assert matching_sections, (
                f"{case_id}: cross-paragraph spans must belong to the same section"
            )
            paragraphs = [
                p.strip() for p in matching_sections[0].split("\n\n") if p.strip()
            ]
            span_para_indices = [
                next(i for i, para in enumerate(paragraphs) if span in para)
                for span in spans
            ]
            assert len(set(span_para_indices)) == len(spans), (
                f"{case_id}: cross-paragraph spans fell into the same paragraph "
                f"({span_para_indices})"
            )


def test_case_ids_unique_safe_and_questions_not_duplicated() -> None:
    questions = load_format_questions()
    ids = [q["case_id"] for q in questions]
    assert len(set(ids)) == len(ids)
    for case_id in ids:
        lower = case_id.lower()
        assert not any(word in lower for word in _RISKY_ID_WORDS), (
            f"case_id {case_id!r} contains gitleaks-sensitive word"
        )

    legacy = [(ref, _strip_digits(q)) for ref, q in _legacy_questions()]
    legacy_ids = {ref.split(":", 1)[1] for ref, _ in legacy}
    assert not (set(ids) & legacy_ids)

    seen_norms: list[tuple[str, str]] = []
    for item in questions:
        norm = _strip_digits(item["question"])
        for other_id, other_norm in seen_norms:
            ratio = SequenceMatcher(None, norm, other_norm).ratio()
            assert ratio < 0.85, (
                f"{item['case_id']} too similar ({ratio:.3f}) to {other_id}"
            )
        for ref, legacy_norm in legacy:
            ratio = SequenceMatcher(None, norm, legacy_norm).ratio()
            assert ratio < 0.85, f"{item['case_id']} too similar ({ratio:.3f}) to {ref}"
        seen_norms.append((item["case_id"], norm))


def _spans_overlap(first: str, second: str) -> bool:
    left = re.sub(r"\s+", "", first)
    right = re.sub(r"\s+", "", second)
    return bool(left and right) and (left == right or left in right or right in left)


def _cases_overlap_in_facts(heldout_case: dict, dev_case: dict) -> bool:
    """Whether a heldout and dev case on the same sample test overlapping facts.

    Table cases compare row key + column/value spans so two questions on
    different rows of the same table do not collide on a shared column name.
    """
    h_spans = heldout_case["required_spans"]
    d_spans = dev_case["required_spans"]
    if (
        heldout_case["category"] in TABLE_CATEGORIES
        and dev_case["category"] in TABLE_CATEGORIES
        and len(h_spans) >= 2
        and len(d_spans) >= 2
    ):
        return _spans_overlap(h_spans[0], d_spans[0]) and any(
            _spans_overlap(hs, ds) for hs in h_spans[1:] for ds in d_spans[1:]
        )
    return any(_spans_overlap(hs, ds) for hs in h_spans for ds in d_spans)


def test_heldout_and_dev_spans_do_not_overlap_on_same_sample() -> None:
    """Heldout cases must test distinct facts from development cases.

    Assertion output prints only case IDs, never heldout question or span text.
    """
    questions = load_format_questions()
    dev_cases = [q for q in questions if q["split"] == "development"]
    heldout_cases = [q for q in questions if q["split"] == "heldout"]
    conflicts: list[str] = []
    for hold in heldout_cases:
        hold_scope = set(hold["scope"])
        for dev in dev_cases:
            if not (hold_scope & set(dev["scope"])):
                continue
            if _cases_overlap_in_facts(hold, dev):
                conflicts.append(f"{hold['case_id']} vs {dev['case_id']}")
    assert not conflicts, f"heldout/dev span overlap (case IDs only): {conflicts}"


def test_required_span_and_page_citation_metrics() -> None:
    evidences = ["第一段：退货窗口为 7 个自然日。", "第二段：退货率超 6% 丧失资格。"]
    assert spans_matched(["7 个自然日", "超 6%"], evidences, same_evidence=False)
    assert not spans_matched(["7 个自然日", "超 6%"], evidences, same_evidence=True)
    assert spans_matched(["7 个自然日"], evidences, same_evidence=True)
    assert not spans_matched(["7 个自然日"], [], same_evidence=False)

    assert page_citation_matched([2], [1, 2, None])
    assert not page_citation_matched([2, 3], [2, None])
    assert page_citation_matched([], [None])

    # Strict page attribution: only evidences carrying required_spans count.
    table_evidences = [
        ("设备 XC-EQ-005 维保台账片段但缺列名", 2),
        ("年度维保预算(万元) 表头在另一块", 2),
    ]
    assert (
        span_evidence_pages(
            ["XC-EQ-005", "年度维保预算(万元)", "16.5"],
            table_evidences,
            same_evidence=True,
        )
        == []
    )
    assert not page_citation_matched(
        [2],
        span_evidence_pages(
            ["XC-EQ-005", "年度维保预算(万元)", "16.5"],
            table_evidences,
            same_evidence=True,
        ),
    )
    complete_table_evidences = [
        ("无关段落", 1),
        ("XC-EQ-005 | 年度维保预算(万元)：16.5", 2),
    ]
    assert span_evidence_pages(
        ["XC-EQ-005", "年度维保预算(万元)", "16.5"],
        complete_table_evidences,
        same_evidence=True,
    ) == [2]
    assert page_citation_matched(
        [2],
        span_evidence_pages(
            ["XC-EQ-005", "年度维保预算(万元)", "16.5"],
            complete_table_evidences,
            same_evidence=True,
        ),
    )
    # Prose mode: evidence without any required span does not grant page credit.
    assert (
        span_evidence_pages(
            ["580 元"], [("同文档其他页无关正文", 2)], same_evidence=False
        )
        == []
    )
    assert span_evidence_pages(
        ["580 元"], [("每晚住宿上限为 580 元", 2)], same_evidence=False
    ) == [2]
    assert not page_citation_matched(
        [2],
        span_evidence_pages(
            ["580 元"], [("每晚住宿上限为 580 元", None)], same_evidence=False
        ),
    )

    summary = evaluate_format_retrieval(
        [
            {
                "case_id": "t1",
                "split": "development",
                "category": "pdf_table",
                "span_mode": "same_evidence",
                "spans_in_prompt": True,
                "spans_same_evidence": True,
                "spans_any_prompt": True,
                "has_expected_pages": True,
                "page_correct": True,
            },
            {
                "case_id": "t2",
                "split": "development",
                "category": "long_section_cross_paragraph",
                "span_mode": "any_prompt",
                "spans_in_prompt": True,
                "spans_same_evidence": False,
                "spans_any_prompt": True,
                "has_expected_pages": False,
                "page_correct": None,
            },
            {
                "case_id": "t3",
                "split": "heldout",
                "category": "pdf_prose",
                "span_mode": "any_prompt",
                "spans_in_prompt": False,
                "spans_same_evidence": False,
                "spans_any_prompt": False,
                "has_expected_pages": True,
                "page_correct": False,
            },
        ]
    )
    assert summary["overall"]["cases"] == 3
    assert summary["overall"]["spans_in_prompt"] == 2
    assert summary["overall"]["same_evidence_hits"] == 1
    assert summary["overall"]["any_prompt_hits"] == 2
    assert summary["overall"]["page_cases"] == 2
    assert summary["overall"]["page_correct"] == 1
    assert summary["overall"]["page_accuracy"] == pytest.approx(0.5)
    assert summary["misses"] == ["t3"]
    assert summary["page_misses"] == ["t3"]


def test_worst_case_hybrid_budget_passes_normal_and_catches_overflow() -> None:
    normal_evidences = [
        EvidenceRef(
            chunk_id=i,
            document_id=1,
            content="星辰智造华东区标准整机无理由退货窗口为签收后7个自然日。" * 5,
            score=0.8,
            rerank_score=0.9,
            document_name="samples/M1_east_north_handbook.md",
            document_type=".md",
            page_number=None,
            paragraph_start=i,
            paragraph_end=i,
        )
        for i in range(1, 7)
    ]
    ok = worst_case_hybrid_budget(
        "华东区退货窗口是几天？",
        normal_evidences,
        policy_id="passage_jieba_rrf_rerank_v1",
    )
    assert not ok["any_over_budget"]
    assert ok["answer_tokens"] > 0
    assert ok["support_tokens"] > 0
    assert ok["tool_result_tokens"] > 0

    huge_evidences = [
        EvidenceRef(
            chunk_id=99,
            document_id=1,
            content="超长测试文本用于验证混合题最坏情况预算校验能够准确拦下超预算场景。"
            * 300,
            score=0.9,
            rerank_score=0.95,
            document_name="huge.md",
            document_type=".md",
        )
    ]
    over = worst_case_hybrid_budget(
        "测试超预算？",
        huge_evidences,
        policy_id="passage_jieba_rrf_rerank_v1",
    )
    assert over["answer_over_budget"] is True
    assert over["support_over_budget"] is True
    assert over["tool_result_over_budget"] is True
    assert over["any_over_budget"] is True
