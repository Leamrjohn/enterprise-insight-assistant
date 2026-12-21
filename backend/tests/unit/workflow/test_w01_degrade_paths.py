"""W0-1: a degraded result must not crash on its way to the user."""

from app.modules.reporting.schemas import DataEvidence


def test_evidence_with_an_incomplete_metric_assessment_is_accepted():
    evidence = DataEvidence.model_validate(
        {
            "evidence_id": "data-1",
            "purpose": "比较",
            "metric_assessment": {
                "status": "incomplete",
                "reason": "比较范围不完整",
                "unit": "days",
            },
        }
    )
    assert evidence.metric_assessment.status == "incomplete"
