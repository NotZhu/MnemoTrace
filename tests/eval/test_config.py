"""检查评测配置模板、模型价格和原文选项。"""

import warnings
from pathlib import Path

import pytest
from pydantic import ValidationError

from eval.config import Config, load_config

EXAMPLE = Path(__file__).resolve().parents[2] / "eval/longmemeval.example.toml"


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"rerank": 1},
        {"rerank": "false"},
        {"rerank": True},
        {"rerank": True, "rerank_model": ""},
        {"rerank": True, "rerank_model": " model "},
        {"rerank": False, "rerank_model": "model"},
    ],
)
def test_reject_invalid_rerank_settings(
    config: Config, settings: dict[str, object]
) -> None:
    values = config.model_dump(exclude_none=True)
    del values["mnemotrace"]["rerank"]
    values["mnemotrace"].update(settings)
    with pytest.raises(ValidationError, match="rerank"):
        Config.model_validate(values)


@pytest.mark.parametrize("section", ["reader", "judge"])
@pytest.mark.parametrize("price", ["input_usd_per_million", "output_usd_per_million"])
def test_requires_both_prices(config: Config, section: str, price: str) -> None:
    values = config.model_dump(exclude_none=True)
    values[section][price] = 0
    with pytest.raises(ValidationError, match="须同时填写或同时省略"):
        Config.model_validate(values)
    values[section].update(input_usd_per_million=0, output_usd_per_million=0)
    Config.model_validate(values)


@pytest.mark.parametrize(
    "key",
    [
        "write_input_usd_per_million",
        "write_output_usd_per_million",
        "decision_input_usd_per_million",
        "embedding_input_usd_per_million",
    ],
)
def test_write_prices(config: Config, key: str) -> None:
    data = config.model_dump(exclude_none=True)
    prices = data["mnemotrace"]
    prices[key] = 0
    if key.startswith("write"):
        with pytest.raises(ValidationError, match="须同时填写或同时省略"):
            Config.model_validate(data)
    else:
        Config.model_validate(data)
    prices.update(write_input_usd_per_million=0, write_output_usd_per_million=0)
    Config.model_validate(data)
    for invalid in (-1, float("inf"), float("nan"), True, "0"):
        prices[key] = invalid
        with pytest.raises(ValidationError):
            Config.model_validate(data)


def test_example_keeps_defaults_without_warning() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        config = load_config(EXAMPLE)
    assert config.top_k == Config.model_fields["top_k"].default == 15
    assert config.reader.input_usd_per_million is None
    assert config.answer_score_concurrency == 2
    assert config.answer_score_queue_capacity == 10
    memory = config.mnemotrace
    assert memory and not memory.include_source_messages
    assert memory.source_top_k == 3
    assert memory.source_max_tokens == 1536


def test_rejects_removed_character_budget(tmp_path: Path) -> None:
    path = tmp_path / "obsolete.toml"
    path.write_text(
        EXAMPLE.read_text(encoding="utf-8") + "\nmax_source_chars = 8000\n",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="max_source_chars"):
        load_config(path)


def test_only_warns_for_explicit_disabled_options(tmp_path: Path) -> None:
    path = tmp_path / "options.toml"
    text = (
        EXAMPLE.read_text(encoding="utf-8")
        + "\nsource_top_k = 3\nsource_max_tokens = 500\n"
    )
    path.write_text(text, encoding="utf-8")
    with pytest.warns(UserWarning, match="原文补充未开启") as caught:
        config = load_config(path)
    assert str(caught[0].message).endswith("source_max_tokens, source_top_k")
    assert config.mnemotrace and not config.mnemotrace.include_source_messages
    path.write_text(
        text.replace(
            "include_source_messages = false", "include_source_messages = true"
        ),
        encoding="utf-8",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        load_config(path)


@pytest.mark.parametrize("field", ["reader_context_tokens", "tokenizer"])
def test_rejects_old_top_level_fields(config: Config, field: str) -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        Config.model_validate({**config.model_dump(), field: 1})
