from unittest.mock import Mock

import pytest
from app.modules.reporting import citation_validation


@pytest.mark.parametrize("failure_stage", ["tenant_scope", "chunk", "visibility"])
def test_citation_failure_propagates_and_closes_session(monkeypatch, failure_stage):
    failure = RuntimeError("injected dependency failure")
    db = Mock()
    db.query.return_value.filter.return_value.all.return_value = [(42, 5)]
    tenant_scope = Mock()
    visible = Mock(return_value={5})
    if failure_stage == "tenant_scope":
        tenant_scope.side_effect = failure
    elif failure_stage == "chunk":
        db.query.return_value.filter.return_value.all.side_effect = failure
    else:
        visible.side_effect = failure
    monkeypatch.setattr(citation_validation, "SessionLocal", lambda: db)
    monkeypatch.setattr(citation_validation, "set_tenant_scope", tenant_scope)
    monkeypatch.setattr(citation_validation, "visible_document_ids", visible)

    with pytest.raises(RuntimeError) as caught:
        citation_validation.validate_citations("见[来源:42]", user_id=3, company_id=7)

    assert caught.value is failure
    db.close.assert_called_once_with()
    tenant_scope.assert_called_once_with(db, 7)
    assert visible.called is (failure_stage == "visibility")
