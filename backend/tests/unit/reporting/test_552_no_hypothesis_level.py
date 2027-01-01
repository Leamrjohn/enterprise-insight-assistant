"""#552: "none" as the support level of no hypothesis does not void the review."""

import json

import pytest
from app.modules.reporting.semantic_review import EvidenceSemanticReview
from app.modules.reporting.semantic_review_service import SemanticReviewService
from pydantic import ValidationError

_REPLY = {
    "verdict": "supported",
    "reason": "片段直接写明答案",
    "supported_document_chunk_ids": [14],
}


def test_no_hypothesis_needs_no_support_level() -> None:
    for verdict in ({"hypothesis_verdict": "none"}, {}):  # left out, it is "none"
        review = EvidenceSemanticReview.model_validate_json(
            json.dumps({**_REPLY, **verdict, "hypothesis_support_level": "none"})
        )
        assert review.hypothesis_support_level == "low"
        assert review.supported_document_chunk_ids == [14]


@pytest.mark.parametrize(
    ("verdict", "level"),
    [
        ("supported", "none"),
        ("weak", "none"),
        ("contradicted", "none"),
        ("unknown", "none"),
        ("none", "unknown"),
        ("none", ""),
        ("none", None),
    ],
)
def test_any_other_wrong_level_is_still_refused(verdict: str, level: object) -> None:
    with pytest.raises(ValidationError):
        EvidenceSemanticReview.model_validate(
            {
                **_REPLY,
                "hypothesis_verdict": verdict,
                "hypothesis_support_level": level,
            }
        )


@pytest.mark.parametrize(("verdict", "calls"), [("none", 1), ("weak", 2)])
def test_only_a_hypothesis_without_a_level_costs_a_second_call(
    verdict: str, calls: int
) -> None:
    def reply(level: str) -> str:
        return json.dumps(
            {**_REPLY, "hypothesis_verdict": verdict, "hypothesis_support_level": level}
        )

    replies = [reply("none"), reply("medium")]

    class Gateway:
        asked = 0

        def chat(self, **_: object) -> str:
            self.asked += 1
            return replies[self.asked - 1]

    gateway = Gateway()
    review = SemanticReviewService(gateway=gateway).review_evidence(  # type: ignore[arg-type]
        question="7月简报提到哪些型号会缺货？",
        plan={"route": "knowledge_only"},
        data_result={},
        knowledge_result={"answer": "R77", "evidences": []},
        report={},
    )
    assert gateway.asked == calls
    assert review.supported_document_chunk_ids == [14]
