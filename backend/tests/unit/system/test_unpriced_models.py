"""①-17: a main or fallback model missing from MODEL_PRICE_TABLE is named, so the
warning says which calls the cost limits cannot stop."""

import json

from app.core.config.catalog import EXAMPLE_VALUES
from app.core.config.model import ModelConfig

_FLASH = {
    "price_id": "deepseek-flash-peak",
    "provider": "deepseek",
    "model_name": "deepseek-flash",
    "parameters": {},
    "prompt_per_1k": "0.0003",
    "completion_per_1k": "0.0012",
}


def _config(**values) -> ModelConfig:
    return ModelConfig(
        model_price_table_version="test",
        model_price_table=[_FLASH],
        llm_fallback_provider="none",
        **values,
    )


def test_a_priced_main_model_is_not_named():
    config = _config(llm_provider="deepseek", llm_model="deepseek-flash")
    assert config.unpriced_models() == []


def test_an_unpriced_main_or_fallback_model_is_named():
    config = _config(llm_provider="deepseek", llm_model="deepseek-chat")
    assert config.unpriced_models() == ["deepseek:deepseek-chat"]
    with_fallback = config.model_copy(update={"llm_fallback_provider": "minimax"})
    assert with_fallback.unpriced_models() == [
        "deepseek:deepseek-chat",
        f"minimax:{with_fallback.minimax_model}",
    ]


def test_the_default_main_model_is_priced_in_the_example_table():
    table = json.loads(EXAMPLE_VALUES["MODEL_PRICE_TABLE"])
    config = ModelConfig(
        model_price_table_version=EXAMPLE_VALUES["MODEL_PRICE_TABLE_VERSION"],
        model_price_table=table,
    )
    assert config.unpriced_models() == []
