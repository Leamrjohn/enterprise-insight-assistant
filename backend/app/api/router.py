from fastapi import APIRouter

from app.modules.conversations.api import router as conversations_router
from app.modules.documents.api import router as document_router
from app.modules.identity.api import router as auth_router
from app.modules.memory.api import router as memory_router
from app.modules.observability.api import router as observability_router
from app.modules.observability.health_api import router as health_router
from app.modules.observability.platform_api import (
    router as platform_observability_router,
)
from app.modules.organizations.api import router as companies_router
from app.modules.reviews.api import router as review_requests_router
from app.modules.runtime.spend_api import router as model_spend_router
from app.modules.runtime.writes.api import document_writes_router
from app.modules.runtime.writes.api import router as write_operations_router
from app.modules.workflow.budget_approvals_api import router as budget_approvals_router
from app.modules.workflow.sse_api import router as workflow_sse_router

router = APIRouter()
router.include_router(health_router)
router.include_router(document_router)
router.include_router(memory_router)
router.include_router(auth_router)
router.include_router(conversations_router)
router.include_router(companies_router)
router.include_router(model_spend_router)
router.include_router(review_requests_router)
router.include_router(budget_approvals_router)
router.include_router(workflow_sse_router)
router.include_router(write_operations_router)
router.include_router(document_writes_router)
router.include_router(observability_router)
router.include_router(platform_observability_router)
# Upload routers remain unmounted until the stage-10 redesign is accepted.
