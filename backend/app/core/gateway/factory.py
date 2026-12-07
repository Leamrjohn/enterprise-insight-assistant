from functools import lru_cache

from app.core.gateway.base import ModelGateway
from app.core.gateway.deepseek import DeepSeekGateway
from app.core.gateway.fallback import FallbackModelGateway
from app.core.gateway.litellm import LiteLLMGateway
from app.core.gateway.local import LocalModelGateway
from app.core.gateway.minimax import MiniMaxGateway
from app.core.gateway.openai import OpenAIGateway
from app.core.settings import Settings, get_settings


def _build_provider_gateway(provider: str) -> ModelGateway:
    if provider == "local":
        return LocalModelGateway()
    if provider == "openai":
        return OpenAIGateway()
    if provider == "deepseek":
        return DeepSeekGateway()
    if provider == "minimax":
        return MiniMaxGateway()
    if provider == "litellm":
        return LiteLLMGateway()
    raise RuntimeError(f"Unsupported LLM provider : {provider}")


def _has_provider_api_key(settings: Settings, provider: str) -> bool:
    key_by_provider = {
        "openai": settings.openai_api_key,
        "deepseek": settings.deepseek_api_key,
        "minimax": settings.minimax_api_key,
    }
    secret = key_by_provider.get(provider)
    return secret is not None and bool(secret.get_secret_value())


@lru_cache
def get_model_gateway() -> ModelGateway:
    settings = get_settings()
    primary = _build_provider_gateway(settings.llm_provider)

    fallback_provider = settings.llm_fallback_provider
    if (
        settings.llm_provider not in {"local", "litellm"}
        and fallback_provider != "none"
        and fallback_provider != settings.llm_provider
        and _has_provider_api_key(settings, fallback_provider)
    ):
        fallback = _build_provider_gateway(fallback_provider)
        return FallbackModelGateway(primary=primary, fallback=fallback)

    return primary
