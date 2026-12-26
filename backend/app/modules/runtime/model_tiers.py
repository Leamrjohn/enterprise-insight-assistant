"""W3-2: which model answers a call, by the tier its context policy names.

The main model does what changes a result; the small one does chores
(summaries, state proposals); the check tier, which should be a model other than
the main one, judges the main model's claims.  When a tier's model times out,
fails or answers no JSON, the main model redoes the call in the time that is
left.  Both settings are empty by default, and then every call goes to the main
model as before.
"""

import json
import time
from contextlib import suppress
from functools import lru_cache
from logging import getLogger

from app.core.config.model import MAX_LLM_TIMEOUT_SECONDS
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.core.gateway.base import ModelGateway
from app.core.gateway.deepseek import DeepSeekGateway
from app.core.gateway.fallback import FallbackModelGateway
from app.core.gateway.litellm import LiteLLMGateway
from app.core.gateway.minimax import MiniMaxGateway
from app.core.settings import get_settings
from app.modules.runtime.context.engine import ContextPolicy
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    frozen_tier_model,
    recorded_answer_scope,
    tier_fallback_scope,
)
from openai import APIError

logger = getLogger(__name__)

# Half for the tier's model, so the main one always has the other half.
TIER_TIMEOUT_SECONDS = MAX_LLM_TIMEOUT_SECONDS // 2
# A failing tier costs each answer a call its node may need for a retry.
PAUSE_SECONDS = 600
_GATEWAYS: dict[str, type[DeepSeekGateway]] = {
    "deepseek": DeepSeekGateway,
    "minimax": MiniMaxGateway,
    "litellm": LiteLLMGateway,
}
# shortcut: known to this process only; share it once many workers run.
_paused_until: dict[str, float] = {}


@lru_cache
def _tier_gateway(target: str) -> DeepSeekGateway:
    provider, _, model = target.partition(":")
    return _GATEWAYS[provider](model, transient_max_retries=0)


def _pause(target: str, error: Exception) -> None:
    _paused_until[target] = time.monotonic() + PAUSE_SECONDS
    logger.warning(
        "Tier model failed; the main model takes over",
        extra={"tier_model": target, "error_type": type(error).__name__},
    )


class TieredGateway(ModelGateway):
    """One try on the tier's model, then the main model."""

    def __init__(
        self, target: str, tier: DeepSeekGateway, main: DeepSeekGateway
    ) -> None:
        self.target = target
        self.tier = tier
        self.main = main

    def chat(
        self,
        prompt: str,
        system_prompt: str | None = None,
        *,
        json_mode: bool = False,
    ) -> str:
        started_at = time.monotonic()
        try:
            answer = self.tier.chat(
                prompt,
                system_prompt,
                json_mode=json_mode,
                timeout_override=TIER_TIMEOUT_SECONDS,
            )
            if json_mode:
                json.loads(answer)
            return answer
        except ModelBudgetExceeded:
            # #331: the run that crashed may have paid the main model for this answer.
            with suppress(ModelBudgetExceeded), recorded_answer_scope():
                return self.main.chat(prompt, system_prompt, json_mode=json_mode)
            raise
        # APIError: a status the gateway does not classify, such as 402.  ValueError:
        # an answer that is not JSON, or a key that cannot be sent.  Never wider: a
        # time limit, a cancellation or a spent budget must end the call.
        except (
            RetryableModelError,
            PermanentModelError,
            APIError,
            ValueError,
        ) as error:
            _pause(self.target, error)
            remaining = MAX_LLM_TIMEOUT_SECONDS - (time.monotonic() - started_at)
            if remaining < 1:
                raise RetryableModelError("No time left for the main model") from error
        with tier_fallback_scope():
            return self.main.chat(
                prompt,
                system_prompt,
                json_mode=json_mode,
                timeout_override=int(remaining),
            )

    def count_tokens(self, text: str) -> int:
        return self.tier.count_tokens(text)


def gateway_for(policy: ContextPolicy, main: ModelGateway) -> ModelGateway:
    """The gateway for ``policy``'s calls; ``main`` unless its tier has a model.

    Used only while the setting still names what the task froze: the prices were
    frozen with it, and clearing the setting (with a restart) also stops it for
    tasks already created.
    """
    target = frozen_tier_model(policy.tier)
    if target is None or target != get_settings().tier_models().get(policy.tier):
        return main
    primary = main.primary if isinstance(main, FallbackModelGateway) else main
    # Only these take a time limit per call (not the simulator, OpenAI or a replay).
    if not isinstance(primary, DeepSeekGateway):
        return main
    if time.monotonic() < _paused_until.get(target, 0.0):
        return main
    try:
        return TieredGateway(target, _tier_gateway(target), primary)
    except PermanentModelError as error:  # its key is not configured
        _pause(target, error)
        return main
