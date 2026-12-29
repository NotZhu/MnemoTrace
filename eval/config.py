"""读取评测配置，校验端点并在请求时解析凭据。"""

import os
import tomllib
import warnings
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, PositiveFloat, PositiveInt, field_validator, model_validator

from .benchmarks.registry import benchmark_definition
from .contracts import BackendName, Benchmark, Record
from .mnemotrace_contract import MAX_TOP_K
from .tokenizer import DEFAULT_TOKENIZER

ALL_BACKENDS: tuple[BackendName, ...] = ("mnemotrace", "full-context", "bm25")


class Endpoint(Record):
    """保存端点和凭据环境变量名。"""

    base_url: str
    key_env: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        """接受 HTTPS 和本机 HTTP 端点。"""
        url = urlsplit(value)
        if (
            not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or not (
                url.scheme == "https"
                or url.scheme == "http"
                and url.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        ):
            raise ValueError("端点须为无凭据的 HTTPS 或本机 HTTP 地址")
        _ = url.port
        return value.rstrip("/")

    def key(self) -> str | None:
        """读取当前进程的凭据，且不将其写入配置。"""
        if self.key_env is None:
            return None
        if not (value := os.environ.get(self.key_env)):
            raise ValueError(f"缺少凭据环境变量 {self.key_env}")
        return value


class ModelSettings(Record):
    """固定模型版本、输出上限及可选价格。"""

    model: str = Field(min_length=1)
    max_output_tokens: PositiveInt = 512
    token_limit_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    disable_thinking: Literal["deepseek", "dashscope"] | None = None
    input_usd_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    output_usd_per_million: float | None = Field(
        default=None, ge=0, allow_inf_nan=False
    )

    @model_validator(mode="after")
    def validate_prices(self) -> Self:
        """仅在两种价格齐备时估算费用。"""
        if (self.input_usd_per_million is None) != (
            self.output_usd_per_million is None
        ):
            raise ValueError(
                "input_usd_per_million 和 output_usd_per_million 须同时填写或同时省略"
            )
        return self


class ReaderSettings(ModelSettings):
    """回答模型的上下文窗口和证据计量方式。"""

    context_tokens: PositiveInt
    tokenizer: str = Field(default=DEFAULT_TOKENIZER, min_length=1)

    @model_validator(mode="after")
    def validate_window(self) -> Self:
        if self.max_output_tokens >= self.context_tokens:
            raise ValueError("回答输出上限须小于模型上下文窗口")
        return self


_Price = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


class MemorySettings(Record):
    """声明独立评测实例、模型版本和召回策略。"""

    version: str = Field(min_length=1)
    write_model: str = Field(min_length=1)
    decision_model: str = Field(min_length=1, pattern=r"^\S+$")
    decision_input_usd_per_million: _Price | None = None
    embedding_model: str = Field(min_length=1)
    rerank: bool = Field(strict=True)
    rerank_model: str | None = Field(default=None, pattern=r"^\S+$")
    write_input_usd_per_million: _Price | None = None
    write_output_usd_per_million: _Price | None = None
    embedding_input_usd_per_million: _Price | None = None
    include_source_messages: bool = Field(default=False, strict=True)
    source_top_k: int = Field(default=3, strict=True, ge=1, le=MAX_TOP_K)
    source_max_tokens: int = Field(default=1536, strict=True, ge=1)

    @model_validator(mode="after")
    def validate_rerank(self) -> Self:
        """重排实验须声明型号，关闭时不接受无效的型号声明。"""
        if self.rerank != (self.rerank_model is not None):
            raise ValueError("开启重排须填写 rerank_model，关闭时须省略")
        return self

    @model_validator(mode="after")
    def validate_write_prices(self) -> Self:
        """写入模型输入和输出须同时提供价格，嵌入单独计价。"""
        if (self.write_input_usd_per_million is None) != (
            self.write_output_usd_per_million is None
        ):
            raise ValueError("写入模型输入和输出价格须同时填写或同时省略")
        return self


class Model(Endpoint, ModelSettings):
    """包含连接配置的模型设置。"""


class ReaderModel(Model, ReaderSettings):
    """包含连接配置的回答模型。"""


class Memory(Endpoint, MemorySettings):
    """包含连接配置的 MnemoTrace 设置。"""


class PublicConfig(Record):
    """记录可以随评测结果发布的运行设置。"""

    benchmark: Benchmark
    reader: ReaderSettings
    judge: ModelSettings | None = None
    mnemotrace: MemorySettings | None = None
    backends: tuple[BackendName, ...] = ALL_BACKENDS
    evidence_tokens: PositiveInt = 4096
    top_k: int = Field(default=15, ge=1, le=MAX_TOP_K)
    timeout_seconds: PositiveFloat = 90
    write_timeout_seconds: PositiveFloat = Field(default=240, allow_inf_nan=False)
    max_body_bytes: PositiveInt = 65536
    question_ids: tuple[str, ...] = ()
    history_concurrency: int = Field(default=1, strict=True, ge=1)
    answer_score_concurrency: int = Field(default=2, strict=True, ge=1)
    answer_score_queue_capacity: int = Field(default=10, strict=True, ge=1)

    @model_validator(mode="after")
    def validate_protocol(self) -> Self:
        """拒绝不完整的对照配置和重复题目。"""
        if not self.backends or len(set(self.backends)) != len(self.backends):
            raise ValueError("对照组须非空且唯一")
        if len(set(self.question_ids)) != len(self.question_ids):
            raise ValueError("选题包含重复 ID")
        if benchmark_definition(self.benchmark).requires_judge and self.judge is None:
            raise ValueError("该基准需要配置裁判模型")
        if "mnemotrace" in self.backends and self.mnemotrace is None:
            raise ValueError("缺少 mnemotrace 实例配置")
        return self


class Config(PublicConfig):
    """定义一次评测的运行设置和本地连接配置。"""

    data_dir: Path
    reader: ReaderModel
    judge: Model | None = None
    mnemotrace: Memory | None = None


def load_config(path: Path) -> Config:
    """读取 TOML 并将数据路径固定为绝对路径。"""
    with path.open("rb") as file:
        config = Config.model_validate(tomllib.load(file))
    memory = config.mnemotrace
    if memory and not memory.include_source_messages:
        ignored = memory.model_fields_set & {
            "source_top_k",
            "source_max_tokens",
        }
        if ignored:
            warnings.warn(
                f"原文补充未开启，以下配置不会生效：{', '.join(sorted(ignored))}",
                stacklevel=2,
            )
    return config.model_copy(
        update={"data_dir": (path.parent / config.data_dir).resolve()}
    )
